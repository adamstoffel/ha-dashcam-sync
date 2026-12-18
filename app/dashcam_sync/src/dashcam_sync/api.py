"""REST and WebSocket API (port 8100) and the ingress UI server (port 8099).

The same route table is served twice: on 8100 behind a bearer token for the
integration, and on 8099 for the ingress panel, where only the Supervisor's
ingress proxy may connect and Home Assistant has already done the login.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import aiohttp
from aiohttp import web
from pydantic import BaseModel, ValidationError

from . import API_VERSION, __version__
from .catalog import TARGET_LOCAL, TARGET_NETWORK
from .detect import detect
from .errors import ConfigError, DashcamError, LinkLost, UnsupportedCamera
from .hostcheck import validate_camera_host
from .models import Kind
from .options import (
    CameraOptions,
    RetentionOptions,
    StorageOptions,
    SyncOptions,
    network_problem,
)
from .profile import capture_profile
from .storage import attached_storage
from .supervisor import SupervisorError

# The header the integration sends its release in (the integration's const.py has the same).
INTEGRATION_HEADER = "X-Dashcam-Sync-Integration"

if TYPE_CHECKING:
    from .daemon import Daemon

_LOGGER = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).parent / "ui_static"
DAEMON = web.AppKey("daemon", object)
SECRETS = web.AppKey("expose_secrets", bool)
SOCKETS: web.AppKey[Any] = web.AppKey("sockets", object)
API = "/api/v1"


def _daemon(request: web.Request) -> Daemon:
    return cast("Daemon", request.app[DAEMON])


def _error(status: int, message: str, **extra: Any) -> web.Response:
    return web.json_response({"error": message, **extra}, status=status)


def _invalid(err: ValueError) -> str:
    """A readable first problem from a validation error: ``field: reason``."""
    if isinstance(err, ValidationError) and err.errors():
        first = err.errors()[0]
        where = ".".join(str(p) for p in first.get("loc", ()))
        reason = str(first.get("msg", "invalid")).removeprefix("Value error, ")
        return f"{where}: {reason}" if where else reason
    return str(err).splitlines()[0]


async def _json(request: web.Request) -> dict[str, Any]:
    if not request.can_read_body:
        return {}
    try:
        data = await request.json()
    except ValueError as err:
        raise web.HTTPBadRequest(
            text=json.dumps({"error": "invalid JSON"}), content_type="application/json"
        ) from err
    if not isinstance(data, dict):
        raise web.HTTPBadRequest(
            text=json.dumps({"error": "expected an object"}), content_type="application/json"
        )
    return data


# --------------------------------------------------------------- middlewares


def token_middleware(token: str) -> Any:
    @web.middleware
    async def middleware(request: web.Request, handler: Any) -> web.StreamResponse:
        if request.path == "/healthz":
            return await handler(request)  # type: ignore[no-any-return]
        header = request.headers.get("Authorization", "")
        given = header[7:] if header.startswith("Bearer ") else ""
        if not given or not hmac.compare_digest(given.encode(), token.encode()):
            return _error(401, "invalid or missing token")
        return await handler(request)  # type: ignore[no-any-return]

    return middleware


def ingress_middleware(allowed: tuple[str, ...]) -> Any:
    @web.middleware
    async def middleware(request: web.Request, handler: Any) -> web.StreamResponse:
        if request.path == "/healthz":
            return await handler(request)  # type: ignore[no-any-return]
        if request.remote not in allowed:
            return _error(403, "ingress only")
        return await handler(request)  # type: ignore[no-any-return]

    return middleware


@web.middleware
async def errors_middleware(request: web.Request, handler: Any) -> web.StreamResponse:
    try:
        return await handler(request)  # type: ignore[no-any-return]
    except web.HTTPException:
        raise
    except ConfigError as err:
        return _error(400, str(err))
    except SupervisorError as err:
        # 400 is the Supervisor refusing the options (it names the field); else unreachable.
        status = 400 if err.status == 400 else 502
        return _error(status, f"Home Assistant refused this: {err}")
    except DashcamError as err:
        return _error(502, str(err))


# ------------------------------------------------------------------ handlers


async def healthz(request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "version": __version__})


async def info(request: web.Request) -> web.Response:
    d = _daemon(request)
    return web.json_response(
        {
            "api_version": API_VERSION,
            "app_version": d.installed_version,
            "release": __version__,
            "uptime": d.uptime(),
            "integration": d.integration_payload(),
            "name": "Dashcam Sync",
            "instance": d.instance_id,
            "cameras": len(d.workers),
        }
    )


async def status(request: web.Request) -> web.Response:
    return web.json_response(await _daemon(request).status_with_rev())


async def websocket(request: web.Request) -> web.StreamResponse:
    d = _daemon(request)
    ws = web.WebSocketResponse(heartbeat=20)
    await ws.prepare(request)
    request.app[SOCKETS].add(ws)
    # On the token port this is the integration, and it says which release it is. The
    # ingress port serves the same feed to the panel's browser: that is not an integration.
    if request.app[SECRETS]:
        d.link_integration(id(ws), request.headers.get(INTEGRATION_HEADER, "")[:40] or None)
    queue = d.bus.subscribe()
    task: asyncio.Task[None] | None = None

    async def pump() -> None:
        while True:
            event = await queue.get()
            await ws.send_json(event)

    # Everything after registering is inside the try: a client gone while the first
    # snapshot is sent must not stay counted as a connected integration.
    try:
        await ws.send_json({"type": "snapshot", **await d.status_with_rev()})
        task = asyncio.create_task(pump())
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT and msg.data == "snapshot":
                await ws.send_json({"type": "snapshot", **await d.status_with_rev()})
            elif msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE):
                break
    finally:
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        d.bus.unsubscribe(queue)
        d.unlink_integration(id(ws))
        request.app[SOCKETS].discard(ws)
    return ws


def _redacted_camera(cam: CameraOptions, expose: bool) -> dict[str, Any]:
    data = cam.model_dump()
    if not expose:
        data["wifi_password"] = MASK if cam.wifi_password else None
    return data


async def cameras(request: web.Request) -> web.Response:
    d = _daemon(request)
    expose = request.app[SECRETS]
    out = []
    for cam in d.options.cameras:
        worker = d.workers.get(cam.id)
        out.append(
            {
                "options": _redacted_camera(cam, expose),
                "status": worker.status.as_dict() if worker else None,
            }
        )
    return web.json_response(out)


def _camera(request: web.Request) -> tuple[Daemon, CameraOptions]:
    d = _daemon(request)
    cam = d.options.camera(request.match_info["camera"])
    if cam is None:
        raise web.HTTPNotFound(
            text=json.dumps({"error": "unknown camera"}), content_type="application/json"
        )
    return d, cam


async def camera_get(request: web.Request) -> web.Response:
    d, cam = _camera(request)
    worker = d.workers.get(cam.id)
    return web.json_response(
        {
            "options": _redacted_camera(cam, request.app[SECRETS]),
            "status": worker.status.as_dict() if worker else None,
            "overlap": d.overlap[cam.id].as_dict() if cam.id in d.overlap else None,
            "sessions": d.cat.recent_sessions(10, cam.id),
        }
    )


async def camera_sync(request: web.Request) -> web.Response:
    d, cam = _camera(request)
    worker = d.workers.get(cam.id)
    if worker is None or not cam.enabled or not worker.status.connected:
        return _error(409, "camera is not connected or is paused")
    worker.request_sync()
    return web.json_response({"ok": True})


async def camera_restore(request: web.Request) -> web.Response:
    d, cam = _camera(request)
    worker = d.workers.get(cam.id)
    if worker is None:
        return _error(404, "unknown camera")
    worker.request_restore()
    return web.json_response({"ok": True})


async def camera_patch(request: web.Request) -> web.Response:
    d, cam = _camera(request)
    body = await _json(request)
    allowed = {"enabled", "sync_mode", "name"}
    unknown = set(body) - allowed
    if unknown:
        return _error(400, f"cannot change {sorted(unknown)}")
    try:  # validate the merged entry: a bad value must not make the camera vanish
        CameraOptions.model_validate({**cam.model_dump(exclude_none=True), **body})
    except ValueError as err:
        return _error(400, _invalid(err))

    def mutate(raw: dict[str, Any]) -> None:
        for entry in raw.get("cameras", []):
            if entry.get("id") == cam.id:
                entry.update(body)

    await d.update_raw_options(mutate)
    return web.json_response({"ok": True})


async def camera_delete(request: web.Request) -> web.Response:
    d, cam = _camera(request)

    def mutate(raw: dict[str, Any]) -> None:
        raw["cameras"] = [c for c in raw.get("cameras", []) if c.get("id") != cam.id]

    await d.update_raw_options(mutate)
    return web.json_response({"ok": True})


async def camera_wifi(request: web.Request) -> web.Response:
    """Hotspot credentials and the camera's network, for the integration only."""
    d, cam = _camera(request)
    if not request.app[SECRETS]:
        return _error(403, "credentials are only served on the token API")
    if cam.connection != "hotspot":
        return _error(400, "not a hotspot camera")
    try:
        net = d.network_for(cam)
    except ConfigError:
        # No IP to work the network out from: no profile to join with (the network check
        # refuses it), but the kill switch still needs the interface to take down.
        net = None
    return web.json_response(
        {
            "interface": cam.interface,
            "ssid": cam.ssid,
            "password": cam.wifi_password,
            "static_address": net.static_address if net else None,
            "subnet": str(net.network) if net else None,
            "camera": str(net.camera) if net else None,
            # No gateway and no DNS: the default route and name resolution stay at home.
            "gateway": None,
            "ipv4": cam.effective_ipv4,
        }
    )


