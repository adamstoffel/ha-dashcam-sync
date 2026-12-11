"""Mirror the app's issues (and the integration's own) as repair issues."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .const import (
    DOMAIN,
    ISSUE_ANNOUNCED_ADAPTER,
    ISSUE_API_MISMATCH,
    ISSUE_APP_UNREACHABLE,
    ISSUE_RELEASE_MISMATCH,
)
from .coordinator import DashcamSyncConfigEntry

ERRORS = {
    "subnet_overlap",
    "default_route_changed",
    "camera_playback_mode",
    "no_wifi_adapter",
}
FIXABLE = {"camera_playback_mode", "subnet_overlap", "default_route_changed", "storage_low"}
OWN = {ISSUE_API_MISMATCH, ISSUE_ANNOUNCED_ADAPTER, ISSUE_APP_UNREACHABLE, ISSUE_RELEASE_MISMATCH}


def _placeholders(issue: dict[str, Any], camera_name: str) -> dict[str, str]:
    values: dict[str, str] = {"camera": camera_name}
    for key, value in (issue.get("placeholders") or {}).items():
        if isinstance(value, list):
            values[key] = ", ".join(str(v) for v in value)
        else:
            values[key] = str(value)
    return values


def issue_id(entry_id: str, key: str, camera: str | None = None, *, own: bool = False) -> str:
    """The repair's id. It starts with the entry's id, so whose it is survives a restart.

    Home Assistant restores saved repairs without their data, so the id is the only place
    an owner can be kept; with two apps set up, each entry touches only its own repairs.
    """
    return f"{entry_id}_{key}" if own else f"{entry_id}_{key}_{camera or 'hub'}"


def _owned(iid: str, entry_id: str) -> bool:
    return iid.startswith(f"{entry_id}_")


@callback
def async_clear_entry_issues(hass: HomeAssistant, entry_id: str) -> None:
    """Delete one entry's repairs, and no other entry's."""
    for domain, iid in list(ir.async_get(hass).issues):
        if domain == DOMAIN and _owned(iid, entry_id):
            ir.async_delete_issue(hass, DOMAIN, iid)


@callback
def async_clear_when_disabled(hass: HomeAssistant, entry: DashcamSyncConfigEntry) -> None:
    """Clear the repairs once the entry is disabled, loaded or not.

    Disabling an entry that is not loaded (a reload that failed, say) skips its unload, so
    unload cannot be relied on. The listener stays on the entry; it is added once.
    """
    added: set[str] = hass.data.setdefault(f"{DOMAIN}_disable_listeners", set())
    if entry.entry_id in added:
        return
    added.add(entry.entry_id)

    @callback
    def _changed() -> None:
        if entry.disabled_by is not None and entry.state is ConfigEntryState.NOT_LOADED:
            async_clear_entry_issues(hass, entry.entry_id)

    entry.async_on_state_change(_changed)


class IssueSync:
    """Creates and deletes repair issues so they track the app's current state."""

    def __init__(self, hass: HomeAssistant, entry: DashcamSyncConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        # A reload keeps the repairs, and with them what was ignored (see async_unload).
        # Adopt this entry's, active or restored inactive after a restart (still ignored),
        # so the first update deletes those the app no longer reports: an Ignore for a
        # problem that cleared meanwhile must not hide its next occurrence.
        self._active: set[str] = set()
        self._own: set[str] = set()
        own_ids = {issue_id(entry.entry_id, key, own=True) for key in OWN}
        entries = {e.entry_id for e in hass.config_entries.async_entries(DOMAIN)}
        for domain, iid in list(ir.async_get(hass).issues):
            if domain != DOMAIN:
                continue
            if iid in own_ids:
                self._own.add(iid)
            elif _owned(iid, entry.entry_id):
                self._active.add(iid)
            elif not any(_owned(iid, other) for other in entries):
                # An id from before repairs carried their entry: nothing can own it now.
                # If the problem lasts, it is raised again under its new id at once.
                ir.async_delete_issue(hass, DOMAIN, iid)

    @callback
    def async_update(self) -> None:
        coordinator = self.entry.runtime_data.coordinator
        wanted: dict[str, dict[str, Any]] = {}
        for issue in coordinator.hub.get("issues", []):
            wanted[issue_id(self.entry.entry_id, issue["key"], issue.get("camera"))] = issue
        for stale in self._active - set(wanted):
            ir.async_delete_issue(self.hass, DOMAIN, stale)
        for iid, issue in wanted.items():
            key = issue["key"]
            camera = issue.get("camera")
            # The issue keeps the id (the fix acts on it); people read the camera's name.
            name = coordinator.camera_name(camera) if camera else "Dashcam Sync"
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                iid,
                is_fixable=key in FIXABLE,
                is_persistent=False,
                severity=ir.IssueSeverity.ERROR if key in ERRORS else ir.IssueSeverity.WARNING,
                translation_key=key,
                translation_placeholders=_placeholders(issue, name),
                data={"entry_id": self.entry.entry_id, "key": key, "camera": camera},
            )
        self._active = set(wanted)

    @callback
    def async_set_own(self, key: str, active: bool, **placeholders: str) -> None:
        """Integration-side issues: API mismatch, announced adapter, app unreachable."""
        iid = issue_id(self.entry.entry_id, key, own=True)
        if active:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                iid,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=key,
                translation_placeholders=placeholders or None,
            )
            self._own.add(iid)
        elif iid in self._own:
            ir.async_delete_issue(self.hass, DOMAIN, iid)
            self._own.discard(iid)

    @callback
    def async_unload(self) -> None:
        """Keep the issues over a reload: deleting one would forget that it was ignored.

        Disabling clears them (async_clear_when_disabled), as does removing the entry.
        """

    @callback
    def async_clear(self) -> None:
        for iid in self._active | self._own:
            ir.async_delete_issue(self.hass, DOMAIN, iid)
        self._active.clear()
        self._own.clear()


__all__ = [
    "ISSUE_ANNOUNCED_ADAPTER",
    "ISSUE_API_MISMATCH",
    "ISSUE_APP_UNREACHABLE",
    "IssueSync",
    "async_clear_entry_issues",
    "async_clear_when_disabled",
    "issue_id",
]
