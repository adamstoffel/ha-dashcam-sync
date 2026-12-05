"""``dashcam-syncd``: wires every module together and runs until stopped."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import logging
import os
import secrets
import signal
import socket
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web

from . import API_VERSION, __version__
from .catalog import TARGET_LOCAL, TARGET_NETWORK, Catalog
from .engine import CameraWorker, SyncContext, Timing
from .errors import ConfigError
from .events import EventBus
from .migrate import Migration, MigrationPlan, plan_migration
from .netblock import (
    CameraNetwork,
    OverlapReport,
    camera_network,
    check_overlap,
    find_conflicts,
    parse_networks,
)
from .network import NetworkMonitor, camera_reachable
from .options import (
    HOTSPOT_NEEDS_IP,
    AppOptions,
    CameraOptions,
    invalid_camera_entries,
    network_problem,
    parse_options,
    validate_cameras,
)
from .postprocess import PostProcessor
from .restoreflag import RestoreFlags
from .retention import PurgeReport, RetentionService, seconds_until
from .storage import StorageManager
from .supervisor import (
    FileOptionsStore,
    OptionsStore,
    SupervisorClient,
    SupervisorError,
    SupervisorOptionsStore,
)

_LOGGER = logging.getLogger(__name__)

MIN_TOKEN_LENGTH = 32
JOIN_TIMEOUT = 45.0  # seconds to wait for Home Assistant to answer a join request
# Seconds a join may stay "connecting": the integration checks the link for 45 s, then scans.
JOIN_CONNECT_TIMEOUT = 120.0
SCAN_TIMEOUT = 25.0  # seconds to wait for Home Assistant to answer a Wi-Fi scan

NETWORK_POLL = 15.0
NETWORK_POLL_JOINED = 5.0
OVERLAP_RECHECK = 60.0  # seconds; the check only compares networks
SHIP_INTERVAL = 60.0
NETWORK_OFFLINE_REPAIR_AFTER = 3600.0
OPTIONS_POLL = 2.0
OPTIONS_SYNC = 15.0  # seconds between checks for options edited in the Configuration tab
TAKEN_DOWN_KEY = "taken_down"  # catalog key: the clashes behind cameras taken down


@dataclass(slots=True)
class DaemonConfig:
    """Paths and ports; the defaults match the app container."""

    data_dir: Path = Path("/data")
    media_root: Path = Path("/media")
    share_root: Path = Path("/share")
    options_path: Path | None = None
    api_port: int = 8100
    ui_port: int = 8099
    bind_host: str = "0.0.0.0"
    ingress_allow: tuple[str, ...] = ("172.30.32.2",)
    timing: Timing = field(default_factory=Timing)
    network_poll: float = NETWORK_POLL
    hub_push_interval: float = 30.0
    allow_loopback_cameras: bool = False  # tests and scripts/dev.py only
    use_supervisor: bool = True
    mountinfo: str | None = None
    api_token: str | None = None

    def __post_init__(self) -> None:
        if self.options_path is None:
            self.options_path = self.data_dir / "options.json"


class LogRing(logging.Handler):
    """Keeps the last log lines for the ingress Logs page."""

    def __init__(self, size: int = 1000) -> None:
        super().__init__()
        self.lines: deque[str] = deque(maxlen=size)
        self.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%H:%M:%S")
        )

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


class Daemon:
    def __init__(self, config: DaemonConfig) -> None:
        self.config = config
        self.options = AppOptions()
        self.raw_options: dict[str, Any] = {}
        self.parse_problems: dict[str, str] = {}
        self.validation: dict[str, list[str]] = {}
        self.workers: dict[str, CameraWorker] = {}
        self.bus = EventBus()
        self.logs = LogRing()
        self.token = ""
        self.instance_id = ""
        self.session: aiohttp.ClientSession | None = None
        self.catalog: Catalog | None = None
        self.storage: StorageManager | None = None
        self.retention: RetentionService | None = None
        self.post: PostProcessor | None = None
        self.flags: RestoreFlags | None = None
        self.network = NetworkMonitor(None)
        self.supervisor: SupervisorClient | None = None
        self.installed_version: str = __version__
        self.store: OptionsStore | None = None
        self.overlap: dict[str, OverlapReport] = {}
        self.overlap_checked: dict[str, float] = {}
        self.route_unsafe: dict[str, str] = {}
        # Cameras taken down for the network they were on, with what it overlapped: the
        # repair says so until the camera's network is checked again and passes, or Home
        # Assistant is back on its Wi-Fi (taking the Wi-Fi down ends the overlap itself).
        # Kept in the catalog: after a restart nothing live shows the clash any more.
        # This map, ``workers``, ``overlap`` and ``route_unsafe`` are replaced, never
        # changed in place: the status is built from them on a worker thread.
        self.taken_down: dict[str, dict[str, Any]] = {}
        self.last_purge: dict[str, Any] | None = None
        self._tasks: list[asyncio.Task[None]] = []
        self._background: set[asyncio.Task[None]] = set()
        self._options_lock = asyncio.Lock()
        # Taken by everything that moves or deletes clip files: shipping, retention,
        # deletes, and the clip mover (per clip). Never held across an await.
        self.files_lock = threading.Lock()
        self.migration = Migration()
        # Hotspot joins asked for from the panel; Home Assistant (the integration) does them.
        self.joins: dict[str, dict[str, Any]] = {}
        # Integrations on the push socket: socket id -> the release each one sent (None
        # for one too old to say). Replaced, never changed in place: the status is built
        # on a worker thread, which must never see the dict change while it reads it.
        self.integration_links: dict[int, str | None] = {}
        # Wi-Fi scans asked of Home Assistant: the app's role may not scan itself.
        self.scans: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._runners: list[web.AppRunner] = []
        self._options_mtime = 0.0
        self._stop = asyncio.Event()
        self._started = time.time()
        self.discovery_uuid: str | None = None

    # ------------------------------------------------------------ properties

    @property
    def cat(self) -> Catalog:
        assert self.catalog is not None
        return self.catalog

    @property
    def store_(self) -> StorageManager:
        assert self.storage is not None
        return self.storage

    # ------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        cfg = self.config
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        logging.getLogger().addHandler(self.logs)
        self.token = self._load_token()
        self.instance_id = self._load_instance_id()
        self.session = aiohttp.ClientSession()
        token = os.environ.get("SUPERVISOR_TOKEN", "")
        if cfg.use_supervisor and token:
            self.supervisor = SupervisorClient(self.session, token)
            self.network = NetworkMonitor(self.supervisor)
            assert cfg.options_path is not None
            self.store = SupervisorOptionsStore(self.supervisor, cfg.options_path)
        else:
            assert cfg.options_path is not None
            self.store = FileOptionsStore(cfg.options_path)
        self.catalog = Catalog(cfg.data_dir / "catalog.db")
        self.taken_down = _clashes(self.cat.kv_get(TAKEN_DOWN_KEY))
        self.flags = RestoreFlags(cfg.data_dir / "restore")
        await self._load_options(initial=True)
        self.post = PostProcessor(
            self.cat,
            lambda: self.options.sync,
            lambda: self.options.storage,
            self._on_post_done,
        )
        self.post.start()
        self._build_storage()
        with contextlib.suppress(OSError):
            self.store_.clean_leftovers()
        self._resume_post_processing()
        await self.network.refresh()
        self._sync_workers()

        from .api import build_api_app, build_ui_app

        await self._serve(build_api_app(self), cfg.api_port)
        await self._serve(build_ui_app(self), cfg.ui_port)

        for coro in (
            self._options_loop(),
            self._network_loop(),
            self._overlap_loop(),
            self._retention_loop(),
            self._ship_loop(),
            self._hub_loop(),
        ):
            self._tasks.append(asyncio.create_task(coro))
        await self._announce()
        _LOGGER.info("Dashcam Sync %s started with %d camera(s)", __version__, len(self.workers))

    def _resume_post_processing(self) -> None:
        """Clips whose post-processing was interrupted by a stop or crash are picked up again."""
        assert self.post is not None
        resumed = 0
        for target in (TARGET_LOCAL, "spool"):
            for clip, copy in self.cat.copies_for_target(target):
                if clip.post_status != "pending" or not copy.path:
                    continue
                path = Path(copy.path)
                remuxed = path.with_suffix(".mp4")
                if not path.exists() and path.suffix.lower() == ".ts" and remuxed.exists():
                    # Older versions deleted the original before recording the remux.
                    self.cat.add_copy(clip.id, copy.target, str(remuxed), remuxed.stat().st_size)
                    path = remuxed
                if path.exists():
                    self.post.submit(clip.id, path)
                    resumed += 1
        if resumed:
            _LOGGER.info("Resuming post-processing of %d clip(s)", resumed)

    async def _serve(self, app: web.Application, port: int) -> None:
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=5.0)
        await runner.setup()
        site = web.TCPSite(runner, self.config.bind_host, port)
        await site.start()
        self._runners.append(runner)

    def bound_port(self, index: int) -> int:
        """Actual port of the nth server (for tests that bind port 0)."""
        site = next(iter(self._runners[index].sites))
        server = site._server
        assert isinstance(server, asyncio.Server) and server.sockets
        return int(server.sockets[0].getsockname()[1])

    async def stop(self) -> None:
        """Graceful stop: every camera is restored before the app exits."""
        self._stop.set()
        # A clip move stops after the clip in hand; an interrupted one resumes next time.
        self.migration.cancel()
        moving = [t for t in self._background if not t.done()]
        if moving:
            await asyncio.wait(moving, timeout=5)
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        await asyncio.gather(*(w.stop() for w in self.workers.values()), return_exceptions=True)
        if self.post is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.post.stop(), 10)
        for runner in self._runners:
            await runner.cleanup()
        if self.supervisor is not None and self.discovery_uuid:
            with contextlib.suppress(SupervisorError):
                await self.supervisor.delete_discovery(self.discovery_uuid)
        if self.session is not None:
            await self.session.close()
        if self.catalog is not None:
            self.catalog.close()
        logging.getLogger().removeHandler(self.logs)

    async def wait(self) -> None:
        await self._stop.wait()

    def request_stop(self) -> None:
        self._stop.set()

    def _configured_token(self) -> str:
        """A token the owner typed into the app configuration, for manual integration setup."""
        try:
            raw = json.loads((self.config.options_path or Path()).read_text("utf-8"))
        except (OSError, ValueError):
            return ""
        token = raw.get("api_token") if isinstance(raw, dict) else None
        if not isinstance(token, str) or not token.strip():
            return ""
        token = token.strip()
        if len(token) < MIN_TOKEN_LENGTH:
            _LOGGER.warning(
                "Ignoring api_token: it needs at least %d characters. Using a generated one.",
                MIN_TOKEN_LENGTH,
            )
            return ""
        _LOGGER.info("Using the API token from the app configuration")
        return token

    def _load_token(self) -> str:
        if self.config.api_token:
            return self.config.api_token
        if configured := self._configured_token():
            return configured
        path = self.config.data_dir / "api_token"
        try:
            token = path.read_text("utf-8").strip()
        except FileNotFoundError:
            token = ""
        if len(token) < MIN_TOKEN_LENGTH:
            token = secrets.token_urlsafe(32)
            path.write_text(token, "utf-8")
            path.chmod(0o600)
        return token

    def _load_instance_id(self) -> str:
        """A stable id for this app instance. It must survive a token rotation."""
        path = self.config.data_dir / "instance_id"
        try:
            value = path.read_text("utf-8").strip()
        except FileNotFoundError:
            value = ""
        if len(value) < 16:
            value = secrets.token_hex(8)
            path.write_text(value, "utf-8")
        return value

    async def _announce(self) -> None:
        """Offer ourselves to Core through Supervisor discovery."""
        if self.supervisor is None or not self.supervisor.available:
            return
        host = socket.gethostname()
        try:
            data = await self.supervisor._request("GET", "/addons/self/info")
            host = (data or {}).get("hostname") or host
            # The installed version (a local build carries a timestamp): shown in the
            # panel so it is plain which build is running.
            installed = (data or {}).get("version")
            if isinstance(installed, str) and installed:
                self.installed_version = installed
        except SupervisorError:
            pass
        try:
            self.discovery_uuid = await self.supervisor.post_discovery(
                "dashcam_sync",
                {"host": host, "port": self.config.api_port, "token": self.token},
            )
            _LOGGER.info(
                "Offered to Home Assistant through Supervisor discovery (%s:%d)",
                host,
                self.config.api_port,
            )
        except SupervisorError as err:
            _LOGGER.warning("Discovery failed (manual setup still works): %s", err)

    # ---------------------------------------------------------------- options

    async def _load_options(self, initial: bool = False) -> bool:
        assert self.store is not None and self.config.options_path is not None
        path = self.config.options_path
        try:
            mtime = path.stat().st_mtime
        except FileNotFoundError:
            mtime = 0.0
        if not initial and mtime == self._options_mtime:
            return False
        self._options_mtime = mtime
        raw = await self.store.read()
        previous = self.options
        self.raw_options = raw
        self.parse_problems = invalid_camera_entries(raw)
        try:
            self.options = parse_options(raw)
        except ValueError as err:
            _LOGGER.error("Options rejected, keeping the previous ones: %s", err)
            self.options = previous
            return False
        level = getattr(logging, self.options.log_level.upper(), logging.INFO)
        logging.getLogger().setLevel(level)
        if not initial and previous.log_level != self.options.log_level:
            _LOGGER.info("log_level changed: restarting the app")
            if self.supervisor is not None:
                with contextlib.suppress(SupervisorError):
                    await self.supervisor.restart_self()
            else:
                self.request_stop()
        self._revalidate()
        return True

    def _revalidate(self) -> None:
        storage = self.storage
        self.validation = validate_cameras(
            self.options,
            network_mount_ok=storage.network_mount_ok if storage else None,
        )

    def _build_storage(self) -> None:
        if self.migration.running:
            # The destination just changed: the running move is aimed at the old one.
            self.migration.cancel()
        self.storage = StorageManager(
            self.cat,
            self.options.storage,
            media_root=self.config.media_root,
            share_root=self.config.share_root,
            min_free_percent=self.options.retention.min_free_percent,
            mountinfo=self.config.mountinfo,
        )
        self.retention = RetentionService(self.cat, self.storage, self.options.retention)
        self._revalidate()

    async def _options_loop(self) -> None:
        last_sync = 0.0
        while True:
            await asyncio.sleep(OPTIONS_POLL)
            try:
                store = self.store
                if (
                    isinstance(store, SupervisorOptionsStore)
                    and time.monotonic() - last_sync >= OPTIONS_SYNC
                ):
                    # Configuration-tab edits only reach the Supervisor, not the file.
                    last_sync = time.monotonic()
                    async with self._options_lock:
                        with contextlib.suppress(SupervisorError):
                            await store.sync()
                if await self._load_options():
                    self._build_storage()
                    self._sync_workers()
                    self.overlap_checked.clear()
                    self.bus.publish("options")
            except Exception:
                _LOGGER.exception("Reloading options failed")

    def _sync_workers(self) -> None:
        """Hot reload: add, update and remove camera workers without a restart."""
        wanted = {c.id: c for c in self.options.cameras}
        workers = dict(self.workers)  # replaced, never changed in place (see __init__)
        for cam_id in list(workers):
            if cam_id not in wanted:
                removed = workers.pop(cam_id)
                task = asyncio.create_task(removed.stop())
                self._background.add(task)
                task.add_done_callback(self._background.discard)
        created: list[CameraWorker] = []
        for cam_id, cam in wanted.items():
            existing = workers.get(cam_id)
            if existing is None:
                workers[cam_id] = CameraWorker(self._context(), cam)
                created.append(workers[cam_id])
            else:
                existing.update(cam)
        self.workers = workers
        for worker in created:
            worker.start()

    def _context(self) -> SyncContext:
        assert self.session is not None and self.flags is not None and self.post is not None
        return SyncContext(
            session=self.session,
            catalog=self.cat,
            storage=lambda: self.store_,
            bus=self.bus,
            flags=self.flags,
            post=self.post,
            sync_options=lambda: self.options.sync,
            link_up=self._link_up,
            blocked=self.blocked_reasons,
            gateway=self._gateway_for,
            after_session=self._after_session,
            timing=self.config.timing,
        )

    # ------------------------------------------------------------- link state

    async def _link_up(self, cam: CameraOptions) -> bool:
        matches = self.network.link_matches(cam)
        if matches is False:
            return False
        return await camera_reachable(cam, self._gateway_for(cam))

    def _gateway_for(self, cam: CameraOptions) -> str | None:
        iface = self.network.interface(cam.interface) if cam.interface else None
        return iface.gateway if iface else None

    def blocked_reasons(self, camera_id: str) -> list[str]:
        reasons = list(self.validation.get(camera_id, []))
        report = self.overlap.get(camera_id)
        if report is not None and report.blocked:
            reasons.append(report.result)
        unsafe = self.route_unsafe.get(camera_id)
        if unsafe == "default_route_moved":
            reasons.append("default_route_changed")
        elif unsafe == "subnet_overlap" and unsafe not in reasons:
            reasons.append(unsafe)  # still on an overlapping network its options moved off
        return reasons

    # ----------------------------------------------------------------- hooks

    async def _on_post_done(self, clip: Any, path: Path) -> None:
        assert self.storage is not None
        camera = clip.camera
        thumb = path.with_suffix(".jpg")
        self.bus.publish(
            "clip",
            camera=camera,
            clip=self.clip_payload(clip.id),
            event_clip=clip.kind.value == "event",
            thumbnail=str(thumb) if thumb.exists() else None,
        )
        if clip.kind.value == "event":
            owner = self.workers.get(camera)
            if owner is not None:
                owner.status.last_event_clip = clip.start.isoformat()
                owner.publish_status()  # subscribers must see it, not only pollers
        await asyncio.to_thread(self._ship_safely)

    def _ship_safely(self) -> None:
        try:
            if self.storage is not None:
                with self.files_lock:
                    self.storage.ship_pending()
        except OSError as err:
            _LOGGER.warning("Shipping to the network target failed: %s", err)
        except Exception:  # never let one bad copy stop shipping for good
            _LOGGER.exception("Shipping to the network target failed")

    async def _after_session(self) -> None:
        """Retention runs after each sync as well as daily."""
        await self.run_purge(dry_run=False)

    async def run_purge(self, *, dry_run: bool) -> PurgeReport:
        assert self.retention is not None
        retention = self.retention

        def purge() -> PurgeReport:
            with self.files_lock:
                return retention.run(dry_run=dry_run)

        report = await asyncio.to_thread(purge)
        if not dry_run:
            self.last_purge = {"ts": time.time(), **report.as_dict()}
            self.last_purge.pop("clips", None)
            self.bus.publish(
                "purge_completed", count=len(report.deleted), bytes_freed=report.bytes_freed
            )
        return report

    async def delete_clip(self, clip_id: int) -> int:
        """Delete a clip everywhere (the delete action), between other file work."""
        retention = self.retention
        assert retention is not None

        def delete() -> int:
            with self.files_lock:
                return retention.delete_clip_everywhere(clip_id)

        return await asyncio.to_thread(delete)

    # ------------------------------------------------------------ Wi-Fi join

    def join_profile(self, cam: CameraOptions) -> dict[str, Any]:
        """The Wi-Fi profile Home Assistant needs for a hotspot camera (no password)."""
        out: dict[str, Any] = {
            "interface": cam.interface,
            "ssid": cam.ssid,
            "ipv4": cam.effective_ipv4,
            "gateway": None,
            "dns": None,
            "ipv6": "disabled",
        }
        try:
            net = self.network_for(cam)
            report = self.overlap_report(cam)
        except ConfigError:
            return out
        if report.blocked:
            # Never hand out a profile the network check refuses: typed in by hand, it
            # would put Home Assistant on a network that overlaps one it is on.
            out["refused"] = report.message()
            return out
        out.update(address=net.static_address, subnet=str(net.network), camera=str(net.camera))
        return out

    def request_join(self, cam: CameraOptions) -> dict[str, Any]:
        """Ask Home Assistant to join a camera hotspot; it answers with ``set_join_result``."""
        state: dict[str, Any]
        if not self.integration_links:
            state = {"state": "manual", "reason": "integration_not_connected"}
        else:
            state = {"state": "requested", "reason": None}
            self.bus.publish("join_wifi", camera=cam.id)
        self.joins[cam.id] = {**state, "ts": time.time()}
        return self.join_status(cam)

    async def scan_via_home_assistant(self, interface: str) -> dict[str, Any]:
        """Ask the integration to scan (Home Assistant may; this app's role may not)."""
        if not self.integration_links:
            return {"error": "integration_not_connected"}
        request = secrets.token_hex(6)
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self.scans[request] = future
        self.bus.publish("scan_wifi", interface=interface, request=request)
        try:
            return await asyncio.wait_for(future, SCAN_TIMEOUT)
        except TimeoutError:
            return {"error": "no_answer"}
        finally:
            self.scans.pop(request, None)

    def set_scan_result(self, request: str, result: dict[str, Any]) -> bool:
        future = self.scans.get(request)
        if future is None or future.done():
            return False
        future.set_result(result)
        return True

    def set_join_result(self, camera_id: str, state: str, reason: str | None) -> None:
        self.joins[camera_id] = {"state": state, "reason": reason, "ts": time.time()}
        if state == "joined":  # on its Wi-Fi again: the live check speaks for it now
            self._set_taken_down(camera_id, None)

    def _set_taken_down(self, camera_id: str, clash: dict[str, Any] | None) -> None:
        """Record why a camera's Wi-Fi was taken down (``None`` clears it), and keep it."""
        if clash is None:
            if camera_id not in self.taken_down:
                return
            self.taken_down = {k: v for k, v in self.taken_down.items() if k != camera_id}
        elif self.taken_down.get(camera_id) == clash:
            return
        else:
            self.taken_down = {**self.taken_down, camera_id: clash}
        if self.catalog is not None:
            self.catalog.kv_set(TAKEN_DOWN_KEY, self.taken_down)

    def join_status(self, cam: CameraOptions) -> dict[str, Any]:
        join = dict(self.joins.get(cam.id) or {"state": "idle", "reason": None, "ts": None})
        waited = time.time() - (join["ts"] or 0)
        if (join["state"] == "requested" and waited > JOIN_TIMEOUT) or (
            join["state"] == "connecting" and waited > JOIN_CONNECT_TIMEOUT
        ):
            join = {"state": "manual", "reason": "no_answer", "ts": join["ts"]}
            self.joins[cam.id] = join
        worker = self.workers.get(cam.id)
        iface = self.network.interface(cam.interface) if cam.interface else None
        return {
            **join,
            "camera_connected": bool(worker and worker.status.connected),
            "interface": (
                {"enabled": iface.enabled, "connected": iface.connected, "ssid": iface.ssid}
                if iface is not None
                else None
            ),
            "profile": self.join_profile(cam),
        }

    # ----------------------------------------------------------- moving clips

    async def migration_plan(self) -> MigrationPlan:
        return await asyncio.to_thread(plan_migration, self.cat, self.store_)

    def migration_payload(self, plan: MigrationPlan | None = None) -> dict[str, Any]:
        return {
            "plan": plan.as_dict() if plan is not None else None,
            "job": self.migration.state.as_dict(),
        }

    async def start_migration(self) -> MigrationPlan:
        """Start moving clips to where the current settings put them.

        Raises ``ValueError`` with a short reason when there is nothing to do or the move
        cannot start (already running, destination offline).
        """
        if self.migration.running:
            raise ValueError("already_running")
        plan = await self.migration_plan()
        if not plan.moves:
            raise ValueError("nothing_to_move")
        if plan.blocked:
            raise ValueError(plan.blocked)
        loop = asyncio.get_running_loop()
        storage = self.store_

        def progress(state: Any) -> None:  # called from the worker thread
            loop.call_soon_threadsafe(lambda: self.bus.publish("migration", **state.as_dict()))

        self.migration.begin(plan)
        self.bus.publish("migration", **self.migration.state.as_dict())

        async def run() -> None:
            await asyncio.to_thread(
                self.migration.run, self.cat, storage, self.files_lock, progress
            )

        task = asyncio.create_task(run())
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return plan

    # ------------------------------------------------------------- background

    async def _network_loop(self) -> None:
        while True:
            await self.network.refresh()
            self._check_route_safety()
            joined = any(self.network.link_matches(c) for c in self.options.cameras if c.enabled)
            await asyncio.sleep(
                min(self.config.network_poll, NETWORK_POLL_JOINED)
                if joined
                else self.config.network_poll
            )

    def _check_route_safety(self) -> None:
        """While Home Assistant is joined to a camera, it must stay safe to be.

        The default route must still be wired, and the network Home Assistant is on with
        the camera must not overlap another one it is on. Either way the integration's
        kill switch takes the camera's interface down (the "safety" event, and the
        snapshot on reconnect). The overlap is judged on the adapter's live addresses (the
        profile Home Assistant applied), not on the camera's options, and only while the
        interface is joined to that camera's SSID: an adapter on another network is never
        taken down for it.
        """
        hotspot_ifaces = {c.interface for c in self.options.cameras if c.interface}
        route_ok = self.network.default_route_ok({i for i in hotspot_ifaces if i})
        unsafe: dict[str, str] = {}
        # Paused or not: pausing stops the syncing, not the Wi-Fi Home Assistant is on.
        for cam in self.options.cameras:
            if cam.connection != "hotspot":
                continue
            on_it = self.network.joined_to(cam.interface, cam.ssid) or (
                cam.enabled and bool(self.network.link_matches(cam))  # SSID not reported
            )
            conflicts = self.live_conflicts(cam)
            if route_ok is False and on_it:
                unsafe[cam.id] = "default_route_moved"
            elif conflicts:
                unsafe[cam.id] = "subnet_overlap"
                self._set_taken_down(
                    cam.id,
                    {
                        "subnet": ", ".join(str(net) for net in self.live_networks(cam)),
                        "conflicts": conflicts,
                    },
                )
        if unsafe != self.route_unsafe:
            self.route_unsafe = unsafe
            self.bus.publish("safety", route_unsafe=sorted(self.route_unsafe))

    async def verify_router(self) -> bool:
        return await self.network.router_answers()

    async def _overlap_loop(self) -> None:
        """Keep every hotspot camera's network checked against the home network.

        The check is a comparison of networks (nothing is probed), so it runs often:
        a home network that changes, or a camera subnet edited by hand, shows soon.
        """
        while True:
            for cam in self.options.cameras:
                if not cam.enabled or cam.connection != "hotspot":
                    continue
                last = self.overlap_checked.get(cam.id, 0.0)
                if time.time() - last < OVERLAP_RECHECK:
                    continue
                try:
                    await self.run_overlap_check(cam.id)
                except ConfigError as err:
                    _LOGGER.debug("Overlap check skipped for %s: %s", cam.id, err)
            await asyncio.sleep(30)

    def network_for(self, cam: CameraOptions, camera_ip: str | None = None) -> CameraNetwork:
        """The camera's network and Home Assistant's address on it, from the options.

        Only the IP set for the camera is used, never a guess such as a driver's usual
        address: the overlap check and Home Assistant's address both depend on it.
        """
        ip = camera_ip or cam.camera_ip
        if not ip:
            raise ConfigError(network_problem(cam) or HOTSPOT_NEEDS_IP)
        return camera_network(ip, cam.subnet, cam.static_address)

    def home_networks(
        self, cam: CameraOptions | None = None, cameras: list[CameraOptions] | None = None
    ) -> list[Any]:
        """Networks Home Assistant is on, apart from the cameras' own Wi-Fi.

        A hotspot camera's interface is left out only while it is joined to that
        camera's SSID: an adapter on any other network (the home Wi-Fi, say) counts.
        Another camera's joined adapter is not dropped: ``camera_networks`` names it.
        ``cam`` adds a camera that is not saved yet, from the wizard; ``cameras`` stands
        in for the saved ones (the options being written, when a save is checked).
        """
        cams = [c for c in self._cameras(cameras) if c.connection == "hotspot"]
        if cam is not None:
            cams = [c for c in cams if c.id != cam.id] + [cam]
        own = {
            c.interface for c in cams if c.interface and self.network.joined_to(c.interface, c.ssid)
        }
        return self.network.home_networks({i for i in own if i})

    def camera_networks(
        self, cam: CameraOptions, cameras: list[CameraOptions] | None = None
    ) -> list[tuple[str, Any]]:
        """The networks the other hotspot cameras hold, by name.

        An enabled camera holds the network its options give. A camera whose Wi-Fi is
        joined also holds the network its adapter is on, paused or not, and even if its
        options have moved on since: Home Assistant is on that network until it leaves.
        """
        out: list[tuple[str, Any]] = []
        for other in self._cameras(cameras):
            if other.id == cam.id or other.connection != "hotspot":
                continue
            name = other.name or other.id
            held = []
            if other.enabled:
                try:
                    held.append(self.network_for(other).network)
                except ConfigError:  # not checkable yet: its own check says so
                    pass
            held += self.live_networks(other)
            out += [(name, net) for net in dict.fromkeys(held)]
        return out

    def _cameras(self, cameras: list[CameraOptions] | None) -> list[CameraOptions]:
        return self.options.cameras if cameras is None else cameras

    def live_networks(self, cam: CameraOptions) -> list[Any]:
        """The networks the camera's adapter is on, while it is up on that camera's SSID.

        Up means joined and with its address in place (IPv4 ready): while it is still
        authenticating, its addresses carry no routes yet.
        """
        if not self.network.joined_to(cam.interface, cam.ssid):
            return []
        iface = self.network.interface(cam.interface)
        if iface is None or not iface.ready:
            return []
        nets = parse_networks(iface.addresses)
        # A gateway outside those networks is reached through a host route of its own: an
        # older point-to-point profile (192.168.0.254/32, the camera at 192.168.0.1).
        gateway = parse_networks([iface.gateway] if iface.gateway else [])
        return nets + [g for g in gateway if not any(g.subnet_of(net) for net in nets)]

    def live_conflicts(self, cam: CameraOptions) -> list[str]:
        """What the network Home Assistant is on with this camera overlaps, right now.

        The kill switch acts on this: the profile Home Assistant applied stays until it
        is replaced, whatever the camera's options say since, and pausing leaves it up.
        """
        live = self.live_networks(cam)
        if not live:
            return []
        homes = self.home_networks(cam)
        others = [
            (other.name or other.id, net)
            for other in self.options.cameras
            if other.id != cam.id and other.connection == "hotspot"
            for net in self.live_networks(other)
        ]
        conflicts = [conflict for net in live for conflict in find_conflicts(net, homes, others)]
        return list(dict.fromkeys(conflicts))  # an address and its gateway in one network

    def overlap_report(
        self,
        cam: CameraOptions,
        camera_ip: str | None = None,
        cameras: list[CameraOptions] | None = None,
    ) -> OverlapReport:
        """The check for ``cam``, saved or not, without remembering it.

        With the Supervisor in use, no network read yet means nothing to compare: that is
        never reported as clear (only the dev mode, with no Supervisor, has no networks).
        ``cameras`` stands in for the saved cameras, as in ``home_networks``.
        """
        if self.network.supervised and not self.network.known:
            return OverlapReport("network_unknown", self.network_for(cam, camera_ip))
        return check_overlap(
            self.network_for(cam, camera_ip),
            self.home_networks(cam, cameras),
            self.camera_networks(cam, cameras),
        )

    async def run_overlap_check(self, camera_id: str) -> OverlapReport:
        """Is the camera's network clear of every network Home Assistant uses?"""
        cam = self.options.camera(camera_id)
        if cam is None:
            raise ConfigError(f"unknown camera {camera_id}")
        if cam.connection != "hotspot":
            raise ConfigError("the network check only applies to hotspot cameras")
        try:
            report = self.overlap_report(cam)
        except ConfigError:
            # Nothing to check (its options say why): an earlier report must not linger,
            # in the panel or behind the kill switch.
            if camera_id in self.overlap:
                self.overlap = {k: v for k, v in self.overlap.items() if k != camera_id}
                self.bus.publish("overlap", camera=camera_id, report=None)
                self._check_route_safety()
            raise
        previous = self.overlap.get(camera_id)
        self.overlap = {**self.overlap, camera_id: report}
        self.overlap_checked[camera_id] = time.time()
        if not report.blocked and self.route_unsafe.get(camera_id) != "subnet_overlap":
            self._set_taken_down(camera_id, None)  # checked again and clear: the repair goes
        if previous is None or previous.result != report.result:
            if report.blocked:
                _LOGGER.warning("%s: %s", cam.id, report.message())
            self.bus.publish("overlap", camera=camera_id, report=report.as_dict())
            self._check_route_safety()  # a joined camera that now overlaps is dropped now
        return report

    async def _retention_loop(self) -> None:
        while True:
            await asyncio.sleep(seconds_until(self.options.retention.purge_time))
            try:
                await self.run_purge(dry_run=False)
            except Exception:
                _LOGGER.exception("Scheduled purge failed")
            await asyncio.sleep(61)

    async def _hub_loop(self) -> None:
        """Push hub-level state (storage, issues, network, overlap) when it changes.

        Camera statuses are pushed as they change; everything else would go stale
        for a subscriber that never polls, so it is pushed here.
        """
        last = ""
        while True:
            try:
                as_of = self.bus.mark()
                payload = await asyncio.to_thread(self._hub_snapshot)
                encoded = json.dumps(payload, sort_keys=True, default=str)
                if encoded != last:
                    last = encoded
                    self.bus.publish("hub", as_of=as_of, **payload)
            except Exception:
                _LOGGER.exception("Building the hub snapshot failed")
            await asyncio.sleep(self.config.hub_push_interval)

    async def status_with_rev(self) -> dict[str, Any]:
        """The status plus ``rev``: every pushed event up to it is reflected in the answer."""
        rev = self.bus.mark()
        return {**await asyncio.to_thread(self.status_payload), "rev": rev}

    def _hub_snapshot(self) -> dict[str, Any]:
        full = self.status_payload()
        return {k: full[k] for k in ("storage", "issues", "network", "overlap")}

    async def _ship_loop(self) -> None:
        while True:
            await asyncio.sleep(SHIP_INTERVAL)
            try:
                await asyncio.to_thread(self._ship_safely)
            except Exception:
                _LOGGER.exception("Shipping loop iteration failed")

    # --------------------------------------------------------------- payloads

    def clip_payload(self, clip_id: int) -> dict[str, Any] | None:
        clip = self.cat.get_clip(clip_id)
        if clip is None or clip.status == "deleted":
            return None
        copies = self.cat.copies(clip_id)
        best = None
        for target in (TARGET_LOCAL, TARGET_NETWORK, "spool"):
            best = next((c for c in copies if c.target == target and c.path), None)
            if best:
                break
        data = clip.as_dict()
        data["copies"] = [
            {"target": c.target, "path": c.path, "size": c.size, "state": c.state} for c in copies
        ]
        data["path"] = best.path if best else None
        data["thumbnail"] = str(Path(best.path).with_suffix(".jpg")) if best and best.path else None
        return data

    def issues(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []

        def add(key: str, camera: str | None = None, **placeholders: Any) -> None:
            out.append({"key": key, "camera": camera, "placeholders": placeholders})

        hotspot = [c for c in self.options.cameras if c.enabled and c.connection == "hotspot"]
        if hotspot and self.network.known and not self.network.has_wifi_adapter:
            add("no_wifi_adapter")
        for cam_id, reasons in self.validation.items():
            add("camera_invalid", cam_id, reasons=reasons)
        for name, problem in self.parse_problems.items():
            add("camera_invalid", None, entry=name, reasons=[problem])
        overlapping = set()
        for cam_id, report in self.overlap.items():
            if report.result == "subnet_overlap":  # not known yet is no repair: it passes
                overlapping.add(cam_id)
                add(
                    "subnet_overlap",
                    cam_id,
                    subnet=report.network.describe(),
                    conflicts=report.conflicts,
                )
        for cam_id, why in self.route_unsafe.items():
            if why == "default_route_moved":
                add("default_route_changed", cam_id, reason=why)
        for cam_id, clash in self.taken_down.items():
            if cam_id not in overlapping and self.options.camera(cam_id) is not None:
                # Taken down for the network it was on, which no report covers (a paused
                # camera, or one whose options moved on): the repair still names the clash.
                add("subnet_overlap", cam_id, **clash)
        for cam_id, worker in self.workers.items():
            status = worker.status
            if status.restore_pending and status.sync_status in ("idle", "error"):
                add("camera_playback_mode", cam_id)
            if status.unsupported:
                add("unsupported_camera", cam_id)
            if self.cat.consecutive_sessions_with(cam_id, "list_failed") >= 3:
                add("listing_keeps_failing", cam_id)
        if self.storage is not None:
            since = self.storage.network_offline_since
            if since is not None and time.time() - since > NETWORK_OFFLINE_REPAIR_AFTER:
                add("network_target_offline")
            for name, health in self.storage.health().items():
                floor = (
                    self.options.retention.network_min_free_percent
                    if name == TARGET_NETWORK
                    else self.options.retention.min_free_percent
                )
                if health.online and health.total_bytes:
                    percent = 100.0 * health.free_bytes / health.total_bytes
                    if floor and percent < floor:
                        add("storage_low", None, target=name, free_percent=round(percent, 1))
        return out

    def storage_payload(self) -> dict[str, Any]:
        health = {k: v.as_dict() for k, v in self.store_.health().items()}
        since = self.store_.network_offline_since
        return {
            "targets": health,
            "mode": self.options.storage.target,
            "network_offline_since": since,
            "network_online": bool(health.get(TARGET_NETWORK, {}).get("online"))
            if TARGET_NETWORK in health
            else None,
            "last_purge": self.last_purge,
            "migration": self.migration.state.as_dict(),
        }

    def uptime(self) -> int:
        return round(time.time() - self._started)

    def link_integration(self, key: int, version: str | None) -> None:
        self.integration_links = {**self.integration_links, key: version}

    def unlink_integration(self, key: int) -> None:
        self.integration_links = {k: v for k, v in self.integration_links.items() if k != key}

    def integration_payload(self) -> dict[str, Any]:
        """Whether the Dashcam Sync integration is connected, and if it is the same release."""
        links = self.integration_links  # one read: the loop may swap in a new dict meanwhile
        connected = bool(links)
        version = next((v for v in links.values() if v), None)
        return {
            "connected": connected,
            "version": version,
            "app_release": __version__,
            "matches": connected and version == __version__,
        }

    def status_payload(self) -> dict[str, Any]:
        return {
            "api_version": API_VERSION,
            "app_version": self.installed_version,
            "integration": self.integration_payload(),
            "uptime": self.uptime(),
            "cameras": {cid: w.status.as_dict() for cid, w in self.workers.items()},
            "storage": self.storage_payload(),
            "issues": self.issues(),
            "network": {
                "known": self.network.known,
                "wifi_adapter": self.network.has_wifi_adapter if self.network.known else None,
                "interfaces": [i.as_dict() for i in self.network.interfaces],
                "error": self.network.error,
            },
            "overlap": {cid: r.as_dict() for cid, r in self.overlap.items()},
            # Cameras whose Wi-Fi must be taken down now: the integration acts on this
            # on every snapshot too, so a restart or reconnect cannot miss it.
            "route_unsafe": sorted(self.route_unsafe),
        }

    # -------------------------------------------------------- option editing

    async def update_raw_options(self, mutate: Any) -> None:
        """Read-modify-write the raw options; the file watcher applies them."""
        assert self.store is not None
        async with self._options_lock:  # concurrent edits must not overwrite each other
            if isinstance(self.store, SupervisorOptionsStore):
                # Start from the Supervisor's copy: a Configuration-tab edit may not have
                # reached the file yet, and must not be overwritten.
                with contextlib.suppress(SupervisorError):
                    await self.store.sync()
            raw = json.loads(json.dumps(await self.store.read() or self.raw_options))
            mutate(raw)
            await self.store.write(raw)
            # Apply now, whatever the file's timestamp says.
            self._options_mtime = 0.0
            await self._load_options()
            self._build_storage()
            self._sync_workers()
            self.overlap_checked.clear()
            self.bus.publish("options")


def now_iso() -> str:
    return dt.datetime.now(dt.UTC).isoformat()


def _clashes(stored: Any) -> dict[str, dict[str, Any]]:
    """The stored clashes, keeping only entries the repair can show."""
    if not isinstance(stored, dict):
        return {}
    return {
        str(cam_id): {"subnet": clash["subnet"], "conflicts": list(clash["conflicts"])}
        for cam_id, clash in stored.items()
        if isinstance(clash, dict)
        and isinstance(clash.get("subnet"), str)
        and isinstance(clash.get("conflicts"), list)
    }


def main() -> None:  # pragma: no cover - process entry point
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )

    async def run() -> None:
        daemon = Daemon(
            DaemonConfig(
                data_dir=Path(os.environ.get("DASHCAM_DATA", "/data")),
                media_root=Path(os.environ.get("DASHCAM_MEDIA", "/media")),
                share_root=Path(os.environ.get("DASHCAM_SHARE", "/share")),
            )
        )
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, daemon.request_stop)
        await daemon.start()
        await daemon.wait()
        await daemon.stop()

    asyncio.run(run())


if __name__ == "__main__":  # pragma: no cover
    main()