async def camera_overlap(request: web.Request) -> web.Response:
    """Check the camera's network against the home network now.

    An older integration sends ``known_device_ips`` and ``probe``: nothing is probed
    any more (only networks are compared), so the body is read and ignored.
    """
    d, cam = _camera(request)
    await _json(request)
    report = await d.run_overlap_check(cam.id)
    return web.json_response(report.as_dict())


async def camera_overlap_get(request: web.Request) -> web.Response:
    d, cam = _camera(request)
    report = d.overlap.get(cam.id)
    if report is None:
        report = await d.run_overlap_check(cam.id)
    return web.json_response(report.as_dict())


async def hint(request: web.Request) -> web.Response:
    d = _daemon(request)
    body = await _json(request)
    target = body.get("camera")
    count = 0
    for cam_id, worker in d.workers.items():
        if target in (None, cam_id):
            worker.arrival_hint()
            count += 1
    return web.json_response({"ok": True, "cameras": count})


async def _camera_host(d: Daemon, host: str) -> str:
    return await validate_camera_host(host, allow_loopback=d.config.allow_loopback_cameras)


def _clip_filters(request: web.Request) -> dict[str, Any]:
    q = request.query
    kind = None
    if q.get("kind"):
        try:
            kind = Kind(q["kind"])
        except ValueError as err:
            raise web.HTTPBadRequest(
                text=json.dumps({"error": "unknown kind"}), content_type="application/json"
            ) from err
    try:
        limit = min(int(q.get("limit", "200")), 1000)
        offset = int(q.get("offset", "0"))
    except ValueError as err:
        raise web.HTTPBadRequest(
            text=json.dumps({"error": "limit and offset must be numbers"}),
            content_type="application/json",
        ) from err
    return {
        "camera": q.get("camera"),
        "kind": kind,
        "day": q.get("day"),
        "limit": limit,
        "offset": offset,
    }


