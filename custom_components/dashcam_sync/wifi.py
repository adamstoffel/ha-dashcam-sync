"""The one module that touches Core's Supervisor client.

Core's Supervisor client is not a documented API for custom integrations, so
every use of it lives here, wrapped to fail soft: when anything is missing or
changes, callers fall back to guided manual setup (the exact values to type
under Settings, System, Network) instead of breaking.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import time
from dataclasses import dataclass
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.hassio import is_hassio

_LOGGER = logging.getLogger(__name__)

# How long a join may take to come up before it counts as failed. NetworkManager gives up
# on a wrong passphrase after about ten seconds; a good one connects well inside this.
JOIN_VERIFY_TIMEOUT = 45.0
JOIN_VERIFY_POLL = 3.0
# NetworkManager has given up when the interface is neither connected nor activating
# this long after the profile went in; no need to wait out JOIN_VERIFY_TIMEOUT then.
JOIN_GAVE_UP_AFTER = 9.0
# A weak link loses handshake frames, and many dashcams then drop the client as if
# its password were wrong. A later try often gets through: try this many times, waiting
# out wpa_supplicant's 10 to 20 s block of the access point in between.
JOIN_ATTEMPTS = 3
JOIN_RETRY_DELAY = 22.0


class WifiUnavailable(HomeAssistantError):
    """Wi-Fi cannot be managed from here: use the manual steps."""


class WifiLinkFailed(WifiUnavailable):
    """The Supervisor took the profile but the link did not come up (it said so itself)."""


# The Supervisor waits for NetworkManager to activate the profile and, when that
# fails (a wrong passphrase, the camera out of range), answers with this error.
ACTIVATION_FAILED = "activating connection failed"


@dataclass(frozen=True, slots=True)
class WifiInterface:
    name: str
    connected: bool
    enabled: bool
    ssid: str | None
    # The link is up and has its IPv4 address. ``connected`` alone is not that: the
    # Supervisor counts a connection that is still activating (authenticating, for one) as
    # connected, and ``ssid`` is the profile's, not the access point's.
    ready: bool = False


@dataclass(frozen=True, slots=True)
class WifiProfile:
    """The values the options flow shows for manual setup."""

    interface: str
    ssid: str
    password: str
    address: str
    prefix: int
    # The camera's network, e.g. 192.168.200.0/24; it never overlaps a home network.
    subnet: str

    def as_placeholders(self) -> dict[str, str]:
        return {
            "interface": self.interface,
            "ssid": self.ssid,
            "address": self.address,
            "prefix": str(self.prefix),
            "subnet": self.subnet,
        }


class UnsupportedProfile(ValueError):
    """The app sent a profile this release never applies (an older app's point-to-point one)."""


def profile_from_api(wifi: dict[str, Any]) -> WifiProfile:
    """Build the profile from the app's ``/cameras/<id>/wifi`` answer.

    An older app answers with a point-to-point profile: a /32 address with the camera as
    its gateway. This release applies no gateway (the camera's network gets a route of
    its own), so that profile would leave no route to the camera, in place of one that
    worked: it is refused, and the app must be updated first.
    """
    iface = ipaddress.ip_interface(wifi["static_address"])
    if wifi.get("gateway") or iface.network.prefixlen == iface.max_prefixlen:
        raise UnsupportedProfile(
            f"the app sent a point-to-point profile ({iface}, camera {wifi.get('gateway')}) "
            "from an older release. Update the Dashcam Sync app, then join again."
        )
    return WifiProfile(
        interface=str(wifi["interface"]),
        ssid=str(wifi["ssid"]),
        password=str(wifi.get("password") or ""),
        address=str(iface.ip),
        prefix=iface.network.prefixlen,
        subnet=str(iface.network),
    )


def _client(hass: HomeAssistant) -> Any:
    if not is_hassio(hass):
        raise WifiUnavailable("Home Assistant is not running with a Supervisor")
    try:
        from homeassistant.components.hassio.handler import get_supervisor_client
    except ImportError as err:  # the helper moved in a Core update
        raise WifiUnavailable("Supervisor client not available") from err
    return get_supervisor_client(hass)


async def async_list_wifi_interfaces(
    hass: HomeAssistant, *, reload: bool = False
) -> list[WifiInterface]:
    """Wireless interfaces the host has (empty means no usable adapter).

    ``reload`` first asks the Supervisor to re-read the host network, so a connection that
    just came up (or failed) shows at once.
    """
    client = _client(hass)
    if reload:
        try:
            await client.network.reload()
        except Exception as err:  # the cached state is still worth reading
            _LOGGER.debug("Network reload failed: %s", err)
    try:
        info = await client.network.info()
    except Exception as err:
        raise WifiUnavailable(f"cannot read network info: {err}") from err
    out: list[WifiInterface] = []
    for iface in info.interfaces:
        if str(getattr(iface.type, "value", iface.type)) != "wireless":
            continue
        out.append(
            WifiInterface(
                name=iface.interface,
                connected=bool(iface.connected),
                enabled=bool(iface.enabled),
                ssid=iface.wifi.ssid if iface.wifi else None,
                ready=bool(getattr(getattr(iface, "ipv4", None), "ready", False)),
            )
        )
    return out


async def async_scan_access_points(hass: HomeAssistant, interface: str) -> list[dict[str, Any]]:
    """Networks the interface can see, as Search networks under Settings > System > Network does."""
    client = _client(hass)
    try:
        found = await client.network.access_points(interface)
    except Exception as err:
        raise WifiUnavailable(f"scan failed: {err}") from err
    out: list[dict[str, Any]] = []
    for ap in found:
        mode = getattr(ap, "mode", None)
        out.append(
            {
                "ssid": getattr(ap, "ssid", None),
                "signal": getattr(ap, "signal", None),
                "mode": str(getattr(mode, "value", mode) or ""),
            }
        )
    return out


async def async_apply_profile(hass: HomeAssistant, profile: WifiProfile) -> None:
    """Join the camera hotspot with Home Assistant's address on the camera's network.

    Infrastructure mode, the camera's SSID with a WPA passphrase, a static IPv4
    address with no gateway and no DNS servers, and IPv6 disabled: the camera's
    network gets a route of its own, and the default route and name resolution stay
    on the home network. The app only allows this for a camera network that overlaps
    no network Home Assistant is on.
    """
    client = _client(hass)
    try:
        from aiohasupervisor.models.network import (
            AuthMethod,
            InterfaceMethod,
            IPv4Config,
            IPv6Config,
            NetworkInterfaceConfig,
            WifiConfig,
            WifiMode,
        )
    except ImportError as err:
        raise WifiUnavailable("Supervisor client models changed") from err
    config = NetworkInterfaceConfig(
        enabled=True,
        wifi=WifiConfig(
            mode=WifiMode.INFRASTRUCTURE,
            method=AuthMethod.WPA_PSK if profile.password else AuthMethod.OPEN,
            ssid=profile.ssid,
            psk=profile.password or None,
        ),
        ipv4=IPv4Config(
            method=InterfaceMethod.STATIC,
            address=[ipaddress.IPv4Interface(f"{profile.address}/{profile.prefix}")],
            gateway=None,
            nameservers=[],
        ),
        ipv6=IPv6Config(method=InterfaceMethod.DISABLED),
    )
    try:
        await _post_interface_update(client, profile.interface, config)
    except Exception as err:
        if ACTIVATION_FAILED in str(err).lower():
            raise WifiLinkFailed(str(err)) from err
        raise WifiUnavailable(f"the Supervisor refused the Wi-Fi profile: {err}") from err


async def _post_interface_update(client: Any, interface: str, config: Any) -> None:
    """``network.update_interface`` with the Wi-Fi key the Supervisor actually accepts.

    aiohasupervisor (0.3 to at least 0.11) serialises the Wi-Fi security as
    ``method``, but the Supervisor's schema calls it ``auth`` and rejects the whole
    request ("extra keys not allowed @ data['wifi']['method']"), so a protected
    hotspot could never be joined. Send the same payload with the key renamed;
    when the client's internals are not there, fall back to the library call.
    """
    payload = config.to_dict()
    wifi = payload.get("wifi")
    if isinstance(wifi, dict) and "method" in wifi:
        wifi["auth"] = wifi.pop("method")
    raw = getattr(client.network, "_client", None)
    if raw is None or not hasattr(raw, "post"):
        await client.network.update_interface(interface, config)
        return
    await raw.post(f"network/interface/{interface}/update", json=payload)


async def async_disconnect(hass: HomeAssistant, interface: str) -> None:
    """Kill switch: take the interface down so nothing is routed to the car."""
    client = _client(hass)
    try:
        from aiohasupervisor.models.network import NetworkInterfaceConfig
    except ImportError as err:
        raise WifiUnavailable("Supervisor client models changed") from err
    try:
        await client.network.update_interface(interface, NetworkInterfaceConfig(enabled=False))
    except Exception as err:
        raise WifiUnavailable(f"could not disconnect {interface}: {err}") from err


async def async_announced_wifi_adapters(hass: HomeAssistant) -> list[str]:
    """Wireless adapters Home Assistant announces itself on (it should not)."""
    try:
        from homeassistant.components import network
    except ImportError:  # pragma: no cover
        return []
    try:
        adapters = await network.async_get_adapters(hass)
    except Exception:  # the network integration is optional here
        _LOGGER.debug("Cannot read network adapters", exc_info=True)
        return []
    return [a["name"] for a in adapters if a["enabled"] and a["name"].startswith(("wl", "wlan"))]


async def async_join_camera(
    hass: HomeAssistant, api: Any, camera_id: str
) -> tuple[str, str | None]:
    """Join a hotspot camera's Wi-Fi when the panel asks; returns ``(state, reason)``.

    The same checks as the options flow: the camera's network must overlap no network
    Home Assistant is on, the adapter must exist, and anything the Supervisor client
    cannot do falls back to manual setup. They are made again before every try: the
    home network or the camera's settings can change during the wait between tries.
    """
    result: tuple[str, str | None] = ("failed", "not_connected")
    for attempt in range(1, JOIN_ATTEMPTS + 1):
        checked = await _profile_to_join(hass, api, camera_id)
        if not isinstance(checked, WifiProfile):
            return checked
        profile = checked
        try:
            await async_apply_profile(hass, profile)
        except WifiLinkFailed:
            # The profile was fine and the link failed: say why, as when it fails later.
            await _report_connecting(api, camera_id)
            result = await async_why_not_joined(hass, profile)
        except WifiUnavailable as err:
            return "manual", str(err)
        else:
            await _report_connecting(api, camera_id)
            result = await async_verify_join(hass, profile)
        # Only a camera that is there and turned us away is worth another try.
        if result != ("failed", "wrong_password") or attempt == JOIN_ATTEMPTS:
            return result
        _LOGGER.info(
            "The camera refused Home Assistant on %s (try %d of %d); trying again",
            profile.ssid, attempt, JOIN_ATTEMPTS,
        )  # fmt: skip
        await asyncio.sleep(JOIN_RETRY_DELAY)
    return result


async def _profile_to_join(
    hass: HomeAssistant, api: Any, camera_id: str
) -> WifiProfile | tuple[str, str | None]:
    """The camera's profile, as the app has it now, or why it must not be joined."""
    from .api import DashcamSyncError  # local import keeps this module free of the client

    try:
        report = await api.async_overlap(camera_id)
        profile = profile_from_api(await api.async_wifi(camera_id))
    except UnsupportedProfile as err:
        return "failed", f"app_outdated: {err}"
    except (DashcamSyncError, KeyError, ValueError) as err:
        return "failed", f"app_unavailable: {err}"
    if report.get("blocked"):
        # Never join a network that overlaps home (or that could not be checked yet):
        # the app's message names the clash.
        key = "network_unknown" if report.get("result") == "network_unknown" else "subnet_overlap"
        message = report.get("message")
        return "failed", f"{key}: {message}" if message else key
    try:
        adapters = await async_list_wifi_interfaces(hass)
    except WifiUnavailable as err:
        return "manual", str(err)
    if profile.interface not in {a.name for a in adapters}:
        return "failed", f"no_adapter: {profile.interface}"
    return profile


async def _report_connecting(api: Any, camera_id: str) -> None:
    """The profile is in: tell the app, which also restarts its wait for an answer."""
    try:
        await api.async_join_result(camera_id, "connecting", None)
    except Exception:  # an older app has no "connecting" state; the final answer still counts
        _LOGGER.debug("The app did not take the connecting state for %s", camera_id)


async def async_verify_join(
    hass: HomeAssistant,
    profile: WifiProfile,
    *,
    wait: float = JOIN_VERIFY_TIMEOUT,
    poll: float = JOIN_VERIFY_POLL,
    gave_up_after: float = JOIN_GAVE_UP_AFTER,
) -> tuple[str, str | None]:
    """Wait for the interface to come up on the camera's network, and say why if it does not.

    The Supervisor accepts a profile before NetworkManager tries it, so an accepted profile
    is not a joined network. A wrong passphrase only shows as the interface never
    connecting while the camera's network is in range, so that is what is checked.
    """
    started = time.monotonic()
    deadline = started + wait
    while True:
        await asyncio.sleep(poll)
        gave_up = False
        try:
            for iface in await async_list_wifi_interfaces(hass, reload=True):
                if iface.name != profile.interface:
                    continue
                if iface.ready and iface.connected and iface.ssid == profile.ssid:
                    return "joined", None  # up with its address, not still authenticating
                # Neither up nor still trying (connected covers activating): it failed.
                gave_up = not iface.connected and time.monotonic() - started >= gave_up_after
        except WifiUnavailable as err:
            _LOGGER.debug("Could not read the interface state: %s", err)
        if gave_up or time.monotonic() >= deadline:
            break
    return await async_why_not_joined(hass, profile)


async def async_why_not_joined(hass: HomeAssistant, profile: WifiProfile) -> tuple[str, str]:
    """The link never came up: the camera's network in range means the passphrase."""
    try:
        visible = {ap.get("ssid") for ap in await async_scan_access_points(hass, profile.interface)}
    except WifiUnavailable:
        return "failed", "not_connected"
    return "failed", "wrong_password" if profile.ssid in visible else "not_in_range"
