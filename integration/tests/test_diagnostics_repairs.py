from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.repairs.websocket_api import RepairsFlowIndexView  # noqa: F401
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.dashcam_sync.api import DashcamSyncConnectionError
from custom_components.dashcam_sync.const import DOMAIN
from custom_components.dashcam_sync.issues import issue_id
from custom_components.dashcam_sync.repairs import DashcamSyncFixFlow, async_create_fix_flow
from custom_components.dashcam_sync.wifi import WifiUnavailable

from .conftest import RELEASE, FakeApi, setup_entry

ISSUES = [
    {"key": "camera_playback_mode", "camera": "family_car", "placeholders": {}},
    {"key": "subnet_overlap", "camera": "family_car",
     "placeholders": {"subnet": "192.168.0.0/24", "conflicts": ["192.168.0.0/24 (home network)"]}},
    {"key": "default_route_changed", "camera": "family_car", "placeholders": {"reason": "default_route_moved"}},
    {"key": "storage_low", "camera": None, "placeholders": {"target": "local", "free_percent": 4.5}},
    {"key": "unsupported_camera", "camera": "family_car", "placeholders": {}},
    {"key": "no_wifi_adapter", "camera": None, "placeholders": {}},
]  # fmt: skip


async def test_diagnostics_are_redacted(
    hass: HomeAssistant,
    loaded: MockConfigEntry,
    fake_api: FakeApi,
    hass_client: ClientSessionGenerator,
) -> None:
    fake_api.options["cameras"][0].update(
        {"ssid": "CAMWIFI", "wifi_password": "secretpw", "host": "192.168.1.254"}
    )
    diag = await get_diagnostics_for_config_entry(hass, hass_client, loaded)
    text = json.dumps(diag)
    for secret in (
        '"tok"',
        "CAMWIFI",
        "secretpw",
        "192.168.1.254",
        "local-dashcam-sync",
        "wlan0",
        "/media/dashcam_sync",
    ):
        assert secret not in text, secret
    assert diag["app_version"] == "2026.11.0" and diag["websocket_connected"] in (True, False)
    cam = diag["cameras"]["family_car"]
    assert cam["driver"] == "novatek" and cam["capabilities"]["delete"] is True
    assert diag["sessions"][0]["clips"] == 2 and "x.x.x.x" not in diag["sessions"][0].get(
        "error", ""
    )
    assert diag["storage"]["targets"]["local"]["online"] is True


async def test_diagnostics_when_the_app_is_down(
    hass: HomeAssistant,
    loaded: MockConfigEntry,
    fake_api: FakeApi,
    hass_client: ClientSessionGenerator,
) -> None:
    fake_api.error = DashcamSyncConnectionError("down")
    diag = await get_diagnostics_for_config_entry(hass, hass_client, loaded)
    assert diag["sessions"] == [] and "options" in diag


async def test_app_issues_become_repair_issues_and_clear(
    hass: HomeAssistant, loaded: MockConfigEntry, fake_api: FakeApi
) -> None:
    registry = ir.async_get(hass)
    fake_api.push({"type": "snapshot", **{**fake_api.status, "issues": ISSUES}})
    await hass.async_block_till_done()
    expected = {issue_id(loaded.entry_id, i["key"], i["camera"]) for i in ISSUES}
    assert expected <= {i.issue_id for i in registry.issues.values() if i.domain == DOMAIN}
    overlap = registry.async_get_issue(DOMAIN, f"{loaded.entry_id}_subnet_overlap_family_car")
    assert overlap.is_fixable and overlap.severity == ir.IssueSeverity.ERROR
    assert overlap.translation_placeholders["conflicts"] == "192.168.0.0/24 (home network)"
    assert overlap.translation_placeholders["subnet"] == "192.168.0.0/24"
    assert (
        registry.async_get_issue(
            DOMAIN, f"{loaded.entry_id}_unsupported_camera_family_car"
        ).is_fixable
        is False
    )
    assert (
        registry.async_get_issue(
            DOMAIN, f"{loaded.entry_id}_storage_low_hub"
        ).translation_placeholders["free_percent"]
        == "4.5"
    )

    fake_api.push({"type": "snapshot", **{**fake_api.status, "issues": ISSUES[:1]}})
    await hass.async_block_till_done()
    remaining = {i.issue_id for i in registry.issues.values() if i.domain == DOMAIN}
    assert (
        f"{loaded.entry_id}_camera_playback_mode_family_car" in remaining
        and f"{loaded.entry_id}_subnet_overlap_family_car" not in remaining
    )

    fake_api.push({"type": "snapshot", **{**fake_api.status, "issues": []}})
    await hass.async_block_till_done()
    assert not [i for i in registry.issues.values() if i.domain == DOMAIN]


