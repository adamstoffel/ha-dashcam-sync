"""Fix flows for repair issues: run the fix, or ignore the issue."""

from __future__ import annotations

from typing import Any

import probatio as vol  # Home Assistant's validation engine since 2026.10
from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .api import DashcamSyncError
from .const import DOMAIN
from .wifi import WifiUnavailable, async_disconnect


class DashcamSyncFixFlow(RepairsFlow):
    """A menu: run the fix, or ignore the issue. A fix that fails can be retried."""

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def _placeholders(self) -> dict[str, str]:
        """The issue's own placeholders, so the dialog names the camera as its title does."""
        issue = ir.async_get(self.hass).async_get_issue(DOMAIN, self.issue_id)
        values = dict((issue.translation_placeholders if issue else None) or {})
        if "camera" not in values:  # the issue is gone: look the name up afresh
            camera = self._data.get("camera")
            entry = self.hass.config_entries.async_get_entry(self._data.get("entry_id") or "")
            runtime = getattr(entry, "runtime_data", None)
            values["camera"] = (
                runtime.coordinator.camera_name(camera)
                if camera and runtime is not None
                else camera or "Dashcam Sync"
            )
        return values

    async def async_step_init(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        return self.async_show_menu(
            step_id="init",
            menu_options=["confirm", "ignore"],
            description_placeholders=self._placeholders(),
        )

    async def async_step_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Run the fix: chosen from the menu, or submitted again after it failed."""
        error = await self._async_fix()
        if error is None:
            return self.async_create_entry(data={})
        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({}),
            errors={"base": error},
            description_placeholders=self._placeholders(),
        )

    async def async_step_ignore(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Hide the issue. It stays hidden while the app reports it; a new occurrence shows."""
        if ir.async_get(self.hass).async_get_issue(DOMAIN, self.issue_id) is None:
            return self.async_abort(reason="issue_cleared")  # it cleared while this was open
        ir.async_ignore_issue(self.hass, DOMAIN, self.issue_id, True)
        return self.async_abort(reason="issue_ignored")

    async def _async_fix(self) -> str | None:
        entry = self.hass.config_entries.async_get_entry(self._data["entry_id"])
        if entry is None or not hasattr(entry, "runtime_data"):
            return "app_unavailable"
        api = entry.runtime_data.api
        key, camera = self._data["key"], self._data.get("camera")
        try:
            if key == "camera_playback_mode" and camera:
                await api.async_restore(camera)
            elif key == "subnet_overlap" and camera:
                report = await api.async_overlap(camera)
                if report.get("blocked"):
                    return "still_blocked"
            elif key == "default_route_changed" and camera:
                wifi = await api.async_wifi(camera)
                await async_disconnect(self.hass, str(wifi["interface"]))
            elif key == "storage_low":
                await api.async_purge()
            else:
                return "not_fixable"
        except WifiUnavailable:
            return "wifi_unavailable"
        except DashcamSyncError:
            return "app_unavailable"
        await entry.runtime_data.coordinator.async_request_refresh()
        return None


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, str | int | float | None] | None
) -> RepairsFlow:
    """Create the fix flow for an issue the integration raised."""
    assert data is not None and DOMAIN
    return DashcamSyncFixFlow(dict(data))
