"""The Supervisor wrapper: every failure mode falls back instead of raising raw errors."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import voluptuous as vol
from homeassistant.core import HomeAssistant

from custom_components.dashcam_sync import wifi
from custom_components.dashcam_sync.wifi import WifiUnavailable


def iface(name: str, kind: str, connected: bool = True, ssid: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        interface=name,
        type=SimpleNamespace(value=kind),
        connected=connected,
        enabled=True,
        wifi=SimpleNamespace(ssid=ssid) if ssid else None,
    )


@pytest.fixture
def supervisor() -> MagicMock:
    client = MagicMock()
    client.network.info = AsyncMock(
        return_value=SimpleNamespace(
            interfaces=[
                iface("eth0", "ethernet"),
                iface("wlan0", "wireless", True, "HOME"),
                iface("wlan1", "wireless", False),
            ]
        )
    )
    client.network.update_interface = AsyncMock()
    # What update_interface does inside: POST the model's dict. The profile goes
    # through here, checked against the Supervisor's own schema (below).
    client.network._client.post = AsyncMock()
    return client


# The Supervisor's schema for POST /network/interface/<name>/update
# (supervisor/api/network.py, SCHEMA_UPDATE): it rejects unknown keys.
SUPERVISOR_UPDATE = vol.Schema(
    {
        vol.Optional("ipv4"): {
            vol.Optional("address"): [str],
            vol.Optional("method"): vol.In(["disabled", "static", "auto"]),
            vol.Optional("gateway"): str,
            vol.Optional("nameservers"): [str],
        },
        vol.Optional("ipv6"): dict,
        vol.Optional("wifi"): {
            vol.Optional("mode"): vol.In(["infrastructure", "mesh", "adhoc", "ap"]),
            vol.Optional("auth"): vol.In(["open", "wep", "wpa-psk"]),
            vol.Optional("ssid"): str,
            vol.Optional("psk"): str,
        },
        vol.Optional("enabled"): bool,
    }
)


def posted(client: MagicMock) -> tuple[str, dict]:
    """The request the Supervisor received, validated the way it validates it."""
    call = client.network._client.post.call_args
    return call.args[0], SUPERVISOR_UPDATE(call.kwargs["json"])


@pytest.fixture
def hassio(supervisor: MagicMock):  # type: ignore[no-untyped-def]
    with (
        patch("custom_components.dashcam_sync.wifi.is_hassio", return_value=True),
        patch(
            "homeassistant.components.hassio.handler.get_supervisor_client", return_value=supervisor
        ),
    ):
        yield supervisor


PROFILE = wifi.profile_from_api(
    {
        "interface": "wlan0",
        "ssid": "CAM",
        "password": "pw123456",
        "static_address": "192.168.200.254/24",
    }
)


def test_profile_from_api() -> None:
    assert (
        PROFILE.address == "192.168.200.254"
        and PROFILE.prefix == 24
        and PROFILE.subnet == "192.168.200.0/24"
    )
    assert PROFILE.as_placeholders() == {
        "interface": "wlan0", "ssid": "CAM", "address": "192.168.200.254", "prefix": "24", "subnet": "192.168.200.0/24",
    }  # fmt: skip
    assert (
        wifi.profile_from_api(
            {"interface": "w", "ssid": "s", "static_address": "10.0.0.2/30"}
        ).password
        == ""
    )


@pytest.mark.parametrize(
    "answer",
    [
        {"static_address": "192.168.0.254/32", "gateway": "192.168.0.1"},  # an older app
        {"static_address": "192.168.0.254/32"},  # no network to route to the camera on
        {"static_address": "192.168.200.254/24", "gateway": "192.168.200.1"},
    ],
)
def test_a_point_to_point_profile_is_refused(answer: dict) -> None:
    """Applied without its gateway, an older app's /32 profile leaves no route to the
    camera, replacing one that worked: refused instead, with what to do."""
    with pytest.raises(wifi.UnsupportedProfile, match="Update the Dashcam Sync app"):
        wifi.profile_from_api({"interface": "wlan0", "ssid": "CAM", **answer})
    assert issubclass(wifi.UnsupportedProfile, ValueError)  # every caller already stops
    # The current app sends "gateway": null with the camera's own network.
    current = {"interface": "wlan0", "ssid": "CAM", "static_address": "192.168.200.254/24"}
    ok = wifi.profile_from_api({**current, "gateway": None})
    assert ok.subnet == "192.168.200.0/24"


async def test_not_hassio_means_manual(hass: HomeAssistant) -> None:
    with pytest.raises(WifiUnavailable):
        await wifi.async_list_wifi_interfaces(hass)
    with pytest.raises(WifiUnavailable):
        await wifi.async_apply_profile(hass, PROFILE)
    with pytest.raises(WifiUnavailable):
        await wifi.async_disconnect(hass, "wlan0")


async def test_missing_client_helper_means_manual(hass: HomeAssistant) -> None:
    with (
        patch("custom_components.dashcam_sync.wifi.is_hassio", return_value=True),
        patch.dict("sys.modules", {"homeassistant.components.hassio.handler": None}),
        pytest.raises(WifiUnavailable),
    ):
        await wifi.async_list_wifi_interfaces(hass)


async def test_lists_only_wireless_interfaces(hass: HomeAssistant, hassio: MagicMock) -> None:
    result = await wifi.async_list_wifi_interfaces(hass)
    assert [(i.name, i.connected, i.ssid) for i in result] == [
        ("wlan0", True, "HOME"),
        ("wlan1", False, None),
    ]
    hassio.network.info.side_effect = RuntimeError("boom")
    with pytest.raises(WifiUnavailable):
        await wifi.async_list_wifi_interfaces(hass)


async def test_apply_profile_writes_the_camera_network_without_gateway_or_dns(
    hass: HomeAssistant, hassio: MagicMock
) -> None:
    await wifi.async_apply_profile(hass, PROFILE)
    path, body = posted(hassio)  # a key the Supervisor does not know fails here
    assert path == "network/interface/wlan0/update" and body["enabled"] is True
    assert body["wifi"] == {
        "mode": "infrastructure", "auth": "wpa-psk", "ssid": "CAM", "psk": "pw123456"
    }  # fmt: skip
    assert body["ipv4"]["method"] == "static"
    assert body["ipv4"]["address"] == ["192.168.200.254/24"]
    assert "gateway" not in body["ipv4"] or body["ipv4"]["gateway"] is None
    assert body["ipv4"]["nameservers"] == []  # default route stays on Ethernet
    assert body["ipv6"]["method"] == "disabled"

    open_profile = wifi.profile_from_api(
        {"interface": "wlan0", "ssid": "OPEN", "static_address": "10.0.0.2/30"}
    )
    await wifi.async_apply_profile(hass, open_profile)
    assert posted(hassio)[1]["wifi"]["auth"] == "open"

    hassio.network._client.post.side_effect = RuntimeError("denied")
    with pytest.raises(WifiUnavailable):
        await wifi.async_apply_profile(hass, PROFILE)


async def test_the_library_model_alone_would_be_refused(hass: HomeAssistant) -> None:
    """Why the profile is not sent with update_interface: its dict says ``method``."""
    from aiohasupervisor.models.network import AuthMethod, NetworkInterfaceConfig, WifiConfig

    raw = NetworkInterfaceConfig(wifi=WifiConfig(method=AuthMethod.WPA_PSK, ssid="X")).to_dict()
    with pytest.raises(vol.Invalid):
        SUPERVISOR_UPDATE(raw)


async def test_without_client_internals_the_library_call_is_used(
    hass: HomeAssistant, hassio: MagicMock
) -> None:
    hassio.network._client = None
    await wifi.async_apply_profile(hass, PROFILE)
    assert hassio.network.update_interface.await_args.args[0] == "wlan0"


async def test_disconnect(hass: HomeAssistant, hassio: MagicMock) -> None:
    await wifi.async_disconnect(hass, "wlan0")
    interface, config = hassio.network.update_interface.call_args.args
    assert interface == "wlan0" and config.enabled is False and config.ipv4 is None
    hassio.network.update_interface.side_effect = RuntimeError("denied")
    with pytest.raises(WifiUnavailable):
        await wifi.async_disconnect(hass, "wlan0")


async def test_models_import_failure_means_manual(hass: HomeAssistant, hassio: MagicMock) -> None:
    with patch.dict("sys.modules", {"aiohasupervisor.models.network": None}):
        with pytest.raises(WifiUnavailable):
            await wifi.async_apply_profile(hass, PROFILE)
        with pytest.raises(WifiUnavailable):
            await wifi.async_disconnect(hass, "wlan0")


async def test_announced_adapters(hass: HomeAssistant) -> None:
    adapters = [
        {"name": "eth0", "enabled": True},
        {"name": "wlan0", "enabled": True},
        {"name": "wlp3s0", "enabled": False},
    ]
    with patch("homeassistant.components.network.async_get_adapters", return_value=adapters):
        assert await wifi.async_announced_wifi_adapters(hass) == ["wlan0"]
    with patch(
        "homeassistant.components.network.async_get_adapters", side_effect=RuntimeError("x")
    ):
        assert await wifi.async_announced_wifi_adapters(hass) == []


def wifi_state(connected: bool, ssid: str | None, ready: bool | None = None) -> list:
    return [
        wifi.WifiInterface(
            "wlan0", connected=connected, enabled=True, ssid=ssid,
            ready=connected if ready is None else ready,
        )
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("interfaces", "visible", "expected"),
    [
        # The interface comes up on the camera's network, with its address.
        (wifi_state(True, "CAM"), [], ("joined", None)),
        # It never does, while the camera's network is in range: the passphrase.
        (
            wifi_state(False, "CAM"),
            [{"ssid": "CAM"}, {"ssid": "HOME"}],
            ("failed", "wrong_password"),
        ),
        # Still authenticating: the Supervisor already says "connected" and names the
        # profile's SSID, but the link never gets its address. Not joined.
        (wifi_state(True, "CAM", ready=False), [{"ssid": "CAM"}], ("failed", "wrong_password")),
        # It never does, and the network is not there at all.
        (wifi_state(False, None), [{"ssid": "HOME"}], ("failed", "not_in_range")),
        # Up, but on another network, is not joined either.
        (wifi_state(True, "HOME"), [{"ssid": "CAM"}], ("failed", "wrong_password")),
    ],
)
async def test_a_join_is_checked_not_assumed(
    hass: HomeAssistant, interfaces: list, visible: list, expected: tuple
) -> None:
    """The Supervisor takes a profile with a wrong passphrase; only the link shows it."""
    listing = AsyncMock(return_value=interfaces)
    with (
        patch.object(wifi, "async_list_wifi_interfaces", listing),
        patch.object(wifi, "async_scan_access_points", AsyncMock(return_value=visible)),
    ):
        assert await wifi.async_verify_join(hass, PROFILE, wait=0.05, poll=0.01) == expected
    assert listing.await_args.kwargs == {"reload": True}  # fresh state, not the cached one


async def test_activating_then_failing_is_not_joined(hass: HomeAssistant) -> None:
    """Activating (connected, no address yet), then the handshake fails and it drops."""
    states = iter([wifi_state(True, "CAM", ready=False), wifi_state(False, "CAM")])
    last = wifi_state(False, "CAM")
    listing = AsyncMock(side_effect=lambda *_a, **_kw: next(states, last))
    with (
        patch.object(wifi, "async_list_wifi_interfaces", listing),
        patch.object(wifi, "async_scan_access_points", AsyncMock(return_value=[{"ssid": "CAM"}])),
    ):
        assert await wifi.async_verify_join(hass, PROFILE, wait=0.05, poll=0.01) == (
            "failed",
            "wrong_password",
        )


async def test_the_interface_state_carries_readiness(
    hass: HomeAssistant, hassio: MagicMock
) -> None:
    hassio.network.info.return_value.interfaces[1].ipv4 = SimpleNamespace(ready=True)
    found = {i.name: i.ready for i in await wifi.async_list_wifi_interfaces(hass)}
    assert found == {"wlan0": True, "wlan1": False}  # no ipv4 block reads as not ready


async def test_a_join_check_without_a_scan_still_answers(hass: HomeAssistant) -> None:
    with (
        patch.object(
            wifi, "async_list_wifi_interfaces", AsyncMock(side_effect=WifiUnavailable("x"))
        ),
        patch.object(wifi, "async_scan_access_points", AsyncMock(side_effect=WifiUnavailable("x"))),
    ):
        assert await wifi.async_verify_join(hass, PROFILE, wait=0.02, poll=0.01) == (
            "failed",
            "not_connected",
        )


async def test_reload_reads_the_host_network_again(hass: HomeAssistant, hassio: MagicMock) -> None:
    hassio.network.reload = AsyncMock(side_effect=RuntimeError("busy"))
    assert [i.name for i in await wifi.async_list_wifi_interfaces(hass, reload=True)] == [
        "wlan0",
        "wlan1",
    ]
    hassio.network.reload.assert_awaited_once()  # and a failed reload still reads the state


async def test_the_supervisors_activation_failure_is_a_failed_link(
    hass: HomeAssistant, hassio: MagicMock
) -> None:
    """The Supervisor waits for the link and says when it fails: not a refused profile."""
    hassio.network._client.post.side_effect = RuntimeError(
        "Activating connection failed, check connection settings."
    )
    with pytest.raises(wifi.WifiLinkFailed):
        await wifi.async_apply_profile(hass, PROFILE)
    hassio.network._client.post.side_effect = RuntimeError("extra keys not allowed")
    with pytest.raises(WifiUnavailable) as err:
        await wifi.async_apply_profile(hass, PROFILE)
    assert not isinstance(err.value, wifi.WifiLinkFailed)


async def test_a_link_networkmanager_gave_up_on_is_reported_early(hass: HomeAssistant) -> None:
    """Not connected and not activating any more: no need to wait out the whole timeout."""
    import time

    listing = AsyncMock(return_value=wifi_state(False, "CAM"))
    with (
        patch.object(wifi, "async_list_wifi_interfaces", listing),
        patch.object(wifi, "async_scan_access_points", AsyncMock(return_value=[{"ssid": "CAM"}])),
    ):
        started = time.monotonic()
        result = await wifi.async_verify_join(hass, PROFILE, wait=30, poll=0.01, gave_up_after=0.05)
    assert result == ("failed", "wrong_password") and time.monotonic() - started < 5