async def test_api_version_mismatch_and_announced_adapter_issues(
    hass: HomeAssistant, fake_api: FakeApi, entry: MockConfigEntry
) -> None:
    fake_api.info["api_version"] = 7
    with patch(
        "custom_components.dashcam_sync.async_announced_wifi_adapters", return_value=["wlan0"]
    ):
        await setup_entry(hass, entry)
    registry = ir.async_get(hass)
    mismatch = registry.async_get_issue(DOMAIN, f"{entry.entry_id}_api_mismatch")
    assert mismatch is not None and mismatch.translation_placeholders == {
        "app_api": "7",
        "integration_api": "1",
    }
    adapter = registry.async_get_issue(DOMAIN, f"{entry.entry_id}_announced_wifi_adapter")
    assert adapter is not None and adapter.translation_placeholders == {"adapters": "wlan0"}
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    # An unload (as in a reload) keeps it, so an Ignore on it is not forgotten...
    assert registry.async_get_issue(DOMAIN, f"{entry.entry_id}_api_mismatch") is not None
    from homeassistant.config_entries import ConfigEntryDisabler

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await hass.config_entries.async_set_disabled_by(entry.entry_id, ConfigEntryDisabler.USER)
    await hass.async_block_till_done()
    assert (
        registry.async_get_issue(DOMAIN, f"{entry.entry_id}_api_mismatch") is None
    )  # ...disabling clears it


@pytest.mark.parametrize(
    ("app_release", "shown"),
    [("2026.11.0b1", "2026.11.0b1"), (None, "older than 2026.11.0b2")],
)
async def test_a_different_app_release_is_a_repair_issue(
    hass: HomeAssistant,
    fake_api: FakeApi,
    entry: MockConfigEntry,
    app_release: str | None,
    shown: str,
) -> None:
    """An app from another release (or one too old to say) is the usual cause of a join
    request nobody answers: say so where Home Assistant shows problems."""
    if app_release is None:  # an app too old to say
        del fake_api.status["integration"]
    else:
        fake_api.status["integration"]["app_release"] = app_release
    await setup_entry(hass, entry)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"{entry.entry_id}_release_mismatch")
    assert issue is not None and issue.translation_placeholders == {
        "app_release": shown,
        "integration_release": RELEASE,
    }


async def test_own_issues_are_cleared_when_fixed(
    hass: HomeAssistant, loaded: MockConfigEntry
) -> None:
    from custom_components.dashcam_sync.issues import IssueSync

    sync = IssueSync(hass, loaded)
    sync.async_set_own("api_mismatch", True, app_api="2", integration_api="1")
    registry = ir.async_get(hass)
    assert registry.async_get_issue(DOMAIN, f"{loaded.entry_id}_api_mismatch") is not None
    sync.async_set_own("api_mismatch", False)
    assert registry.async_get_issue(DOMAIN, f"{loaded.entry_id}_api_mismatch") is None
    sync.async_set_own("api_mismatch", False)  # idempotent


# ------------------------------------------------------------------- fix flows