async def clips(request: web.Request) -> web.Response:
    d = _daemon(request)
    try:
        rows = d.cat.list_clips(**_clip_filters(request))
    except ValueError:
        return _error(400, "day must be YYYY-MM-DD")
    return web.json_response([d.clip_payload(r.id) for r in rows])


async def clip_days(request: web.Request) -> web.Response:
    d = _daemon(request)
    camera = request.query.get("camera")
    if not camera:
        return _error(400, "camera is required")
    return web.json_response({"camera": camera, "days": d.cat.clip_days(camera)})


def _clip_id(request: web.Request) -> int:
    try:
        return int(request.match_info["clip"])
    except ValueError as err:
        raise web.HTTPNotFound(
            text=json.dumps({"error": "unknown clip"}), content_type="application/json"
        ) from err


async def clip_get(request: web.Request) -> web.Response:
    payload = _daemon(request).clip_payload(_clip_id(request))
    if payload is None:
        return _error(404, "unknown clip")
    return web.json_response(payload)


async def clip_keep(request: web.Request) -> web.Response:
    d = _daemon(request)
    keep = request.path.endswith("/keep")
    if not d.cat.set_keep(_clip_id(request), keep):
        return _error(404, "unknown clip")
    d.bus.publish("clip_keep", clip_id=_clip_id(request), keep=keep)
    return web.json_response({"ok": True, "keep": keep})


async def clip_delete(request: web.Request) -> web.Response:
    d = _daemon(request)
    clip_id = _clip_id(request)
    if d.cat.get_clip(clip_id) is None:
        return _error(404, "unknown clip")
    freed = await d.delete_clip(clip_id)
    d.bus.publish("clip_deleted", clip_id=clip_id)
    return web.json_response({"ok": True, "bytes_freed": freed})


