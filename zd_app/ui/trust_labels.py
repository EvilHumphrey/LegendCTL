"""Shared user-facing trust labels for connection state and onboard config status."""

from __future__ import annotations

from datetime import datetime

from zd_app.i18n import t


def local_time(raw: str | None) -> str | None:
    """A saved ISO time as this PC's clock shows it, or as it is if it can't be read."""

    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw).astimezone().strftime("%Y-%m-%d %H:%M")
    except (ValueError, TypeError, OSError, OverflowError):
        return raw


def active_config_label(state) -> str:
    if state.summary_sources.get("active_profile") == "unknown":
        return "Not verified"
    return f"Config {state.active_onboard_profile}"


def refreshed_this_connection(device_service, field_name: str) -> bool:
    """Return current-connection freshness, with a safe legacy-test fallback."""

    if getattr(device_service.state, "connection_state", "") != "connected":
        return False
    checker = getattr(device_service, "summary_field_refreshed_this_connection", None)
    if callable(checker):
        refreshed = checker(field_name)
        if isinstance(refreshed, bool):
            return refreshed
    # Older lightweight UI fakes have no freshness seam. Their connected-state
    # values represented the former "current" test fixture, so preserve that
    # behavior only for those fakes; the real DeviceService always supplies the
    # explicit boolean above.
    return True


def marked_if_last_read(device_service, field_name: str, value: str) -> str:
    """``value``, saying so if it's from before the controller was last connected."""

    sources = getattr(device_service.state, "summary_sources", {}) or {}
    if sources.get(field_name, "unknown") == "unknown" or refreshed_this_connection(
        device_service, field_name
    ):
        return value
    return t("device.value.last_read", value=value)