async def run_flow(
    hass: HomeAssistant, loaded: MockConfigEntry, key: str, camera: str | None
) -> dict:
    """Open the fix flow and pick the fix from its menu (the other choice is Ignore)."""
    flow = await async_create_fix_flow(
        hass,
        issue_id(loaded.entry_id, key, camera),
        {"entry_id": loaded.entry_id, "key": key, "camera": camera},
    )
    flow.hass = hass
    flow.handler = DOMAIN
    flow.issue_id = issue_id(loaded.entry_id, key, camera)
    result = await flow.async_step_init()
    assert result["type"] is FlowResultType.MENU and result["menu_options"] == ["confirm", "ignore"]
    result = await flow.async_step_confirm()
    if result["type"] is FlowResultType.FORM:  # the fix failed: retrying is a submit away
        assert result["step_id"] == "confirm" and result["errors"]
    return result


async def test_fix_restore(hass: HomeAssistant, loaded: MockConfigEntry, fake_api: FakeApi) -> None:
    result = await run_flow(hass, loaded, "camera_playback_mode", "family_car")
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert fake_api.calls_named("restore") == [("family_car",)]


async def test_fix_overlap_recheck(
    hass: HomeAssistant, loaded: MockConfigEntry, fake_api: FakeApi
) -> None:
    fake_api.overlap = {"result": "subnet_overlap", "blocked": True, "conflicts": []}
    result = await run_flow(hass, loaded, "subnet_overlap", "family_car")
    assert result["type"] is FlowResultType.FORM and result["errors"] == {"base": "still_blocked"}
    fake_api.overlap = {"result": "no_overlap", "blocked": False, "conflicts": []}
    result = await run_flow(hass, loaded, "subnet_overlap", "family_car")
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_fix_default_route_disconnects_the_wifi(
    hass: HomeAssistant, loaded: MockConfigEntry
) -> None:
    with patch(
        "custom_components.dashcam_sync.repairs.async_disconnect", new=AsyncMock()
    ) as disconnect:
        result = await run_flow(hass, loaded, "default_route_changed", "family_car")
    assert result["type"] is FlowResultType.CREATE_ENTRY
    disconnect.assert_awaited_once_with(hass, "wlan0")
    with patch(
        "custom_components.dashcam_sync.repairs.async_disconnect", side_effect=WifiUnavailable("x")
    ):
        result = await run_flow(hass, loaded, "default_route_changed", "family_car")
    assert result["errors"] == {"base": "wifi_unavailable"}


async def test_fix_storage_low_runs_purge(
    hass: HomeAssistant, loaded: MockConfigEntry, fake_api: FakeApi
) -> None:
    result = await run_flow(hass, loaded, "storage_low", None)
    assert result["type"] is FlowResultType.CREATE_ENTRY and fake_api.calls_named("purge") == [
        (False,)
    ]


async def test_fix_failures(
    hass: HomeAssistant, loaded: MockConfigEntry, fake_api: FakeApi
) -> None:
    fake_api.error = DashcamSyncConnectionError("down")
    result = await run_flow(hass, loaded, "camera_playback_mode", "family_car")
    assert result["errors"] == {"base": "app_unavailable"}
    fake_api.error = None
    result = await run_flow(hass, loaded, "unsupported_camera", "family_car")
    assert result["errors"] == {"base": "not_fixable"}
    flow = DashcamSyncFixFlow({"entry_id": "missing", "key": "storage_low"})
    flow.hass = hass
    flow.handler = DOMAIN
    flow.issue_id = f"{loaded.entry_id}_storage_low_hub"
    result = await flow.async_step_confirm({})
    assert result["errors"] == {"base": "app_unavailable"}