def _clip_file(d: Daemon, clip_id: int, suffix: str | None) -> Path | None:
    """The best existing copy of a clip (or its thumbnail), from the catalogue only."""
    payload = d.clip_payload(clip_id)
    if payload is None or not payload["path"]:
        return None
    path = Path(payload["path"])
    if suffix:
        path = path.with_suffix(suffix)
    roots = (d.config.media_root.resolve(), d.config.share_root.resolve())
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        return None
    if not any(resolved.is_relative_to(root) for root in roots):
        return None
    return resolved


async def clip_file(request: web.Request) -> web.StreamResponse:
    path = _clip_file(_daemon(request), _clip_id(request), None)
    if path is None:
        return _error(404, "file not found")
    return web.FileResponse(path)


async def clip_thumb(request: web.Request) -> web.StreamResponse:
    path = _clip_file(_daemon(request), _clip_id(request), ".jpg")
    if path is None:
        return _error(404, "no thumbnail")
    return web.FileResponse(path)


async def purge(request: web.Request) -> web.Response:
    d = _daemon(request)
    body = await _json(request)
    report = await d.run_purge(dry_run=bool(body.get("dry_run", False)))
    return web.json_response(report.as_dict())


async def storage(request: web.Request) -> web.Response:
    return web.json_response(await asyncio.to_thread(_daemon(request).storage_payload))


MASK = "********"
LOCATION_FIELDS = ("target", "local_folder", "network_folder")


async def storage_location_get(request: web.Request) -> web.Response:
    """The current location settings and the disks and shares that can be chosen."""
    d = _daemon(request)
    opts = d.options.storage
    attached = await asyncio.to_thread(
        attached_storage, d.config.media_root, d.config.share_root, d.config.mountinfo
    )
    return web.json_response(
        {
            "current": {k: getattr(opts, k) for k in LOCATION_FIELDS},
            "attached": attached,
        }
    )


async def storage_location_set(request: web.Request) -> web.Response:
    """Change where new clips go; existing clips are moved separately (``migration``)."""
    d = _daemon(request)
    if d.migration.running:
        return _error(409, "clips are being moved; cancel that first")
    body = await _json(request)
    changes = {k: body[k] for k in LOCATION_FIELDS if k in body}
    if not changes:
        return _error(400, "nothing to change")
    merged = {**d.options.storage.model_dump(), **changes}
    try:
        checked = StorageOptions.model_validate(merged)
    except ValueError as err:
        return _error(400, _invalid(err))
    if checked.target in ("network", "both") and not checked.network_folder:
        return _error(400, "choose a network share or disk")

    def mutate(raw: dict[str, Any]) -> None:
        storage = raw.setdefault("storage", {})
        for key in changes:
            storage[key] = getattr(checked, key)

    await d.update_raw_options(mutate)
    plan = await d.migration_plan()
    return web.json_response(d.migration_payload(plan))


SETTINGS_SECTIONS: dict[str, type[BaseModel]] = {
    "sync": SyncOptions,
    "storage": StorageOptions,
    "retention": RetentionOptions,
}


def _settings_payload(d: Daemon) -> dict[str, Any]:
    opts = d.options
    return {name: getattr(opts, name).model_dump() for name in SETTINGS_SECTIONS}


async def settings_get(request: web.Request) -> web.Response:
    return web.json_response(_settings_payload(_daemon(request)))


async def settings_set(request: web.Request) -> web.Response:
    """Change sync, storage and retention settings; each section is validated whole."""
    d = _daemon(request)
    body = await _json(request)
    unknown = set(body) - set(SETTINGS_SECTIONS)
    if unknown:
        return _error(400, f"cannot change {sorted(unknown)} here")
    checked: dict[str, Any] = {}
    for name, model in SETTINGS_SECTIONS.items():
        changes = body.get(name)
        if changes is None:
            continue
        if not isinstance(changes, dict):
            return _error(400, f"{name} must be an object")
        current = getattr(d.options, name).model_dump()
        stray = set(changes) - set(current)
        if stray:
            return _error(400, f"unknown {name} settings: {sorted(stray)}")
        try:
            checked[name] = (model.model_validate({**current, **changes}), set(changes))
        except ValueError as err:
            return _error(400, f"{name}.{_invalid(err)}")
    storage = checked.get("storage")
    moved = False
    if storage is not None:
        new, keys = storage
        moved = any(getattr(new, k) != getattr(d.options.storage, k) for k in LOCATION_FIELDS)
        if moved and d.migration.running:
            return _error(409, "clips are being moved; cancel that first")
        if new.target in ("network", "both") and not new.network_folder:
            return _error(400, "storage.network_folder: choose a network share or disk")

    def mutate(raw: dict[str, Any]) -> None:
        for name, (model_value, keys) in checked.items():
            section = raw.setdefault(name, {})
            for key in keys:
                section[key] = getattr(model_value, key)

    if checked:
        await d.update_raw_options(mutate)
    out = _settings_payload(d)
    if moved:
        out["migration"] = d.migration_payload(await d.migration_plan())
    return web.json_response(out)


