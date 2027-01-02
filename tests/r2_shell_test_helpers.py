from __future__ import annotations

from dataclasses import fields
from types import SimpleNamespace
from unittest.mock import MagicMock

from zd_app.models import AppSettings, DeviceState
from zd_app.services.settings_service import (
    SENSITIVITY_STICK_LEFT,
    ButtonSlot,
    ControllerSnapshot,
    LightingZone,
    MacroSlot,
)
from zd_app.ui.app_shell import AppShell


def assert_refused(test, shell, message) -> None:
    """It was refused before anything was sent, so the last write's result stays."""

    shell.device_service.record_apply_result.assert_not_called()
    said, worked, _when = shell._last_result_about
    test.assertEqual(said, message)
    test.assertIs(worked, False)
    test.assertEqual(shell._last_result_text(), message)


def make_shell(
    *,
    settings_service=None,
    settings: AppSettings | None = None,
    profiles: list | None = None,
    restore_point_service=None,
) -> AppShell:
    settings_store = MagicMock()
    settings_store.load.return_value = settings or AppSettings()
    device_service = MagicMock()
    device_service.state = DeviceState()
    device_service.recent_events.return_value = []
    device_service.summary_source_summary.return_value = "Not verified"
    device_service.summary_source_label_for.return_value = "Not verified"
    device_service.last_apply_result = None
    diagnostics_service = MagicMock()
    diagnostics_service.logging_state = "Idle"
    wrapper_store = MagicMock()
    wrapper_store.list_profiles.return_value = profiles or []
    # Default restore_point_service to a MagicMock unless the caller
    # injects a real one. Otherwise the shell's __init__ would build a
    # real RestorePointService against the user's actual user_data_dir
    # and try to JSON-serialize MagicMock-typed snapshot values. The mock
    # makes capture()/list_with_skipped()/restore() return MagicMock so
    # the hooks fire (recorded for assertion) without touching disk.
    if restore_point_service is None:
        restore_point_service = MagicMock()
        # capture() returns a fake RP-like with a string ``title`` attribute
        # so the Safe Import path's audit.restore_point_name assertion still
        # gets a non-None value out of the box.
        restore_point_service.capture.return_value = SimpleNamespace(
            id="rp_test_000000",
            title="Test restore point",
            snapshot=covering_snapshot(),
        )
        restore_point_service.list_with_skipped.return_value = ([], [])
    shell = AppShell(
        device_service=device_service,
        diagnostics_service=diagnostics_service,
        settings_store=settings_store,
        settings_service=settings_service,
        wrapper_profile_store=wrapper_store,
        restore_point_service=restore_point_service,
    )
    return shell


def covering_snapshot() -> SimpleNamespace:
    """Stand-in for a restore point's snapshot that holds every setting."""

    values = {item.name: object() for item in fields(ControllerSnapshot)}
    values["lighting_zones"] = {zone: object() for zone in LightingZone}
    values["button_bindings"] = {slot: object() for slot in ButtonSlot}
    values["back_paddle_bindings"] = {slot: object() for slot in MacroSlot}
    return SimpleNamespace(**values)


def answer_from_cache(shell, service) -> None:
    """Make a mock service read back what it was last sent, or what the shell last read.

    That is a controller nothing else has changed and that keeps every write.
    Tests about other cases set their own answers.
    """

    def sent(setter, slot=None):
        """The values given to one setter, newest last; only for ``slot`` if it has slots."""

        calls = getattr(getattr(service, setter), "call_args_list", [])
        if slot is None:
            return [call.args[-1] for call in calls]
        return [call.args[-1] for call in calls if call.args[0] == slot]

    def held(field, setter):
        values = sent(setter)
        return values[-1] if values else getattr(shell.last_controller_snapshot, field, None)

    def entry(field, setter, slot):
        values = sent(setter, slot)
        known = getattr(shell.last_controller_snapshot, field, None) or {}
        return values[-1] if values else known.get(slot)

    def both(field, setter):
        return tuple(held(f"{field}_{side}", setter.format(side)) for side in ("left", "right"))

    service.get_vibration = lambda: held("vibration", "set_vibration")
    service.get_deadzones = lambda: held("deadzones", "set_all_deadzones")
    service.get_polling_rate = lambda: held("polling_rate", "set_polling_rate")
    service.get_step_size = lambda: held("step_size", "set_step_size")
    service.get_trigger_settings = lambda: both("trigger", "set_{}_trigger_settings")
    service.get_axis_inversion = lambda: both("axis_inversion", "set_{}_stick_inversion")
    service.get_sensitivity_curves = lambda: both(
        "sensitivity", "set_{}_stick_sensitivity_curve"
    )

    def curve_8point(stick):
        side = "left" if stick == SENSITIVITY_STICK_LEFT else "right"
        return held(
            f"sensitivity_{side}_8point", f"set_{side}_stick_sensitivity_curve_8point"
        )

    service.get_sensitivity_curve_8point = curve_8point
    service.get_button_binding = lambda slot: entry("button_bindings", "set_button_binding", slot)
    service.get_zone_lighting = lambda zone: entry("lighting_zones", "set_zone_lighting", zone)
    service.get_back_paddle_binding = lambda slot: entry(
        "back_paddle_bindings", "set_back_paddle_binding", slot
    )


def alias_of(item):
    """Resolve a DPG item handle (or pre-resolved alias string) to its alias.

    Tests often build widgets with `tag="foo"` and later collect them via
    helpers that may return either the alias string or the runtime item id.
    """
    if isinstance(item, str):
        return item
    import dearpygui.dearpygui as dpg
    return dpg.get_item_alias(item)


def empty_snapshot(**overrides) -> ControllerSnapshot:
    payload = {
        "polling_rate": None,
        "vibration": None,
        "deadzones": None,
        "axis_inversion_left": None,
        "axis_inversion_right": None,
        "sensitivity_left": None,
        "sensitivity_right": None,
        "trigger_left": None,
        "trigger_right": None,
        "button_bindings": {},
        "lighting_zones": {},
        "motion_settings": None,
        "back_paddle_bindings": {},
    }
    payload.update(overrides)
    return ControllerSnapshot(**payload)