async def test_fix_flow_through_the_repairs_api(
    hass: HomeAssistant,
    loaded: MockConfigEntry,
    fake_api: FakeApi,
    hass_client: ClientSessionGenerator,
) -> None:
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, "repairs", {})
    fake_api.push({"type": "snapshot", **{**fake_api.status, "issues": ISSUES[:1]}})
    await hass.async_block_till_done()
    client = await hass_client()
    resp = await client.post(
        "/api/repairs/issues/fix",
        json={"handler": DOMAIN, "issue_id": f"{loaded.entry_id}_camera_playback_mode_family_car"},
    )
    assert resp.status == 200
    flow = await resp.json()
    assert flow["type"] == "menu" and flow["menu_options"] == ["confirm", "ignore"]
    resp = await client.post(
        f"/api/repairs/issues/fix/{flow['flow_id']}", json={"next_step_id": "confirm"}
    )
    assert (await resp.json())["type"] == "create_entry"
    assert fake_api.calls_named("restore")
    _ = pytest


async def test_the_release_check_follows_an_app_restart(
    hass: HomeAssistant, fake_api: FakeApi, entry: MockConfigEntry
) -> None:
    """An app updated or restarted reconnects the push socket without a new entry setup."""
    await setup_entry(hass, entry)
    registry = ir.async_get(hass)
    assert registry.async_get_issue(DOMAIN, f"{entry.entry_id}_release_mismatch") is None

    def restarted_on(release: str) -> None:
        pairing = {"connected": True, "version": RELEASE, "app_release": release}
        fake_api.push({"type": "snapshot", **{**fake_api.status, "integration": pairing}})

    restarted_on("2026.12.0")
    await hass.async_block_till_done()
    issue = registry.async_get_issue(DOMAIN, f"{entry.entry_id}_release_mismatch")
    assert issue is not None and issue.translation_placeholders["app_release"] == "2026.12.0"

    restarted_on(RELEASE)  # and back on the same release: the repair goes away
    await hass.async_block_till_done()
    assert registry.async_get_issue(DOMAIN, f"{entry.entry_id}_release_mismatch") is None

    # Rolled back to an app too old to report its release: still a different release.
    legacy = {k: v for k, v in fake_api.status.items() if k != "integration"}
    fake_api.push({"type": "snapshot", **legacy})
    await hass.async_block_till_done()
    issue = registry.async_get_issue(DOMAIN, f"{entry.entry_id}_release_mismatch")
    assert issue is not None
    assert issue.translation_placeholders["app_release"] == "older than 2026.11.0b2"


# ------------------------------------------------------------------- names and ignoring


async def test_repairs_name_the_camera_not_its_id(
    hass: HomeAssistant, loaded: MockConfigEntry, fake_api: FakeApi
) -> None:
    """Titles and fix dialogs say "Family car", never the id "family_car"."""
    registry = ir.async_get(hass)
    fake_api.push({"type": "snapshot", **{**fake_api.status, "issues": ISSUES}})
    await hass.async_block_till_done()
    for key in ("camera_playback_mode", "subnet_overlap", "unsupported_camera"):
        issue = registry.async_get_issue(DOMAIN, issue_id(loaded.entry_id, key, "family_car"))
        assert issue.translation_placeholders["camera"] == "Family car", key
        assert issue.data["camera"] == "family_car"  # the fix still acts on the id
    assert (
        registry.async_get_issue(
            DOMAIN, f"{loaded.entry_id}_storage_low_hub"
        ).translation_placeholders["camera"]
        == "Dashcam Sync"
    )

    flow = await async_create_fix_flow(hass, f"{loaded.entry_id}_camera_playback_mode_family_car",
                                       registry.async_get_issue(DOMAIN, f"{loaded.entry_id}_camera_playback_mode_family_car").data)  # fmt: skip
    flow.hass, flow.handler, flow.issue_id = (
        hass,
        DOMAIN,
        f"{loaded.entry_id}_camera_playback_mode_family_car",
    )
    menu = await flow.async_step_init()
    assert menu["description_placeholders"]["camera"] == "Family car"
    fake_api.error = DashcamSyncConnectionError("down")
    retry = await flow.async_step_confirm()
    assert retry["description_placeholders"]["camera"] == "Family car"