async def migration_get(request: web.Request) -> web.Response:
    d = _daemon(request)
    plan = None if d.migration.running else await d.migration_plan()
    return web.json_response(d.migration_payload(plan))


async def migration_start(request: web.Request) -> web.Response:
    d = _daemon(request)
    try:
        plan = await d.start_migration()
    except ValueError as err:
        return _error(409, str(err))
    return web.json_response(d.migration_payload(plan), status=202)


async def migration_cancel(request: web.Request) -> web.Response:
    d = _daemon(request)
    d.migration.cancel()
    return web.json_response(d.migration_payload())


async def sessions(request: web.Request) -> web.Response:
    d = _daemon(request)
    try:
        limit = max(1, min(int(request.query.get("limit", "50")), 200))
    except ValueError:
        limit = 50
    return web.json_response(d.cat.recent_sessions(limit, request.query.get("camera")))


async def logs(request: web.Request) -> web.Response:
    d = _daemon(request)
    try:
        n = max(1, min(int(request.query.get("lines", "300")), 1000))
    except ValueError:
        n = 300
    return web.json_response({"lines": list(d.logs.lines)[-n:]})


async def options_get(request: web.Request) -> web.Response:
    d = _daemon(request)
    data = d.options.model_dump()
    expose = request.app[SECRETS]
    data["cameras"] = [_redacted_camera(c, expose) for c in d.options.cameras]
    return web.json_response(data)


# ------------------------------------------------------------------- wizard


def _access_points(raw: Any) -> list[dict[str, Any]]:
    """Scan results, cleaned: strings and numbers only, strongest first, no duplicates."""
    best: dict[str, dict[str, Any]] = {}
    for ap in raw if isinstance(raw, list) else []:
        if not isinstance(ap, dict) or not isinstance(ap.get("ssid"), str) or not ap["ssid"]:
            continue
        signal = ap.get("signal") if isinstance(ap.get("signal"), int) else None
        entry = {"ssid": ap["ssid"][:64], "signal": signal, "mode": str(ap.get("mode") or "")[:20]}
        seen = best.get(entry["ssid"])
        if seen is None or (signal or -1) > (seen["signal"] or -1):
            best[entry["ssid"]] = entry
    return sorted(best.values(), key=lambda a: -(a["signal"] or -1))[:100]


async def wizard_wifi_scan(request: web.Request) -> web.Response:
    """Networks a Wi-Fi interface can see: the Supervisor directly, else through Home Assistant."""
    d = _daemon(request)
    interface = request.query.get("interface", "")
    if not interface:
        return _error(400, "interface is required")
    if d.supervisor is not None and d.supervisor.available:
        try:
            aps = await d.supervisor.access_points(interface)
            return web.json_response(
                {"available": True, "via": "app", "accesspoints": _access_points(aps)}
            )
        except SupervisorError:
            pass  # the default role may not scan: ask Home Assistant instead
    result = await d.scan_via_home_assistant(interface)
    if result.get("error"):
        return web.json_response(
            {"available": False, "accesspoints": [], "reason": result["error"]}
        )
    return web.json_response(
        {
            "available": True,
            "via": "home_assistant",
            "accesspoints": _access_points(result.get("accesspoints")),
        }
    )


async def wizard_wifi_scan_result(request: web.Request) -> web.Response:
    """The integration answers a scan request (token port only)."""
    d = _daemon(request)
    if not request.app[SECRETS]:
        return _error(403, "only Home Assistant reports scan results")
    body = await _json(request)
    req = body.get("request")
    if not isinstance(req, str):
        return _error(400, "request is required")
    error = body.get("error")
    result = (
        {"error": str(error)[:200]}
        if error
        else {"accesspoints": _access_points(body.get("accesspoints"))}
    )
    if not d.set_scan_result(req, result):
        return _error(404, "no scan is waiting for that request")
    return web.json_response({"ok": True})