async def test_repairs_use_the_name_given_to_the_device(
    hass: HomeAssistant, loaded: MockConfigEntry, fake_api: FakeApi
) -> None:
    from homeassistant.helpers import device_registry as dr

    devices = dr.async_get(hass)
    device = devices.async_get_device_by_identifier((DOMAIN, "family_car"), loaded.entry_id)
    assert device is not None
    devices.async_update_device(device.id, name_by_user="Polestar 2 dashcam")
    fake_api.push({"type": "snapshot", **{**fake_api.status, "issues": ISSUES[:1]}})
    await hass.async_block_till_done()
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"{loaded.entry_id}_camera_playback_mode_family_car"
    )
    assert issue.translation_placeholders["camera"] == "Polestar 2 dashcam"


async def test_an_unknown_camera_falls_back_to_its_id(
    hass: HomeAssistant, loaded: MockConfigEntry, fake_api: FakeApi
) -> None:
    gone = [{"key": "unsupported_camera", "camera": "old_cam", "placeholders": {}}]
    fake_api.push({"type": "snapshot", **{**fake_api.status, "issues": gone}})
    await hass.async_block_till_done()
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"{loaded.entry_id}_unsupported_camera_old_cam"
    )
    assert issue.translation_placeholders["camera"] == "old_cam"


async def test_a_fixable_repair_can_be_ignored(
    hass: HomeAssistant,
    loaded: MockConfigEntry,
    fake_api: FakeApi,
    hass_client: ClientSessionGenerator,
) -> None:
    """Ignore stays ignored while the app keeps reporting the issue, and nothing is sent."""
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, "repairs", {})
    fake_api.push({"type": "snapshot", **{**fake_api.status, "issues": ISSUES[:1]}})
    await hass.async_block_till_done()
    client = await hass_client()
    resp = await client.post(
        "/api/repairs/issues/fix",
        json={"handler": DOMAIN, "issue_id": f"{loaded.entry_id}_camera_playback_mode_family_car"},
    )
    flow = await resp.json()
    resp = await client.post(
        f"/api/repairs/issues/fix/{flow['flow_id']}", json={"next_step_id": "ignore"}
    )
    result = await resp.json()
    assert result["type"] == "abort" and result["reason"] == "issue_ignored"
    registry = ir.async_get(hass)
    assert registry.async_get_issue(
        DOMAIN, f"{loaded.entry_id}_camera_playback_mode_family_car"
    ).dismissed_version
    assert not fake_api.calls_named("restore")

    fake_api.push({"type": "snapshot", **{**fake_api.status, "issues": ISSUES[:1]}})
    await hass.async_block_till_done()
    assert registry.async_get_issue(
        DOMAIN, f"{loaded.entry_id}_camera_playback_mode_family_car"
    ).dismissed_version


async def _ignore(hass: HomeAssistant, iid: str) -> dict:
    flow = await async_create_fix_flow(
        hass, iid, ir.async_get(hass).async_get_issue(DOMAIN, iid).data
    )
    flow.hass, flow.handler, flow.issue_id = hass, DOMAIN, iid
    return await flow.async_step_ignore()


async def test_an_ignored_repair_stays_ignored_across_a_reload(
    hass: HomeAssistant, loaded: MockConfigEntry, fake_api: FakeApi
) -> None:
    """Saving the integration's options reloads it; that must not undo Ignore."""
    registry = ir.async_get(hass)
    fake_api.status["issues"] = ISSUES[:2]
    fake_api.push({"type": "snapshot", **fake_api.status})
    await hass.async_block_till_done()
    assert (await _ignore(hass, f"{loaded.entry_id}_camera_playback_mode_family_car"))[
        "reason"
    ] == "issue_ignored"

    fake_api.status["issues"] = ISSUES[:1]  # the overlap cleared while unloaded
    assert await hass.config_entries.async_reload(loaded.entry_id)
    await hass.async_block_till_done()
    issue = registry.async_get_issue(DOMAIN, f"{loaded.entry_id}_camera_playback_mode_family_car")
    assert issue is not None and issue.dismissed_version, "still ignored after the reload"
    assert (
        registry.async_get_issue(DOMAIN, f"{loaded.entry_id}_subnet_overlap_family_car") is None
    ), "stale one gone"


async def test_disabling_or_removing_the_integration_clears_its_repairs(
    hass: HomeAssistant, loaded: MockConfigEntry, fake_api: FakeApi
) -> None:
    from homeassistant.config_entries import ConfigEntryDisabler

    registry = ir.async_get(hass)
    fake_api.status["issues"] = ISSUES[:1]
    fake_api.push({"type": "snapshot", **fake_api.status})
    await hass.async_block_till_done()
    assert (
        registry.async_get_issue(DOMAIN, f"{loaded.entry_id}_camera_playback_mode_family_car")
        is not None
    )
    await hass.config_entries.async_set_disabled_by(loaded.entry_id, ConfigEntryDisabler.USER)
    await hass.async_block_till_done()
    assert not [i for i in registry.issues.values() if i.domain == DOMAIN]

    await hass.config_entries.async_set_disabled_by(loaded.entry_id, None)
    await hass.async_block_till_done()
    assert (
        registry.async_get_issue(DOMAIN, f"{loaded.entry_id}_camera_playback_mode_family_car")
        is not None
    )
    await hass.config_entries.async_remove(loaded.entry_id)
    await hass.async_block_till_done()
    assert not [i for i in registry.issues.values() if i.domain == DOMAIN]


async def test_ignoring_a_repair_that_already_cleared_ends_quietly(
    hass: HomeAssistant, loaded: MockConfigEntry, fake_api: FakeApi
) -> None:
    """The app can clear the issue while its menu is open; Ignore must not raise."""
    fake_api.push({"type": "snapshot", **{**fake_api.status, "issues": ISSUES[:1]}})
    await hass.async_block_till_done()
    iid = f"{loaded.entry_id}_camera_playback_mode_family_car"
    flow = await async_create_fix_flow(
        hass, iid, ir.async_get(hass).async_get_issue(DOMAIN, iid).data
    )
    flow.hass, flow.handler, flow.issue_id = hass, DOMAIN, iid
    await flow.async_step_init()
    fake_api.push({"type": "snapshot", **{**fake_api.status, "issues": []}})
    await hass.async_block_till_done()
    result = await flow.async_step_ignore()
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "issue_cleared"