async def wizard_probe(request: web.Request) -> web.Response:
    d = _daemon(request)
    body = await _json(request)
    host = str(body.get("host") or "").strip()
    forced = str(body.get("driver") or "auto")
    from .detect import candidate_hosts

    if host:
        await _camera_host(d, host)
    hosts = [host] if host else candidate_hosts(None)
    assert d.session is not None
    try:
        detection = await detect(d.session, hosts, forced=forced)
    except (UnsupportedCamera, LinkLost):
        return web.json_response({"supported": False, "hosts": hosts})
    await detection.driver.close()
    probe = detection.probe
    return web.json_response(
        {
            "supported": True,
            "driver": probe.driver,
            "host": probe.host,
            "model": probe.model,
            "firmware": probe.firmware,
            "confidence": probe.confidence,
            "capabilities": detection.driver.capabilities.as_dict(),
        }
    )


async def wizard_block(request: web.Request) -> web.Response:
    """Preview a camera's network in the wizard: Home Assistant's address and the check."""
    d = _daemon(request)
    body = await _json(request)
    text = {k: str(body.get(k) or "").strip() or None for k in ("camera_ip", "subnet", "static_address", "interface", "ssid", "id")}  # fmt: skip
    if not text["camera_ip"]:
        raise ConfigError("the camera's address is missing")
    try:
        # The camera as the wizard has it so far: its adapter, when already joined to
        # its SSID by hand, is the camera's network, not a home network.
        cam = CameraOptions.model_validate(
            {"id": text["id"] or "wizard_preview", "connection": "hotspot",
             "interface": text["interface"], "ssid": text["ssid"], "host": text["camera_ip"],
             "subnet": text["subnet"], "static_address": text["static_address"]}
        )  # fmt: skip
    except ValueError as err:
        return _error(400, _invalid(err))
    return web.json_response(d.overlap_report(cam, text["camera_ip"]).as_dict())


async def wizard_storage_test(request: web.Request) -> web.Response:
    d = _daemon(request)
    health = await asyncio.to_thread(d.store_.health)
    return web.json_response(
        {
            "targets": {k: v.as_dict() for k, v in health.items()},
            "network_folder_mounted": (
                d.store_.network_mount_ok(d.options.storage.network_folder)
                if d.options.storage.network_folder
                else None
            ),
        }
    )


JOIN_STATES = ("connecting", "joined", "failed", "manual")


async def wizard_interfaces(request: web.Request) -> web.Response:
    """Wi-Fi interfaces Home Assistant reports, for the hotspot camera's adapter choice."""
    d = _daemon(request)
    return web.json_response(
        {
            "known": d.network.known,
            "error": d.network.error,
            "wireless": [
                {
                    "name": i.name,
                    "enabled": i.enabled,
                    "connected": i.connected,
                    "ssid": i.ssid,
                    "signal": i.signal,
                    "in_use_by": next(
                        (
                            c.id
                            for c in d.options.cameras
                            if c.connection == "hotspot" and c.interface == i.name
                        ),
                        None,
                    ),
                }
                for i in d.network.interfaces
                if i.wireless
            ],
        }
    )


async def camera_join(request: web.Request) -> web.Response:
    """Ask Home Assistant to join this hotspot camera's Wi-Fi."""
    d, cam = _camera(request)
    if cam.connection != "hotspot":
        return _error(400, "not a hotspot camera")
    return web.json_response(d.request_join(cam))


async def camera_join_status(request: web.Request) -> web.Response:
    d, cam = _camera(request)
    return web.json_response(d.join_status(cam))


async def camera_join_result(request: web.Request) -> web.Response:
    """The integration reports how a join went (token API only)."""
    d, cam = _camera(request)
    if not request.app[SECRETS]:
        return _error(403, "only Home Assistant reports join results")
    body = await _json(request)
    state = body.get("state")
    if state not in JOIN_STATES:
        return _error(400, f"state must be one of {list(JOIN_STATES)}")
    reason = body.get("reason")
    # Long enough for an overlap explanation, which names every clashing network.
    d.set_join_result(cam.id, str(state), str(reason)[:2000] if reason else None)
    if state == "joined":
        # The link is up now: show it (the cached view is up to 15 s old) and probe the
        # camera every few seconds instead of at the idle pace.
        await d.network.refresh()
        worker = d.workers.get(cam.id)
        if worker is not None:
            worker.arrival_hint()
    return web.json_response({"ok": True})


async def wizard_save_camera(request: web.Request) -> web.Response:
    d = _daemon(request)
    body = await _json(request)
    existing = d.options.camera(str(body.get("id") or ""))
    if existing is not None and body.get("wifi_password") in (None, "", MASK):
        # Editing without retyping the password: keep the stored one.
        body["wifi_password"] = existing.wifi_password
    try:
        cam = CameraOptions.model_validate(body)
    except ValueError as err:
        return _error(400, _invalid(err))
    problem = network_problem(cam) if cam.connection == "hotspot" else None
    if problem:  # no IP, a host name, or a subnet and addresses that do not fit together
        return _error(400, problem[0].upper() + problem[1:])
    if cam.host:
        await _camera_host(d, cam.host)
    entry = {k: v for k, v in cam.model_dump().items() if v is not None}

    def mutate(raw: dict[str, Any]) -> None:
        cams = raw.setdefault("cameras", [])
        if cam.connection == "hotspot":
            # Only a camera on a network of its own is supported: refuse one that overlaps
            # a network Home Assistant is on, and say which, before anything is saved.
            # Checked here, under the options lock, against the cameras as written now:
            # two saves at once must not both pass. ConfigError answers 400.
            saved = []
            for item in cams:
                if isinstance(item, dict) and item.get("id") != cam.id:
                    with contextlib.suppress(ValueError):  # a broken entry is reported apart
                        saved.append(CameraOptions.model_validate(item))
            report = d.overlap_report(cam, cam.camera_ip, saved)
            if report.blocked:
                raise ConfigError(report.message())
        for i, existing in enumerate(cams):
            if existing.get("id") == cam.id:
                cams[i] = entry
                return
        cams.append(entry)

    await d.update_raw_options(mutate)
    return web.json_response({"ok": True, "camera": entry["id"]})


async def wizard_capture_profile(request: web.Request) -> web.Response:
    d = _daemon(request)
    body = await _json(request)
    host = str(body.get("host") or "").strip()
    if not host:
        return _error(400, "host is required")
    await _camera_host(d, host)
    assert d.session is not None
    bundle = await capture_profile(d.session, host)
    return web.json_response(bundle)


async def wizard_station(request: web.Request) -> web.Response:
    """Novatek: send home Wi-Fi credentials and switch the camera to station mode."""
    d = _daemon(request)
    body = await _json(request)
    host, ssid, password = (str(body.get(k) or "") for k in ("host", "ssid", "password"))
    if not (host and ssid and password):
        return _error(400, "host, ssid and password are required")
    await _camera_host(d, host)
    from .drivers.http import CameraHttp
    from .drivers.novatek import NovatekDriver

    assert d.session is not None
    driver = NovatekDriver(CameraHttp(d.session))
    driver.attach(host)
    if await driver.probe(host) is None:
        return _error(400, "this is not a Novatek camera")
    await driver.move_to_station(ssid, password)
    return web.json_response({"ok": True})


# --------------------------------------------------------------------- apps


async def _close_sockets(app: web.Application) -> None:
    """Close push sockets on shutdown so a connected integration cannot delay the stop."""
    for ws in list(app[SOCKETS]):
        await ws.close(code=aiohttp.WSCloseCode.GOING_AWAY, message=b"shutting down")