async def test_a_restart_forgets_ignore_for_a_problem_that_cleared(
    hass: HomeAssistant, loaded: MockConfigEntry, fake_api: FakeApi
) -> None:
    """Home Assistant restores saved issues inactive, without data but still ignored.

    If the problem cleared meanwhile, that old Ignore must not hide its next occurrence.
    """
    import dataclasses

    registry = ir.async_get(hass)
    iid = f"{loaded.entry_id}_camera_playback_mode_family_car"
    fake_api.status["issues"] = ISSUES[:1]
    fake_api.push({"type": "snapshot", **fake_api.status})
    await hass.async_block_till_done()
    await _ignore(hass, iid)
    await hass.config_entries.async_unload(loaded.entry_id)
    await hass.async_block_till_done()
    # What a restart leaves: the issue inactive, its data gone, its dismissal kept.
    registry.issues[(DOMAIN, iid)] = dataclasses.replace(
        registry.issues[(DOMAIN, iid)], active=False, data=None
    )
    fake_api.status["issues"] = []  # the camera was restored while Home Assistant was down
    assert await hass.config_entries.async_setup(loaded.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get_issue(DOMAIN, iid) is None

    fake_api.push({"type": "snapshot", **{**fake_api.status, "issues": ISSUES[:1]}})
    await hass.async_block_till_done()
    issue = registry.async_get_issue(DOMAIN, iid)
    assert issue is not None and issue.dismissed_version is None, "the new occurrence shows"


async def test_disabling_after_a_failed_reload_clears_the_repairs(
    hass: HomeAssistant, loaded: MockConfigEntry, fake_api: FakeApi
) -> None:
    """A reload that fails leaves the entry not loaded; disabling it then skips unload."""
    from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState

    registry = ir.async_get(hass)
    fake_api.status["issues"] = ISSUES[:1]
    fake_api.push({"type": "snapshot", **fake_api.status})
    await hass.async_block_till_done()
    fake_api.status_error = DashcamSyncConnectionError("app offline")
    fake_api.error = DashcamSyncConnectionError("app offline")
    await hass.config_entries.async_reload(loaded.entry_id)
    await hass.async_block_till_done()
    assert loaded.state is not ConfigEntryState.LOADED
    assert (
        registry.async_get_issue(DOMAIN, f"{loaded.entry_id}_camera_playback_mode_family_car")
        is not None
    )

    await hass.config_entries.async_set_disabled_by(loaded.entry_id, ConfigEntryDisabler.USER)
    await hass.async_block_till_done()
    assert not [
        i
        for i in registry.issues.values()
        if i.domain == DOMAIN and i.issue_id != f"{loaded.entry_id}_app_unreachable"
    ]


# ------------------------------------------------------------------- two apps


async def test_one_entry_never_touches_another_entrys_repairs(
    hass: HomeAssistant, loaded: MockConfigEntry, fake_api: FakeApi
) -> None:
    """Two apps set up: starting, disabling or removing one leaves the other's repairs alone.

    Its own repairs too (a release mismatch), and its restored, ignored ones after a restart.
    """
    import dataclasses

    from custom_components.dashcam_sync.issues import IssueSync, async_clear_entry_issues

    registry = ir.async_get(hass)
    fake_api.push({"type": "snapshot", **{**fake_api.status, "issues": ISSUES[:1]}})
    await hass.async_block_till_done()
    mine = issue_id(loaded.entry_id, "camera_playback_mode", "family_car")
    await _ignore(hass, mine)
    registry.issues[(DOMAIN, mine)] = dataclasses.replace(  # as restored after a restart
        registry.issues[(DOMAIN, mine)], active=False, data=None
    )
    ir.async_create_issue(hass, DOMAIN, issue_id(loaded.entry_id, "release_mismatch", own=True),
                          is_fixable=False, severity=ir.IssueSeverity.WARNING,
                          translation_key="release_mismatch")  # fmt: skip

    other = MockConfigEntry(domain=DOMAIN, unique_id="second-app", data=loaded.data)
    other.add_to_hass(hass)
    sync = IssueSync(hass, other)  # the second app starting up, with no issues of its own
    sync.async_set_own("release_mismatch", False)
    async_clear_entry_issues(hass, other.entry_id)  # ...and then removed

    kept = registry.async_get_issue(DOMAIN, mine)
    assert kept is not None and kept.dismissed_version, "the first app's ignored repair stays"
    assert registry.async_get_issue(
        DOMAIN, issue_id(loaded.entry_id, "release_mismatch", own=True)
    ), "and its own repair too"


async def test_a_repair_from_before_entry_ids_is_replaced(
    hass: HomeAssistant, fake_api: FakeApi, entry: MockConfigEntry
) -> None:
    """Repairs saved by an older release carry no entry: setup drops them, and a problem
    that lasts is raised again at once under its new id."""
    registry = ir.async_get(hass)
    for old in ("camera_playback_mode_family_car", "release_mismatch"):
        ir.async_create_issue(hass, DOMAIN, old, is_fixable=False,
                              severity=ir.IssueSeverity.WARNING, translation_key="release_mismatch")  # fmt: skip
    fake_api.status["issues"] = ISSUES[:1]
    await setup_entry(hass, entry)
    assert registry.async_get_issue(DOMAIN, "camera_playback_mode_family_car") is None
    assert registry.async_get_issue(DOMAIN, "release_mismatch") is None
    assert registry.async_get_issue(
        DOMAIN, issue_id(entry.entry_id, "camera_playback_mode", "family_car")
    )