def _add_routes(app: web.Application) -> None:
    app[SOCKETS] = set()
    app.on_shutdown.append(_close_sockets)
    r = app.router
    r.add_get("/healthz", healthz)
    r.add_get(f"{API}/info", info)
    r.add_get(f"{API}/status", status)
    r.add_get(f"{API}/ws", websocket)
    r.add_get(f"{API}/cameras", cameras)
    r.add_get(f"{API}/cameras/{{camera}}", camera_get)
    r.add_patch(f"{API}/cameras/{{camera}}", camera_patch)
    r.add_delete(f"{API}/cameras/{{camera}}", camera_delete)
    r.add_post(f"{API}/cameras/{{camera}}/sync", camera_sync)
    r.add_post(f"{API}/cameras/{{camera}}/restore", camera_restore)
    r.add_get(f"{API}/cameras/{{camera}}/wifi", camera_wifi)
    r.add_get(f"{API}/cameras/{{camera}}/overlap", camera_overlap_get)
    r.add_post(f"{API}/cameras/{{camera}}/overlap", camera_overlap)
    r.add_post(f"{API}/hint", hint)
    r.add_get(f"{API}/clips", clips)
    r.add_get(f"{API}/clip-days", clip_days)
    r.add_get(f"{API}/clips/{{clip}}", clip_get)
    r.add_post(f"{API}/clips/{{clip}}/keep", clip_keep)
    r.add_post(f"{API}/clips/{{clip}}/unkeep", clip_keep)
    r.add_delete(f"{API}/clips/{{clip}}", clip_delete)
    r.add_get(f"{API}/clips/{{clip}}/file", clip_file)
    r.add_get(f"{API}/clips/{{clip}}/thumb", clip_thumb)
    r.add_post(f"{API}/purge", purge)
    r.add_get(f"{API}/storage", storage)
    r.add_get(f"{API}/settings", settings_get)
    r.add_patch(f"{API}/settings", settings_set)
    r.add_get(f"{API}/storage/location", storage_location_get)
    r.add_patch(f"{API}/storage/location", storage_location_set)
    r.add_get(f"{API}/storage/migration", migration_get)
    r.add_post(f"{API}/storage/migration", migration_start)
    r.add_delete(f"{API}/storage/migration", migration_cancel)
    r.add_get(f"{API}/logs", logs)
    r.add_get(f"{API}/sessions", sessions)
    r.add_get(f"{API}/options", options_get)
    r.add_get(f"{API}/wizard/wifi-scan", wizard_wifi_scan)
    r.add_post(f"{API}/wizard/probe", wizard_probe)
    r.add_post(f"{API}/wizard/block", wizard_block)
    r.add_get(f"{API}/wizard/storage-test", wizard_storage_test)
    r.add_post(f"{API}/wizard/camera", wizard_save_camera)
    r.add_post(f"{API}/wizard/capture-profile", wizard_capture_profile)
    r.add_post(f"{API}/wizard/station", wizard_station)
    r.add_get(f"{API}/wizard/interfaces", wizard_interfaces)
    r.add_post(f"{API}/wizard/wifi-scan-result", wizard_wifi_scan_result)
    r.add_post(f"{API}/cameras/{{camera}}/join", camera_join)
    r.add_get(f"{API}/cameras/{{camera}}/join", camera_join_status)
    r.add_post(f"{API}/cameras/{{camera}}/join-result", camera_join_result)


def build_api_app(daemon: Daemon) -> web.Application:
    """Integration API: bearer token on every route except /healthz."""
    app = web.Application(middlewares=[token_middleware(daemon.token), errors_middleware])
    app[DAEMON] = daemon
    app[SECRETS] = True
    _add_routes(app)
    return app


def _versioned_index() -> str:
    """index.html with ``?v=<content hash>`` on the script and style URLs.

    Browsers (and the Home Assistant app) keep an embedded panel's files cached; a URL
    that changes whenever the file changes is the only reliable way to ship an update.
    """
    page = (STATIC_DIR / "index.html").read_text("utf-8")
    for name in ("app.js", "style.css"):
        digest = hashlib.sha256((STATIC_DIR / name).read_bytes()).hexdigest()[:12]
        page = page.replace(f'"static/{name}"', f'"static/{name}?v={digest}"')
    return page


def build_ui_app(daemon: Daemon) -> web.Application:
    """Ingress app: static SPA plus the same routes, Supervisor proxy only."""
    app = web.Application(
        middlewares=[ingress_middleware(daemon.config.ingress_allow), errors_middleware]
    )
    app[DAEMON] = daemon
    app[SECRETS] = False
    _add_routes(app)

    page = _versioned_index()

    async def index(request: web.Request) -> web.StreamResponse:
        # Always revalidated; the script and style it names change URL with their content.
        return web.Response(
            text=page, content_type="text/html", headers={"Cache-Control": "no-cache"}
        )

    @web.middleware
    async def static_headers(request: web.Request, handler: Any) -> web.StreamResponse:
        response: web.StreamResponse = await handler(request)
        if request.path.startswith("/static/"):
            # A versioned URL never changes content: cache it. An unversioned one must
            # be checked every time, so an old copy can never outlive an update.
            versioned = "v" in request.query
            response.headers["Cache-Control"] = (
                "public, max-age=31536000, immutable" if versioned else "no-cache"
            )
        return response

    app.middlewares.append(static_headers)
    app.router.add_get("/", index)
    app.router.add_static("/static", STATIC_DIR, show_index=False)
    return app


__all__ = ["TARGET_LOCAL", "TARGET_NETWORK", "build_api_app", "build_ui_app"]
