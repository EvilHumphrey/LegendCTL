"""AppShell with the controller's settings: reading, applying, saving and loading them.

The controller is always a stand-in. What Apply asks first is in ``test_apply_changes``,
and what the pages' controls do in ``test_pages``.
"""

from __future__ import annotations

import subprocess
import sys
import threading
import time
import unittest
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import dearpygui.dearpygui as dpg

from tests.r2_shell_test_helpers import answer_from_cache, covering_snapshot, empty_snapshot
from zd_app import i18n
from zd_app.models import AppSettings, DeviceState, WrapperProfile
from zd_app.services._log_entry import ComposedLogEntry, LogEntry, render_log_message
from zd_app.services.compatibility_report import build_compatibility_report
from zd_app.services.device_service import DeviceService
from zd_app.services.settings_apply_coordinator import ApplyFailure, ApplyResult
from zd_app.services.settings_service import (
    SENSITIVITY_STICK_LEFT,
    AxisInversion,
    BackPaddleBinding,
    ButtonMapping,
    ButtonSlot,
    ControllerButtonTarget,
    ControllerNotAcceptingWritesError,
    ControllerSnapshot,
    LightingMode,
    LightingSettings,
    LightingZone,
    MacroSlot,
    PaddleStep,
    PollingRate,
    RgbColor,
    SensitivityAnchor,
    SettingsServiceError,
    StickDeadzones,
    TriggerMode,
    TriggerSettings as ServiceTriggerSettings,
    TriggerVibrationMode,
    VibrationSettings,
    WriteOutcome,
    empty_controller_snapshot,
)
from zd_app.storage.wrapper_profile_store import WrapperProfileError
from zd_app.ui.app_shell import (
    APPLY_NO_RESTORE_POINT_MODAL,
    POST_APPLY_READ_SETTLE_S,
    READ_TIMEOUT_RETRY_SETTLE_S,
    REPLACE_PROFILE_MODAL,
    AppShell,
    _GEOMETRY_LOG_SETTLE_FRAMES,
    _format_apply_failure_row,
    _last_apply_result_text,
    _windowed_viewport_kwargs,
)
from zd_app.ui.curves import PRESETS_8POINT
from zd_app.ui.pages.profiles import NAME_TAG
from zd_app.ui.screens import diagnostics


def _make_shell(settings_service=None, wrapper_profile_store=None) -> AppShell:
    settings_store = MagicMock()
    settings_store.load.return_value = AppSettings()
    device_service = MagicMock()
    device_service.state = DeviceState()
    device_service.recent_events.return_value = []
    device_service.summary_source_summary.return_value = "Not verified"
    if wrapper_profile_store is None:
        wrapper_profile_store = MagicMock()
        wrapper_profile_store.list_profiles.return_value = []
    restore_point_service = MagicMock()
    shell = AppShell(
        device_service=device_service,
        diagnostics_service=MagicMock(),
        settings_store=settings_store,
        settings_service=settings_service,
        wrapper_profile_store=wrapper_profile_store,
        restore_point_service=restore_point_service,
    )
    # Nothing else changes the controller, so a restore point has what's on the page.
    restore_point_service.capture.side_effect = lambda *_args, **_kwargs: SimpleNamespace(
        id="rp_integration_test",
        title="Integration test restore point",
        snapshot=covering_snapshot() if shell.draft is None else shell.draft.read,
    )
    if isinstance(settings_service, MagicMock):
        answer_from_cache(shell, settings_service)
    shell.refresh_shell = lambda: None
    shell.rebuild_current_screen = lambda: None
    return shell


def _controller_button_mapping(target: ControllerButtonTarget) -> ButtonMapping:
    return ButtonMapping.controller_button(target)


_DEFAULT = object()
_A_MACRO = ButtonMapping(0x03, 0x00, 0x01)  # Something LegendCTL can't put back.


def _full_snapshot_8point() -> ControllerSnapshot:
    curve = PRESETS_8POINT["Linear"]
    return _full_snapshot(sensitivity_left_8point=curve, sensitivity_right_8point=curve)


def _full_snapshot(
    *,
    polling_rate: PollingRate | None = PollingRate.HZ_8000,
    vibration=_DEFAULT,
    deadzones=_DEFAULT,
    axis_inversion_left=_DEFAULT,
    axis_inversion_right=_DEFAULT,
    sensitivity_left=_DEFAULT,
    sensitivity_right=_DEFAULT,
    sensitivity_left_8point=None,
    sensitivity_right_8point=None,
    trigger_left=_DEFAULT,
    trigger_right=_DEFAULT,
    button_bindings: dict[ButtonSlot, ButtonMapping] | None = None,
    lighting_zones: dict[LightingZone, LightingSettings] | None = None,
    back_paddle_bindings: dict[MacroSlot, BackPaddleBinding] | None = None,
    step_size: int | None = 146,
) -> ControllerSnapshot:
    if vibration is _DEFAULT:
        vibration = VibrationSettings(11, 22, 33, 44, TriggerVibrationMode.TRIGGER_VIBRATION)
    if deadzones is _DEFAULT:
        deadzones = StickDeadzones(1, 2, 3, 4)
    if axis_inversion_left is _DEFAULT:
        axis_inversion_left = AxisInversion(True, False)
    if axis_inversion_right is _DEFAULT:
        axis_inversion_right = AxisInversion(False, True)
    if sensitivity_left is _DEFAULT:
        sensitivity_left = (
            SensitivityAnchor(1, 2),
            SensitivityAnchor(3, 4),
            SensitivityAnchor(5, 6),
        )
    if sensitivity_right is _DEFAULT:
        sensitivity_right = (
            SensitivityAnchor(7, 8),
            SensitivityAnchor(9, 10),
            SensitivityAnchor(11, 12),
        )
    if trigger_left is _DEFAULT:
        trigger_left = ServiceTriggerSettings(13, 77, TriggerMode.LONG)
    if trigger_right is _DEFAULT:
        trigger_right = ServiceTriggerSettings(14, 88, TriggerMode.SHORT)
    if button_bindings is None:
        button_bindings = {
            slot: _controller_button_mapping(ControllerButtonTarget.A)
            for slot in ButtonSlot
        }
        button_bindings[ButtonSlot.A] = _controller_button_mapping(ControllerButtonTarget.B)
    if lighting_zones is None:
        lighting_zones = {
            LightingZone.HOME: LightingSettings(
                light_on=True,
                mode=LightingMode.FLOW,
                brightness_byte=128,
                color=RgbColor(1, 2, 3),
            ),
            LightingZone.LEFT_LIGHT: LightingSettings(
                light_on=False,
                mode=LightingMode.BREATH,
                brightness_byte=64,
                color=RgbColor(4, 5, 6),
            ),
            LightingZone.RIGHT_LIGHT: LightingSettings(
                light_on=True,
                mode=LightingMode.FADE,
                brightness_byte=200,
                color=RgbColor(7, 8, 9),
            ),
        }
    if back_paddle_bindings is None:
        back_paddle_bindings = {}
    return ControllerSnapshot(
        polling_rate=polling_rate,
        vibration=vibration,
        deadzones=deadzones,
        axis_inversion_left=axis_inversion_left,
        axis_inversion_right=axis_inversion_right,
        sensitivity_left=sensitivity_left,
        sensitivity_right=sensitivity_right,
        trigger_left=trigger_left,
        trigger_right=trigger_right,
        button_bindings=button_bindings,
        lighting_zones=lighting_zones,
        back_paddle_bindings=back_paddle_bindings,
        step_size=step_size,
        sensitivity_left_8point=sensitivity_left_8point,
        sensitivity_right_8point=sensitivity_right_8point,
    )


def _whole_snapshot(**changes) -> ControllerSnapshot:
    """Nothing in it is missing."""

    paddles = dict.fromkeys(MacroSlot, BackPaddleBinding(ControllerButtonTarget.A))
    return replace(_full_snapshot(back_paddle_bindings=paddles), **changes)


def _other_snapshot() -> ControllerSnapshot:
    """Everything is different from :func:`_whole_snapshot`."""

    light = LightingSettings(True, LightingMode.ALWAYS_ON, 9, RgbColor(9, 9, 9))
    return _full_snapshot(
        polling_rate=PollingRate.HZ_1000,
        vibration=VibrationSettings(99, 88, 77, 66, TriggerVibrationMode.NATIVE),
        deadzones=StickDeadzones(21, 22, 23, 24),
        axis_inversion_left=AxisInversion(False, False),
        axis_inversion_right=AxisInversion(True, True),
        sensitivity_left=tuple(SensitivityAnchor(n, n + 1) for n in (10, 12, 14)),
        sensitivity_right=tuple(SensitivityAnchor(n, n + 1) for n in (16, 18, 20)),
        trigger_left=ServiceTriggerSettings(1, 2, TriggerMode.SHORT),
        trigger_right=ServiceTriggerSettings(3, 4, TriggerMode.LONG),
        button_bindings=dict.fromkeys(
            ButtonSlot, _controller_button_mapping(ControllerButtonTarget.X)
        ),
        lighting_zones=dict.fromkeys(LightingZone, light),
        back_paddle_bindings=dict.fromkeys(MacroSlot, BackPaddleBinding(None)),
        step_size=200,
    )


class _Controller:
    """Holds settings like a controller would, and lists what was asked of it.

    It can do nothing else, so a write that isn't meant to happen fails here.
    """

    def __init__(self, held: ControllerSnapshot) -> None:
        self.held = held
        self.sent: list[tuple] = []  # Field, slot and value.
        self.setting_writes_begun = 0
        self.events: list[tuple[str, str]] = []
        # How sending a field or slot goes, if not well. In a list: one after the other.
        self.goes: dict = {}
        self.ignores: set[str] = set()  # What it takes, and then doesn't keep.
        self.silent: dict = {}  # The error for a field or slot it doesn't answer about.
        # What reading everything gives instead of ``held``, one after the other.
        self.reads: list = []
        self.last_read_skipped_fields = 0
        self.connection_requires_readmission = False
        self.stop = MagicMock()
        self.let_go_of_another_controller = MagicMock()

    def _send(self, field, value, slot=None):
        name = field if slot is None else f"{field}[{slot.name}]"
        self.events.append(("sent", name))
        self.sent.append((field, slot, value))
        how = self.goes.get(field if slot is None else slot, WriteOutcome.OK)
        if isinstance(how, list):
            how = how.pop(0)
        if isinstance(how, Exception):
            raise how
        self.setting_writes_begun += how is not WriteOutcome.NOT_SENT
        if how is WriteOutcome.OK and field not in self.ignores:
            if slot is not None:
                value = {**getattr(self.held, field), slot: value}
            self.held = replace(self.held, **{field: value})
        return SimpleNamespace(outcome=how, error_code=None)

    def _get(self, *fields, slot=None):
        self.events.append(("read", fields[0] if slot is None else f"{fields[0]}[{slot.name}]"))
        for asked in (*fields, slot):
            if asked in self.silent:
                raise self.silent[asked]
        if slot is not None:
            return (getattr(self.held, fields[0]) or {}).get(slot)
        values = tuple(getattr(self.held, field) for field in fields)
        return values if len(values) > 1 else values[0]

    def get_all_settings(self):
        self.events.append(("read", "everything"))
        found = self.reads.pop(0) if self.reads else self.held
        if isinstance(found, BaseException):
            raise found
        return found

    def supports_8point_sensitivity(self) -> bool:
        return self.held.sensitivity_left_8point is not None

    def get_axis_inversion(self):
        return self._get("axis_inversion_left", "axis_inversion_right")

    def get_sensitivity_curves(self):
        return self._get("sensitivity_left", "sensitivity_right")

    def get_trigger_settings(self):
        return self._get("trigger_left", "trigger_right")

    def get_sensitivity_curve_8point(self, stick):
        return self._get(
            f"sensitivity_{'left' if stick == SENSITIVITY_STICK_LEFT else 'right'}_8point"
        )


def _asks(field):
    return lambda self: self._get(field)


def _asks_about_one(field):
    return lambda self, slot: self._get(field, slot=slot)


def _sends(field):
    return lambda self, value: self._send(field, value)


def _sends_one(field):
    return lambda self, slot, value: self._send(field, value, slot)


for _does, _what in (
    (_asks, {
        "get_polling_rate": "polling_rate", "get_vibration": "vibration",
        "get_deadzones": "deadzones", "get_step_size": "step_size",
        "get_motion_settings": "motion_settings",
    }),
    (_asks_about_one, {
        "get_button_binding": "button_bindings", "get_zone_lighting": "lighting_zones",
        "get_back_paddle_binding": "back_paddle_bindings",
    }),
    (_sends, {
        "set_polling_rate": "polling_rate", "set_vibration": "vibration",
        "set_all_deadzones": "deadzones", "set_step_size_verified": "step_size",
        "set_left_stick_inversion": "axis_inversion_left",
        "set_right_stick_inversion": "axis_inversion_right",
        "set_left_stick_sensitivity_curve": "sensitivity_left",
        "set_right_stick_sensitivity_curve": "sensitivity_right",
        "set_left_stick_sensitivity_curve_8point": "sensitivity_left_8point",
        "set_right_stick_sensitivity_curve_8point": "sensitivity_right_8point",
        "set_left_trigger_settings": "trigger_left",
        "set_right_trigger_settings": "trigger_right",
    }),
    (_sends_one, {
        "set_button_binding": "button_bindings", "set_zone_lighting_verified": "lighting_zones",
        "set_back_paddle_binding": "back_paddle_bindings",
    }),
):
    for _name, _field in _what.items():
        setattr(_Controller, _name, _does(_field))


def _connected_shell(controller, store=None) -> AppShell:
    """A shell that shows this controller, with a real device service."""

    shell = _make_shell(controller, store)
    service = shell.device_service = DeviceService(clock=lambda: 0.0)
    service.official_app_summary_service = MagicMock()
    service.official_app_summary_service.read_summary.return_value = None
    service.state.connection_state = "connected"
    service.state.device_class = "zd_ultimate_legend"
    service.state.stable_identifier = "USB\\VID_413D&PID_2104\\ABC123"
    shell._observe_controller_presence()
    return shell


def _shell_on(controller, store=None) -> AppShell:
    """The same, once it has read the controller."""

    shell = _connected_shell(controller, store)
    shell.refresh_from_controller()
    controller.events.clear()
    return shell


def _change(shell, **wanted) -> None:
    """Change these on the pages."""

    for field, value in wanted.items():
        for slot, one in value.items() if isinstance(value, dict) else ((None, value),):
            shell.draft.put(field, one, slot)


def _apply(shell, **wanted) -> ApplyResult | None:
    """Change these on the pages and press Apply."""

    _change(shell, **wanted)
    shell.apply_changes()
    return shell._last_apply_result


def _newest(shell) -> str:
    return render_log_message(shell.device_service.event_log[0])


class _DpgContextTestCase(unittest.TestCase):
    """The shell asks Dear PyGui whether an item exists.

    With no context that can crash the process, depending on what ran before.
    """

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        dpg.create_context()
        cls.addClassCleanup(dpg.destroy_context)

    def setUp(self) -> None:
        super().setUp()
        i18n.set_locale("en")
        self.addCleanup(i18n.set_locale, "en")


class _NoWaitTestCase(_DpgContextTestCase):
    def setUp(self) -> None:
        super().setUp()
        patcher = patch("zd_app.ui.app_shell.time.sleep")
        patcher.start()
        self.addCleanup(patcher.stop)


class SavedProfileTests(_NoWaitTestCase):
    def test_a_store_that_fails_lists_nothing(self) -> None:
        store = MagicMock()
        store.list_profiles.side_effect = RuntimeError("disk unavailable")
        shell = _make_shell(MagicMock(), store)
        with self.assertLogs("zd_app.ui.app_shell", level="WARNING"):
            self.assertEqual(shell.list_wrapper_profiles(), [])

    def test_files_that_could_not_be_opened_are_counted(self) -> None:
        store = MagicMock()
        profile = WrapperProfile(name="Apex", snapshot=_full_snapshot())
        store.list_profiles.return_value = ([profile], [object()])
        shell = _make_shell(MagicMock(), store)
        self.assertEqual(shell.list_wrapper_profiles(), [profile])
        self.assertEqual(shell.wrapper_profiles_skipped_count(), 1)

    def test_saving_keeps_everything_the_pages_show(self) -> None:
        store = MagicMock()
        store.find.return_value = None
        controller = _Controller(_whole_snapshot())
        shell = _shell_on(controller, store)
        _change(shell, step_size=7, polling_rate=PollingRate.HZ_500)
        shell._dpg_context_ready = True
        with dpg.window():
            dpg.add_input_text(tag=NAME_TAG, default_value="Apex")
        self.addCleanup(dpg.delete_item, NAME_TAG)

        shell.save_draft_as("  Apex ")

        saved = store.save_new.call_args.args[0]
        self.assertEqual(saved.name, "Apex")
        self.assertEqual(
            saved.snapshot,
            _whole_snapshot(step_size=7, polling_rate=PollingRate.HZ_500),
        )
        self.assertEqual(shell.note()[0].splitlines()[0], "OK: Saved Profile 1 as 'Apex'.")
        self.assertEqual(dpg.get_value(NAME_TAG), "")
        # It's only on this PC.
        self.assertEqual(controller.sent, [])
        self.assertEqual(len(shell.draft.changes()), 2)
        self.assertIsNone(shell.device_service.state.last_write_result)

    def test_nothing_is_saved_without_a_read_or_a_name(self) -> None:
        for reads, name, says in (
            ([TimeoutError(), TimeoutError()], "Apex", "Read the controller again"),
            ([], "   ", "Save failed: profile name is required."),
        ):
            with self.subTest(says):
                store = MagicMock()
                controller = _Controller(_whole_snapshot())
                controller.reads = list(reads)
                shell = _shell_on(controller, store)
                shell.save_draft_as(name)
                store.save.assert_not_called()
                store.save_new.assert_not_called()
                self.assertIn(says, shell._last_result_text())

    def test_saving_waits_for_a_controller_job(self) -> None:
        # An Apply or Safe Import is replacing the values read before it.
        store = MagicMock()
        store.find.return_value = None
        shell = _shell_on(_Controller(_whole_snapshot()), store)
        shell._hid_job_in_flight = True
        shell._refuse_hid_job = MagicMock()
        shell.save_draft_as("Stale")
        shell._refuse_hid_job.assert_called_once()
        store.save_new.assert_not_called()
        shell._hid_job_in_flight = False
        shell.save_draft_as("Fresh")
        store.save_new.assert_called_once()

    def test_saving_names_the_buttons_it_leaves_out(self) -> None:
        store = MagicMock()
        store.find.return_value = None
        plain = _controller_button_mapping(ControllerButtonTarget.B)
        bindings = {
            **dict.fromkeys(ButtonSlot, plain),
            ButtonSlot.UP: _A_MACRO,
            ButtonSlot.DOWN: ButtonMapping(0x02, 0x00, 0x04),
            ButtonSlot.LT: _A_MACRO,
        }
        shell = _shell_on(_Controller(_whole_snapshot(button_bindings=bindings)), store)
        shell.save_draft_as("Race")
        self.assertIn("Saved Profile 1 as 'Race'", _newest(shell))
        self.assertIn("Not in the profile: D-Pad Up, LT.", _newest(shell))

    def test_saving_names_what_was_not_read(self) -> None:
        whole = _whole_snapshot()

        def all_but(name, slot):
            return {name: {k: v for k, v in getattr(whole, name).items() if k is not slot}}

        for missed, names in (
            ({}, None),
            ({"polling_rate": None}, "Polling rate"),
            ({"sensitivity_left": None, "sensitivity_left_8point": PRESETS_8POINT["Linear"]}, None),
            ({"vibration": None, "sensitivity_left": None}, "Vibration, Left stick sensitivity"),
            (all_but("button_bindings", ButtonSlot.A), "Button binding A"),
            ({"button_bindings": {}, "lighting_zones": {}}, "Button bindings, Lighting zones"),
            (all_but("back_paddle_bindings", MacroSlot.M1), "Extra button M1"),
        ):
            with self.subTest(names=names):
                store = MagicMock()
                store.find.return_value = None
                shell = _shell_on(_Controller(replace(whole, **missed)), store)
                shell.save_draft_as("Race")
                rendered = _newest(shell)
                self.assertIn("Saved Profile 1 as 'Race'", rendered)
                if names is None:
                    self.assertNotIn("weren't read", rendered)
                else:
                    self.assertIn(f"because they weren't read: {names}. To add", rendered)

    def test_loading_sends_nothing_and_names_what_it_left_out(self) -> None:
        store = MagicMock()
        store.load.return_value = WrapperProfile("Apex", _whole_snapshot())
        controller = _Controller(replace(_other_snapshot(), vibration=None))
        shell = _shell_on(controller, store)
        _change(shell, deadzones=StickDeadzones(9, 9, 9, 9))
        shell.load_saved_profile("Apex")
        self.assertEqual(controller.events, [])
        self.assertEqual(shell.draft.whole(), _whole_snapshot(vibration=None))
        self.assertIn("Loaded 'Apex' into Profile 1 here.", _newest(shell))
        self.assertIn("can't set them here right now: Vibration.", _newest(shell))

    def test_loading_keeps_edits_to_what_is_not_in_it(self) -> None:
        # It was saved when the rumble and one button couldn't be read.
        held = _other_snapshot()
        lk = BackPaddleBinding(target=ControllerButtonTarget.LT)
        paddles = {slot: lk for slot in MacroSlot if slot is not MacroSlot.LK}
        wanted = _whole_snapshot(vibration=None, back_paddle_bindings=paddles)
        store = MagicMock()
        store.load.return_value = WrapperProfile("Apex", wanted)
        controller = _Controller(held)
        shell = _shell_on(controller, store)
        rumble = replace(held.vibration, left_grip_strength=42)
        shell.draft.put("vibration", rumble)
        shell.draft.put("back_paddle_bindings", lk, MacroSlot.LK)
        shell.draft.put("step_size", 9)
        shell.load_saved_profile("Apex")
        self.assertEqual(shell.draft.get("vibration"), rumble)
        self.assertEqual(shell.draft.get("back_paddle_bindings", MacroSlot.LK), lk)
        self.assertEqual(shell.draft.get("step_size"), wanted.step_size)
        self.assertIn("still here: Vibration, Extra button LK.", _newest(shell))
        self.assertEqual(controller.events, [])

    def test_a_warning_goes_with_the_profile_it_was_about(self) -> None:
        lt = BackPaddleBinding(target=ControllerButtonTarget.LT)
        old = WrapperProfile(
            "Old", empty_snapshot(back_paddle_bindings={MacroSlot.LM: lt}),
            current_button_names=False,
        )
        store = MagicMock()
        store.load.side_effect = [old, old, WrapperProfile("Apex", empty_snapshot(step_size=9))]
        shell = _shell_on(_Controller(_other_snapshot()), store)
        shell.draft.put("back_paddle_bindings", lt, MacroSlot.RM)
        warning = i18n.t("apply.result.old_button_names", slots="LM")
        for name, times in (("Old", 1), ("Old", 1), ("Apex", 0)):
            shell.load_saved_profile(name)
            self.assertEqual(_newest(shell).count(warning), times)
            self.assertEqual(len(shell.draft.about), times)
            self.assertIn("still here: Extra button RM.", _newest(shell))

    def test_a_profile_that_cannot_be_opened_changes_nothing(self) -> None:
        store = MagicMock()
        store.load.side_effect = WrapperProfileError("Profile not found: 'Apex'")
        shell = _shell_on(_Controller(_whole_snapshot()), store)
        _change(shell, step_size=7)
        shell.load_saved_profile("Apex")
        self.assertIn("Profile not found: 'Apex'", shell._last_result_text())
        self.assertIsNone(shell.device_service.state.last_write_result)
        self.assertEqual(shell.draft.get("step_size"), 7)

    def test_loading_old_button_names_says_what_to_check(self) -> None:
        paddles = {
            MacroSlot.LM: BackPaddleBinding(target=ControllerButtonTarget.LT),
            MacroSlot.RM: BackPaddleBinding(target=ControllerButtonTarget.A),
        }
        note = i18n.t("apply.result.old_button_names", slots="LM")
        for current in (False, True):
            store = MagicMock()
            store.load.return_value = WrapperProfile(
                "Apex", _whole_snapshot(back_paddle_bindings=paddles), current_button_names=current
            )
            shell = _shell_on(_Controller(_other_snapshot()), store)
            shell.load_saved_profile("Apex")
            self.assertEqual(note in _newest(shell), not current)

    def test_a_warning_from_loading_stays_until_it_is_sent(self) -> None:
        store = MagicMock()
        store.load.return_value = WrapperProfile(
            "Apex",
            _whole_snapshot(
                back_paddle_bindings={
                    MacroSlot.LM: BackPaddleBinding(target=ControllerButtonTarget.LT)
                }
            ),
            current_button_names=False,
        )
        shell = _shell_on(_Controller(_other_snapshot()), store)
        shell._dpg_context_ready = True
        shell.load_saved_profile("Apex")
        note = i18n.t("apply.result.old_button_names", slots="LM")
        self.assertIn(note, shell.note()[0])
        shell._tick_settings_service_tasks(time.time() + 60)  # Once the banner is gone.
        self.assertIn(note, shell.note()[0])

    def test_deleting(self) -> None:
        for deletes, says, worked in (
            ([True], "OK: Deleted profile 'Apex'.", True),
            ([False], "Delete failed: profile 'Apex' not found.", False),
            (WrapperProfileError("it's open elsewhere"), "Delete failed: it's open elsewhere", False),
        ):
            with self.subTest(says):
                store = MagicMock()
                store.delete.side_effect = deletes
                shell = _make_shell(MagicMock(), store)
                shell._update_apply_status = MagicMock()
                shell.rebuild_current_screen = MagicMock()
                shell._delete_wrapper_profile_confirmed("Apex")
                store.delete.assert_called_once_with("Apex")
                shell._update_apply_status.assert_called_once_with(says, worked)
                self.assertEqual(shell.rebuild_current_screen.called, worked)


class ApplyTests(_NoWaitTestCase):
    def test_a_loaded_profile_is_sent_whole_and_read_back(self) -> None:
        store = MagicMock()
        store.load.return_value = WrapperProfile("Apex", _whole_snapshot())
        controller = _Controller(_other_snapshot())
        shell = _shell_on(controller, store)
        shell.load_saved_profile("Apex")
        shell.apply_changes()

        self.assertEqual(controller.held, _whole_snapshot())
        self.assertEqual(len(controller.sent), 37)
        self.assertEqual(len({(field, slot) for field, slot, _value in controller.sent}), 37)
        results = [
            event for event in shell.device_service.recent_events(20) if "Changes sent" in event
        ]
        self.assertEqual(len(results), 1)
        self.assertIn("OK: Changes sent (37). (Profile 1)", results[0])
        self.assertIn(i18n.t("apply.result.readback_all_verified"), results[0])
        self.assertEqual(shell.device_service.state.last_write_result, "worked")
        self.assertEqual(shell.draft.changes(), [])

    def test_a_curve_with_eight_points_is_sent_as_one(self) -> None:
        controller = _Controller(_full_snapshot_8point())
        shell = _shell_on(controller)
        _apply(
            shell,
            sensitivity_left_8point=PRESETS_8POINT["Smooth"],
            sensitivity_right_8point=PRESETS_8POINT["Aggressive"],
        )
        self.assertEqual(
            controller.sent,
            [
                ("sensitivity_left_8point", None, PRESETS_8POINT["Smooth"]),
                ("sensitivity_right_8point", None, PRESETS_8POINT["Aggressive"]),
            ],
        )
        self.assertEqual(shell.device_service.state.last_write_result, "worked")

    def test_what_did_not_work_is_named_and_stays_on_the_page(self) -> None:
        wanted = _whole_snapshot()
        for how, problem, result, says in (
            (WriteOutcome.WRITE_FAILED, "failed", "failed", "(2 of 3 writes; 1 failed)"),
            (
                RuntimeError("boom"), "unknown", "unknown",
                "can't tell whether these settings changed: 1.",
            ),
        ):
            with self.subTest(problem):
                controller = _Controller(_other_snapshot())
                controller.goes["vibration"] = how
                shell = _shell_on(controller)
                shell._show_apply_failure_modal = MagicMock()
                applied = _apply(
                    shell, vibration=wanted.vibration, deadzones=wanted.deadzones, step_size=7
                )
                # The others were still sent.
                self.assertEqual(
                    [field for field, _slot, _value in controller.sent],
                    ["vibration", "deadzones", "step_size"],
                )
                self.assertEqual(
                    [(f.setting_label, f.problem) for f in applied.failed],
                    [("vibration", problem)],
                )
                self.assertIn("Partial: Not every change went through", _newest(shell))
                self.assertIn(says, _newest(shell))
                self.assertEqual(shell.device_service.state.last_write_result, result)
                self.assertEqual([c.field for c in shell.draft.changes()], ["vibration"])
                self.assertEqual(shell.draft.get("vibration"), wanted.vibration)
                shell._show_apply_failure_modal.assert_called_once_with(applied)

    def test_a_polling_rate_the_controller_did_not_take_is_not_called_sent_well(self) -> None:
        # Firmware before 1.18 says yes to 8000 Hz and keeps the rate it had.
        controller = _Controller(_other_snapshot())
        controller.ignores.add("polling_rate")
        shell = _shell_on(controller)
        shell._show_apply_failure_modal = MagicMock()
        _apply(shell, polling_rate=PollingRate.HZ_8000)
        self.assertIn(i18n.t("apply.result.readback_mismatch", n=1), _newest(shell))
        self.assertIn("was sent 8000 Hz, but reads back 1000 Hz.", _newest(shell))
        self.assertIn(i18n.t("apply.result.rate_needs_firmware"), _newest(shell))
        self.assertEqual(shell.device_service.state.sync_status, "Apply Unclear")
        self.assertIs(shell.draft.was("polling_rate"), PollingRate.HZ_1000)
        self.assertIs(shell.draft.get("polling_rate"), PollingRate.HZ_8000)
        shell._show_apply_failure_modal.assert_called_once()

    def test_nothing_is_sent_before_consent_to_another_device_or_while_busy(self) -> None:
        def no_consent(shell) -> None:
            shell._consent_pending_write_allowed_or_refuse = lambda: False

        def another_device(shell) -> None:
            shell.device_service.state.device_class = "generic_xinput"

        def busy(shell) -> None:
            shell._hid_job_in_flight = True

        for refuse in (no_consent, another_device, busy):
            with self.subTest(refuse.__name__):
                controller = _Controller(_whole_snapshot())
                shell = _shell_on(controller)
                shell.restore_point_service.capture.reset_mock()
                refuse(shell)
                _apply(shell, step_size=7)
                self.assertEqual(controller.events, [])
                shell.restore_point_service.capture.assert_not_called()
                self.assertEqual(shell.draft.get("step_size"), 7)

    # -- the window with what failed, and Retry ------------------------------

    def _press(self, label: str) -> None:
        button = next(
            item
            for item in dpg.get_all_items()
            if dpg.get_item_label(item) == label and dpg.get_item_callback(item)
        )
        dpg.get_item_callback(button)()

    def test_the_window_names_what_failed_and_retries_only_that(self) -> None:
        wanted = _whole_snapshot()
        controller = _Controller(_other_snapshot())
        controller.goes["vibration"] = [WriteOutcome.WRITE_FAILED, WriteOutcome.OK]
        shell = _shell_on(controller)
        shell._dpg_context_ready = True
        _apply(shell, vibration=wanted.vibration, deadzones=wanted.deadzones)
        self.assertEqual(
            dpg.get_item_label("apply_failure_modal"), "Profile Apply Incomplete"
        )
        self.assertTrue(
            any("- Vibration: " in str(dpg.get_value(item)) for item in dpg.get_all_items())
        )
        controller.sent.clear()

        self._press("Retry Failed Only")

        self.assertEqual(controller.sent, [("vibration", None, wanted.vibration)])
        self.assertFalse(dpg.does_item_exist("apply_failure_modal"))
        self.assertIn(
            "OK: Retried 1 failed settings",
            render_log_message(shell.device_service.last_apply_result),
        )
        self.assertEqual(shell.draft.changes(), [])

    def test_dismissing_the_window_sends_nothing(self) -> None:
        controller = _Controller(_other_snapshot())
        controller.goes["vibration"] = WriteOutcome.WRITE_FAILED
        shell = _shell_on(controller)
        shell._dpg_context_ready = True
        _apply(shell, vibration=_whole_snapshot().vibration)
        controller.events.clear()
        self._press("OK")
        self.assertFalse(dpg.does_item_exist("apply_failure_modal"))
        self.assertEqual(controller.events, [])

    def test_a_retry_still_says_there_is_no_restore_point(self) -> None:
        controller = _Controller(_other_snapshot())
        controller.goes["vibration"] = [WriteOutcome.WRITE_FAILED, WriteOutcome.OK]
        shell = _shell_on(controller)
        shell.restore_point_service.capture.side_effect = None
        shell.restore_point_service.capture.return_value = None
        shell._open_no_restore_point_confirm = lambda *, on_continue, **_rest: on_continue()
        note = i18n.t("apply.result.no_restore_point_note")
        _apply(shell, vibration=_whole_snapshot().vibration)
        self.assertIn(note, _newest(shell))
        retried = shell._retry_failed_settings()
        self.assertEqual(retried.failed, [])
        self.assertTrue(retried.no_restore_point)
        self.assertIs(shell._last_apply_result, retried)
        result = shell.device_service.last_apply_result
        self.assertIn("Retried 1 failed settings", render_log_message(result))
        # A report quotes the last result only when something went wrong.
        report = build_compatibility_report(
            device_state=DeviceState(last_write_result="failed"), last_apply_result=result
        )
        for text in (render_log_message(result), report.to_issue_body()):
            self.assertIn(note, text)

    # -- what isn't a write --------------------------------------------------

    def _assert_no_write_recorded(self, shell) -> str:
        """The newest log line, once it's clear that no write was noted."""

        service = shell.device_service
        self.assertIsNone(service.state.last_apply_time)
        self.assertIsNone(service.state.last_write_result)
        report = build_compatibility_report(
            device_state=service.state,
            last_apply_result=service.last_apply_result,
        )
        self.assertIn(i18n.t("compat_report.evidence.write_not_tried"), report.to_issue_body())
        return _newest(shell)

    def test_a_retry_that_left_everything_alone_does_not_say_it_wrote(self) -> None:
        bindings = {**_whole_snapshot().button_bindings, ButtonSlot.A: _A_MACRO}
        shell = _shell_on(_Controller(_whole_snapshot(button_bindings=bindings)))
        write = MagicMock()
        failure = ApplyFailure(
            setting_label="binding_A", error="write failed", is_transient=True, retry_fn=write
        )
        shell._open_profile_apply_readback_details_modal = MagicMock()
        shell.refresh_from_controller = MagicMock()
        shell._retry_failed_settings(
            [failure],
            originating_result=ApplyResult(
                unverified_writes=("step_size",), maybe_renamed_paddles=("LM",)
            ),
        )
        write.assert_not_called()
        rendered = self._assert_no_write_recorded(shell)
        self.assertIn("Nothing was written.", rendered)
        self.assertIn("Left as they are: A.", rendered)
        self.assertIn("Check that LM do what you want", rendered)
        opened = shell._open_profile_apply_readback_details_modal
        opened.assert_called_once_with(shell._last_apply_result)
        self.assertNotIn("succeeded", rendered)
        self.assertNotIn("Some changes were written", rendered)

    def test_an_apply_or_retry_stopped_before_it_sent_anything_is_not_a_write(self) -> None:
        # The connection ended first, so every setting failed without a call.
        failure = ApplyFailure(
            setting_label="vibration", error="gone", is_transient=True, retry_fn=MagicMock(),
            problem="not_sent",
        )
        stopped = ApplyResult(total_attempted=1, failed=[failure])
        self.assertTrue(stopped.nothing_sent)
        tried = replace(
            stopped, attempted_labels=("vibration",), failed=[replace(failure, problem="failed")]
        )
        for stopped_or_tried, sent in ((stopped, False), (tried, True)):
            for retry in (False, True):
                with self.subTest(sent=sent, retry=retry):
                    result = replace(stopped_or_tried)
                    shell = _shell_on(_Controller(_other_snapshot()))
                    shell._record_wear_event = MagicMock()
                    shell._open_profile_apply_readback_details_modal = MagicMock()
                    shell._apply_coordinator = MagicMock()
                    shell._apply_coordinator.apply_snapshot.return_value = result
                    shell._apply_coordinator.retry_failures.return_value = result
                    if retry:
                        shell._retry_failed_settings([failure], originating_result=result)
                    else:
                        _apply(shell, vibration=_whole_snapshot().vibration)
                    if sent:
                        self.assertEqual(shell.device_service.state.last_write_result, "failed")
                    else:
                        self._assert_no_write_recorded(shell)
                        said = shell._last_result_text()
                        self.assertIn("nothing was sent to the controller", said)
                        self.assertNotIn("failed", said)
                    if not retry:
                        self.assertEqual(shell._record_wear_event.call_count, int(sent))
                        self.assertEqual(len(shell.draft.changes()), 1)
                    # Either way the failures are shown, with Retry.
                    shell._open_profile_apply_readback_details_modal.assert_called_once()

    def test_an_apply_that_wrote_nothing_is_not_a_write(self) -> None:
        # Another app put a key on A right after the restore point was saved.
        controller = _Controller(_other_snapshot())
        shell = _shell_on(controller)
        shell._record_wear_event = MagicMock()
        save = shell.restore_point_service.capture.side_effect

        def save_then_change(*args, **kwargs):
            saved = save(*args, **kwargs)
            controller.held = replace(
                controller.held,
                button_bindings={**controller.held.button_bindings, ButtonSlot.A: _A_MACRO},
            )
            return saved

        shell.restore_point_service.capture.side_effect = save_then_change
        plain = _controller_button_mapping(ControllerButtonTarget.B)
        _apply(shell, button_bindings={ButtonSlot.A: plain})
        self.assertEqual(controller.sent, [])
        shell._record_wear_event.assert_not_called()
        self._assert_no_write_recorded(shell)
        said = shell._last_result_text()
        self.assertIn("Nothing was written.", said)
        self.assertIn("Left as they are: A.", said)


class ApplyReadBackTests(_NoWaitTestCase):
    def test_what_the_controller_did_not_keep_is_found_without_writing_again(self) -> None:
        controller = _Controller(_other_snapshot())
        kept = {"polling_rate", "lighting_zones", "step_size", "back_paddle_bindings"}
        plain = {
            "vibration", "deadzones", "axis_inversion_left", "axis_inversion_right",
            "sensitivity_left", "sensitivity_right", "trigger_left", "trigger_right",
            "button_bindings",
        }
        controller.ignores = set(plain)
        shell = _shell_on(controller)
        shell._show_apply_failure_modal = MagicMock()
        wanted = _whole_snapshot()
        found = _apply(
            shell, **{name: getattr(wanted, name) for name in plain | kept}
        ).readback_verification

        outcomes = {outcome.field_name: outcome.verify_matched for outcome in found.fields}
        self.assertEqual(
            {name for name, matched in outcomes.items() if matched is False}, plain
        )
        self.assertEqual({name for name, matched in outcomes.items() if matched}, kept)
        self.assertEqual(found.mismatched, len(plain))
        # Before the first write, only what the buttons do is looked at. After the last one,
        # everything is read, and nothing is written again.
        sent = [i for i, (kind, _name) in enumerate(controller.events) if kind == "sent"]
        self.assertEqual(len(sent), 37)
        self.assertEqual(sent, list(range(sent[0], sent[0] + 37)))
        self.assertTrue(
            all("_bindings[" in name for _kind, name in controller.events[:sent[0]])
        )
        self.assertEqual(
            [name for kind, name in controller.events if kind == "sent"],
            [
                "polling_rate",
                *(f"back_paddle_bindings[{slot.name}]" for slot in MacroSlot),
                "vibration", "deadzones", "axis_inversion_left", "axis_inversion_right",
                "sensitivity_left", "sensitivity_right", "trigger_left", "trigger_right",
                *(f"button_bindings[{slot.name}]" for slot in ButtonSlot),
                *(f"lighting_zones[{zone.name}]" for zone in LightingZone),
                "step_size",
            ],
        )

    def test_what_could_not_be_read_back_is_not_called_different(self) -> None:
        wanted = _whole_snapshot()
        a_and_b = {slot: wanted.button_bindings[slot] for slot in (ButtonSlot.A, ButtonSlot.B)}
        for silent, changes, field, says in (
            ("vibration", {"vibration": wanted.vibration}, "vibration", "TimeoutError: no answer"),
            (ButtonSlot.B, {"button_bindings": a_and_b}, "button_bindings", "no answer"),
        ):
            with self.subTest(field):
                controller = _Controller(_other_snapshot())
                shell = _shell_on(controller)
                controller.silent[silent] = TimeoutError("no answer")
                found = _apply(shell, **changes).readback_verification
                self.assertEqual((found.mismatched, found.could_not_verify), (0, 1))
                self.assertEqual(found.fields[0].field_name, field)
                self.assertIsNone(found.fields[0].verify_matched)
                self.assertIn(says, found.fields[0].verify_note)
                self.assertIn(
                    i18n.t("apply.result.readback_unconfirmed", n=1),
                    render_log_message(shell.device_service.last_apply_result),
                )
                self.assertEqual(shell.device_service.state.last_write_result, "unconfirmed")

    def test_a_read_back_that_broke_says_nothing_was_confirmed(self) -> None:
        # Without this, the result would look like one that was all confirmed.
        wanted = _whole_snapshot()
        for failed in (False, True):
            with self.subTest(failed=failed):
                controller = _Controller(_other_snapshot())
                if failed:
                    controller.goes["deadzones"] = WriteOutcome.WRITE_FAILED
                shell = _shell_on(controller)
                shell._show_apply_failure_modal = MagicMock()
                with patch(
                    "zd_app.ui.app_shell.fresh_read", side_effect=RuntimeError("it broke")
                ), self.assertLogs("zd_app.ui.app_shell", level="WARNING"):
                    result = _apply(shell, vibration=wanted.vibration, deadzones=wanted.deadzones)
                self.assertEqual(result.succeeded, 1 if failed else 2)
                self.assertEqual(
                    [f.setting_label for f in result.failed], ["deadzones"] if failed else []
                )
                found = result.readback_verification
                self.assertEqual(found.attempted, 2)
                self.assertEqual((found.verified_matched, found.mismatched), (0, 0))
                # What failed wasn't written, so it isn't "written but not confirmed".
                written = 1 if failed else 2
                self.assertEqual((found.wrote_succeeded, found.could_not_verify), (written,) * 2)
                self.assertEqual(found.write_failed, int(failed))
                by_name = {outcome.field_name: outcome for outcome in found.fields}
                self.assertTrue(by_name["vibration"].write_succeeded)
                self.assertEqual(by_name["deadzones"].write_succeeded, not failed)
                for outcome in found.fields:
                    self.assertIsNone(outcome.verify_matched)
                self.assertIn(
                    "post-apply read-back sweep failed", by_name["vibration"].verify_note
                )
                self.assertTrue(shell.has_apply_details())
                self.assertEqual(
                    shell.device_service.state.last_write_result,
                    "failed" if failed else "unconfirmed",
                )

    def test_the_extra_buttons_are_read_back(self) -> None:
        macro = BackPaddleBinding.from_steps((PaddleStep(0x0F, 10, 20),) * 2, loop=True)
        for keeps in (True, False):
            with self.subTest(keeps=keeps):
                controller = _Controller(_other_snapshot())
                controller.ignores = set() if keeps else {"back_paddle_bindings"}
                shell = _shell_on(controller)
                shell._show_apply_failure_modal = MagicMock()
                found = _apply(
                    shell, back_paddle_bindings={MacroSlot.M1: macro}
                ).readback_verification
                self.assertEqual(
                    (found.verified_matched, found.mismatched, found.could_not_verify),
                    (int(keeps), int(not keeps), 0),
                )

    def _apply_then_retry(self, *outcomes, before_retry=lambda shell, controller: None, still_open=True):
        """Apply vibration, which the controller keeps at something else, and deadzones.

        ``outcomes`` is how sending the deadzones goes, the first time and for each
        Retry after it. Returns the shell and what the last one found, by field.
        """

        wanted = _whole_snapshot()
        controller = _Controller(_other_snapshot())
        controller.ignores.add("vibration")
        controller.goes["deadzones"] = list(outcomes)
        shell = _shell_on(controller)
        shell._show_apply_failure_modal = MagicMock()
        _apply(shell, vibration=wanted.vibration, deadzones=wanted.deadzones)
        before_retry(shell, controller)
        with patch("zd_app.ui.app_shell._EditSession.still_open", return_value=still_open):
            for _ in outcomes[1:]:
                shell._retry_failed_settings()
        found = shell._last_apply_result.readback_verification
        return shell, {outcome.field_name: outcome for outcome in found.fields}

    def test_a_retry_reads_back_all_of_the_apply(self) -> None:
        failed, ok = WriteOutcome.WRITE_FAILED, WriteOutcome.OK
        for outcomes in ((failed, ok), (failed, failed, ok)):
            with self.subTest(outcomes=outcomes):
                shell, found = self._apply_then_retry(*outcomes)
                self.assertEqual(set(found), {"vibration", "deadzones"})
                self.assertTrue(found["deadzones"].verify_matched)
                # Not retried, and still different on the controller.
                self.assertTrue(found["vibration"].write_succeeded)
                self.assertIs(found["vibration"].verify_matched, False)
                self.assertIn(
                    i18n.t("apply.result.readback_mismatch", n=1),
                    render_log_message(shell.device_service.last_apply_result),
                )
                self.assertNotIn("confirmed", shell.device_service.state.data_freshness)
                # What differs is shown, after the Apply and after each Retry.
                shown = [call.args[0] for call in shell._show_apply_failure_modal.call_args_list]
                self.assertEqual(len(shown), len(outcomes))
                self.assertIs(shown[-1], shell._last_apply_result)

    def test_a_retry_that_finds_everything_right_says_so(self) -> None:
        def settle(_shell, controller) -> None:
            controller.held = replace(controller.held, vibration=_whole_snapshot().vibration)

        shell, found = self._apply_then_retry(
            WriteOutcome.WRITE_FAILED, WriteOutcome.OK, before_retry=settle
        )
        self.assertTrue(all(outcome.verify_matched for outcome in found.values()))
        shell._show_apply_failure_modal.assert_called_once()  # Only after the Apply.
        self.assertIn(
            i18n.t("apply.result.readback_all_verified"),
            render_log_message(shell.device_service.last_apply_result),
        )

    def test_a_button_a_retry_leaves_alone_still_went_wrong_before(self) -> None:
        wanted = _whole_snapshot()
        for how in (WriteOutcome.WRITE_FAILED, WriteOutcome.UNKNOWN, WriteOutcome.NOT_SENT):
            with self.subTest(how):
                controller = _Controller(_other_snapshot())
                controller.goes = {
                    "deadzones": [WriteOutcome.WRITE_FAILED, WriteOutcome.OK], ButtonSlot.A: how,
                }
                shell = _shell_on(controller)
                shell._show_apply_failure_modal = MagicMock()
                _apply(
                    shell,
                    deadzones=wanted.deadzones,
                    button_bindings={ButtonSlot.A: wanted.button_bindings[ButtonSlot.A]},
                )
                controller.held = replace(
                    controller.held,
                    button_bindings={**controller.held.button_bindings, ButtonSlot.A: _A_MACRO},
                )
                shell._retry_failed_settings()
                tries = [slot for _field, slot, _value in controller.sent if slot is ButtonSlot.A]
                self.assertEqual(len(tries), 1)
                result = shell._last_apply_result
                self.assertEqual(result.kept_bindings, ("A",))
                found = {f.field_name: f for f in result.readback_verification.fields}
                self.assertTrue(found["deadzones"].verify_matched)
                said = render_log_message(shell.device_service.last_apply_result)
                self.assertIn("Left as they are: A", said)
                confirmed = i18n.t("apply.result.readback_all_verified")
                if how is WriteOutcome.NOT_SENT:
                    self.assertEqual(set(found), {"deadzones"})
                    self.assertIn(confirmed, said)
                else:
                    self.assertFalse(found["button_bindings"].write_succeeded)
                    self.assertNotIn(confirmed, said)
                    self.assertNotEqual(shell.device_service.state.sync_status, "Ready")

    def test_a_retry_that_could_not_send_keeps_what_was_found_before(self) -> None:
        def gone(shell, _controller) -> None:
            shell._apply_coordinator.retry_failures = lambda failures, originating_result: ApplyResult(
                total_attempted=1,
                failed=[replace(failures[0], problem="not_sent")],
                snapshot=originating_result.snapshot,
            )

        for still_open in (False, True):
            with self.subTest(still_open=still_open):
                _shell, found = self._apply_then_retry(
                    WriteOutcome.WRITE_FAILED, WriteOutcome.OK, before_retry=gone,
                    still_open=still_open,
                )
                self.assertIs(found["vibration"].verify_matched, False)
                # It did go out once, and how that went is still the newest word on it.
                self.assertEqual(found["deadzones"].write_problem, "failed")


class ResultTextTests(_DpgContextTestCase):
    def test_apply_failure_row_label_localizes_in_zh_cn(self) -> None:
        try:
            i18n.set_locale("zh-CN")

            rows = [
                _format_apply_failure_row(ApplyFailure("polling", "boom", True)),
                _format_apply_failure_row(ApplyFailure("back_paddle_M1", "boom", False)),
                _format_apply_failure_row(ApplyFailure("binding_A", "boom", False)),
            ]

            self.assertIn("轮询率", rows[0])
            self.assertIn("暂时性", rows[0])
            self.assertIn("额外按键 M1", rows[1])
            self.assertIn("按键映射 A", rows[2])
        finally:
            i18n.set_locale("en")

    def test_apply_failure_unknown_slug_falls_back_to_raw(self) -> None:
        row = _format_apply_failure_row(ApplyFailure("future_slug", "boom", False))

        self.assertIn("future_slug", row)
        self.assertNotIn("[apply.failure.row_label.future_slug]", row)

    def test_apply_failure_rows_do_not_expose_representative_raw_slugs_in_zh_cn(self) -> None:
        try:
            i18n.set_locale("zh-CN")
            rows = [
                _format_apply_failure_row(ApplyFailure("back_paddle_M3", "boom", False)),
                _format_apply_failure_row(ApplyFailure("binding_A", "boom", False)),
                _format_apply_failure_row(ApplyFailure("axis_inv_left", "boom", False)),
            ]
            rendered = "\n".join(rows)

            self.assertNotIn("back_paddle_M3", rendered)
            self.assertNotIn("binding_A", rendered)
            self.assertNotIn("axis_inv_left", rendered)
        finally:
            i18n.set_locale("en")

    def test_what_a_button_was_left_alone_for_is_named(self) -> None:
        message = _make_shell()._with_sensitivity_downgrade_notice(
            "Applied", ApplyResult(kept_bindings=("A", "BACK"))
        )
        self.assertIn("Left as they are: A, Back.", render_log_message(message))

    def test_an_unconfirmed_write_is_noted_next_to_a_downgraded_curve(self) -> None:
        message = _make_shell()._with_sensitivity_downgrade_notice(
            LogEntry("12:00:00", "apply.changes.partial", {"m": 0, "n": 1, "k": 1}),
            ApplyResult(
                attempted_labels=("sens_left", "step_size"),
                sensitivity_downgrades=("sens_left",),
                unverified_writes=("step_size",),
            ),
        )
        self.assertIsInstance(message, ComposedLogEntry)
        self.assertEqual(
            message.note_keys,
            ("apply.result.sens_8point_downgraded", "apply.result.write_unverified"),
        )
        self.assertIn(i18n.t("apply.result.write_unverified"), render_log_message(message))

    def test_a_result_and_its_notes_are_translated_again_everywhere(self) -> None:
        shell = _make_shell(MagicMock())
        service = shell.device_service = DeviceService(clock=lambda: 0.0)
        shell._dpg_context_ready = True
        notes = (
            "Sensitivity: the 8-point curve could not be confirmed",
            "Note: there is no complete restore point from before this apply.",
        )
        i18n.set_locale("zh-CN")
        message = shell._with_sensitivity_downgrade_notice(
            LogEntry("12:00:00", "apply.changes.partial", {"m": 0, "n": 1, "k": 1}),
            ApplyResult(attempted_labels=("sens_left",), sensitivity_downgrades=("sens_left",)),
        )
        shell._record_settings_apply_result(False, message, no_restore_point=True)
        self.assertEqual(len(service.event_log), 1)
        self.assertIn("注意", service.recent_events(1)[0])
        self.assertIn("注意", shell.note()[0])

        i18n.set_locale("en")
        report = build_compatibility_report(
            device_state=service.state,
            last_apply_result=service.last_apply_result,
            recent_events=service.recent_events(8),
        )
        activity = service.recent_events(1)[0]
        for rendered in (
            shell.note()[0], _last_apply_result_text(service), activity, report.to_issue_body()
        ):
            for note in notes:
                self.assertIn(note, rendered)
            self.assertNotIn("注意", rendered)
        for note in notes:
            self.assertEqual(activity.count(note), 1)

    def test_a_result_names_the_profile_in_the_language_shown(self) -> None:
        for message, english, chinese in (
            (
                LogEntry("12:00:00", "apply.profile.save.failed", {"reason": "x"}),
                "12:00:00  Save failed: x (Profile 1)", "保存失败：x（配置文件 1）",
            ),
            ("Legacy result.", "Legacy result. (Profile 1)", "Legacy result.（配置文件 1）"),
        ):
            with self.subTest(message):
                shell = _make_shell(MagicMock())
                shell.device_service = DeviceService(clock=lambda: 0.0)
                i18n.set_locale("en")
                shell._record_settings_apply_result(True, message)
                self.assertTrue(shell.device_service.recent_events(1)[0].endswith(english))
                i18n.set_locale("zh-CN")
                self.assertTrue(shell.device_service.recent_events(1)[0].endswith(chinese))

    def test_the_banner_goes_away_by_itself(self) -> None:
        shell = _shell_on(_Controller(_whole_snapshot()))
        shell._dpg_context_ready = True
        shell._record_settings_apply_result(True, "It worked.")
        self.assertEqual(shell.note(), ("OK: It worked. (Profile 1)", True))
        shell._tick_settings_service_tasks(time.time())
        self.assertIsNotNone(shell._apply_status_message)
        shell._tick_settings_service_tasks(time.time() + 60)
        self.assertEqual(shell.note(), ("It worked. (Profile 1)", False))


class PreferencesTests(_DpgContextTestCase):
    def test_rebuild_full_ui_called_on_locale_change(self) -> None:
        shell = _make_shell(MagicMock())
        shell.rebuild_full_ui = MagicMock()

        shell.update_language("zh-CN")

        shell.rebuild_full_ui.assert_called_once_with()
        self.assertEqual(shell.settings.language, "zh-CN")
        shell.device_service.log_i18n_event.assert_called_with(
            "log.setting.updated",
            label_key="setting.label.language",
        )

    def test_update_language_applies_locale_even_when_save_fails(self) -> None:
        # A4: a settings save OSError (disk full / locked file) must NOT abort
        # update_language before the locale is applied — otherwise in-memory
        # state, the active locale, and the visible UI desync. The save failure
        # is swallowed (logged); the locale change still happens.
        shell = _make_shell(MagicMock())
        shell.settings_store.save.side_effect = OSError("disk full")
        shell._locale_router.set_locale = MagicMock()

        shell.update_language("zh-CN")  # must not raise

        self.assertEqual(shell.settings.language, "zh-CN")
        shell._locale_router.set_locale.assert_called_once_with("zh-CN")

    def test_update_language_unshipped_locale_falls_back_to_default(self) -> None:
        shell = _make_shell(MagicMock())
        shell._locale_router.set_locale = MagicMock()

        # "ja" is not a shipped locale (en, zh-CN, ko are); it must fall back.
        shell.update_language("ja")

        self.assertEqual(shell.settings.language, "en")
        shell._locale_router.set_locale.assert_called_once_with("en")
    def test_changing_a_setting_is_logged_in_the_language_shown(self) -> None:
        shell = _make_shell(MagicMock())
        shell.device_service = DeviceService(clock=lambda: 0.0)
        for key, label_key in (
            ("diagnostics_bundle_dir", "setting.label.diagnostics_bundle_dir"),
            ("future_setting", None),
        ):
            shell.update_setting(key, "somewhere")
            for locale in ("en", "zh-CN"):
                i18n.set_locale(locale)
                label = i18n.t(label_key) if label_key else key
                self.assertTrue(
                    shell.device_service.recent_events(1)[0].endswith(
                        i18n.t("log.setting.updated", label=label)
                    )
                )
            i18n.set_locale("en")

    def test_restoring_the_defaults_always_builds_the_window_again(self) -> None:
        # The language may not change, and then nothing else would do it.
        seen = {
            "first_run_acknowledged": True, "last_reviewed_crash_timestamp": "2026-12-30T00:00:00Z",
        }
        for language, rebuilds in (("en", 1), ("zh-CN", 2)):
            with self.subTest(language):
                shell = _make_shell()
                shell.settings = AppSettings(language=language, logging_verbosity="Verbose", **seen)
                i18n.set_locale(language)
                with patch.object(shell, "rebuild_full_ui") as rebuild, patch.object(
                    shell, "_show_wanted_colors"
                ), patch("zd_app.ui.app_shell.bind_default_font"), patch(
                    "zd_app.services.logging_setup.apply_logging_verbosity"
                ):
                    shell.restore_app_defaults()
                # What the user has already accepted or reviewed isn't a preference.
                self.assertEqual(shell.settings, AppSettings(**seen))
                self.assertEqual(rebuild.call_count, rebuilds)


class PresenceTests(_DpgContextTestCase):
    def test_a_read_that_was_asked_for_is_done_once(self) -> None:
        shell = _make_shell(MagicMock())
        shell._needs_hydration = True
        shell.refresh_from_controller = MagicMock()
        for _ in range(2):
            shell._tick_settings_service_tasks(10.0)
        self.assertFalse(shell._needs_hydration)
        shell.refresh_from_controller.assert_called_once_with()

    def test_only_a_zd_controller_is_said_to_be_read_after_a_reconnect(self) -> None:
        for device_class, key in (
            ("zd_ultimate_legend", "log.controller.reconnected_reading"),
            ("other", "log.controller.reconnected"),
        ):
            with self.subTest(device_class):
                shell = _make_shell(MagicMock())
                shell.device_service.state.connection_state = "connected"
                shell.device_service.state.device_class = device_class
                shell._last_connection_state = "no_device"
                shell._handle_presence_change()
                shell.device_service.log_i18n_event.assert_called_once_with(key)

    def test_tick_detects_absent_to_present_transition_and_triggers_hydration(self) -> None:
        settings_service = MagicMock()
        shell = _make_shell(settings_service)
        shell._defer_ui_armed = True
        shell.rebuild_current_screen = MagicMock()
        shell.refresh_from_controller = MagicMock()
        shell._last_tick = 10.0
        states = ["no_device", "connected"]

        def refresh_state(*, background: bool = False, force_probe: bool = False, allow_probe: bool = True):
            del background, allow_probe
            shell.device_service.state.connection_state = (
                "connected" if force_probe else states.pop(0)
            )
            return shell.device_service.state

        shell.device_service.refresh_state.side_effect = refresh_state

        with patch("zd_app.ui.app_shell.time.time", return_value=10.0):
            shell._tick()
        self.assertEqual(shell._last_connection_state, "no_device")
        self.assertFalse(shell._needs_hydration)

        shell._last_tick = 13.0
        with patch("zd_app.ui.app_shell.time.time", return_value=13.0):
            shell._tick()

        shell.device_service.refresh_state.assert_any_call(
            background=False,
            force_probe=True,
        )
        self.assertFalse(shell._needs_hydration)
        shell.refresh_from_controller.assert_called_once_with()
        settings_service.stop.assert_called_once_with()
        shell.device_service.log_i18n_event.assert_any_call(
            "log.controller.reconnected_reading"
        )
        self.assertEqual(shell._last_connection_state, "connected")

        # The page is built again too, but not in the middle of the tick.
        shell.rebuild_current_screen.assert_not_called()
        shell._drain_deferred_ui_calls()
        shell.rebuild_current_screen.assert_called_once_with()

    def test_tick_steady_connected_no_rehydrate(self) -> None:
        shell = _make_shell(MagicMock())
        shell.device_service.state.connection_state = "connected"
        shell._last_connection_state = "connected"
        shell._last_tick = 10.0

        def refresh_state(*, background: bool = False, force_probe: bool = False, allow_probe: bool = True):
            del background, force_probe, allow_probe
            shell.device_service.state.connection_state = "connected"
            return shell.device_service.state

        shell.device_service.refresh_state.side_effect = refresh_state

        with patch("zd_app.ui.app_shell.time.time", return_value=10.0):
            shell._tick()
        shell._last_tick = 13.0
        with patch("zd_app.ui.app_shell.time.time", return_value=13.0):
            shell._tick()

        force_probe_calls = [
            call
            for call in shell.device_service.refresh_state.call_args_list
            if call.kwargs.get("force_probe") is True
        ]
        self.assertEqual(force_probe_calls, [])
        self.assertFalse(shell._needs_hydration)
        shell.settings_service.stop.assert_not_called()
        self.assertEqual(shell._last_connection_state, "connected")

    def test_tick_present_to_absent_transition_no_rehydrate(self) -> None:
        shell = _make_shell(MagicMock())
        shell.device_service.state.connection_state = "connected"
        shell._last_connection_state = "connected"
        shell._last_tick = 10.0
        states = ["connected", "no_device"]

        def refresh_state(*, background: bool = False, force_probe: bool = False, allow_probe: bool = True):
            del background, force_probe, allow_probe
            shell.device_service.state.connection_state = states.pop(0)
            return shell.device_service.state

        shell.device_service.refresh_state.side_effect = refresh_state

        with patch("zd_app.ui.app_shell.time.time", return_value=10.0):
            shell._tick()
        shell._last_tick = 13.0
        with patch("zd_app.ui.app_shell.time.time", return_value=13.0):
            shell._tick()

        force_probe_calls = [
            call
            for call in shell.device_service.refresh_state.call_args_list
            if call.kwargs.get("force_probe") is True
        ]
        self.assertEqual(force_probe_calls, [])
        self.assertFalse(shell._needs_hydration)
        # The disconnect transition invalidates the controller-bound service
        # immediately; it must not leave a session for the departed device live.
        shell.settings_service.stop.assert_called_once_with()
        self.assertEqual(shell._last_connection_state, "no_device")

    def test_tick_disconnect_logs_event_and_defers_screen_rebuild_once(self) -> None:
        shell = _make_shell(MagicMock())
        shell._defer_ui_armed = True
        shell.device_service.state = DeviceState(
            connection_state="connected",
            device_class="zd_ultimate_legend",
            xinput_slot=0,
        )
        shell._last_connection_state = "connected"
        shell._last_tick = 10.0
        shell.rebuild_current_screen = MagicMock()

        def refresh_state(*, background: bool = False, force_probe: bool = False, allow_probe: bool = True):
            del background, force_probe, allow_probe
            shell.device_service.state.connection_state = "no_device"
            shell.device_service.state.device_class = "none"
            shell.device_service.state.xinput_slot = None
            return shell.device_service.state

        shell.device_service.refresh_state.side_effect = refresh_state

        with patch("zd_app.ui.app_shell.time.time", return_value=10.0):
            shell._tick()

        shell.device_service.log_i18n_event.assert_called_once_with(
            "log.controller.disconnected"
        )
        shell.rebuild_current_screen.assert_not_called()

        shell._drain_deferred_ui_calls()
        shell.rebuild_current_screen.assert_called_once_with()

        shell.device_service.log_i18n_event.reset_mock()
        shell.rebuild_current_screen.reset_mock()
        shell._last_presence_poll = 0.0
        shell._last_tick = 13.0
        with patch("zd_app.ui.app_shell.time.time", return_value=13.0):
            shell._tick()

        shell.device_service.log_i18n_event.assert_not_called()
        shell.rebuild_current_screen.assert_not_called()

    def test_tick_fast_disconnect_force_probe_runs_once_for_slot_drop(self) -> None:
        shell = _make_shell(MagicMock())
        shell._defer_ui_armed = True
        shell.device_service.state = DeviceState(
            connection_state="connected",
            device_class="zd_ultimate_legend",
            stable_identifier="USB\\VID_413D&PID_2104\\ABC123",
            xinput_slot=0,
        )
        shell._last_connection_state = "connected"
        shell._last_tick = 10.0

        def refresh_state(*, background: bool = False, force_probe: bool = False, allow_probe: bool = True):
            if force_probe:
                shell.device_service.state.connection_state = "connected"
                shell.device_service.state.device_class = "zd_ultimate_legend"
                shell.device_service.state.xinput_slot = None
                return shell.device_service.state
            self.assertTrue(background)
            self.assertFalse(allow_probe)
            shell.device_service.state.connection_state = "connected"
            shell.device_service.state.device_class = "zd_ultimate_legend"
            shell.device_service.state.xinput_slot = None
            return shell.device_service.state

        shell.device_service.refresh_state.side_effect = refresh_state

        with patch("zd_app.ui.app_shell.time.time", return_value=10.0):
            shell._tick()
        shell._last_presence_poll = 0.0
        shell._last_tick = 13.0
        with patch("zd_app.ui.app_shell.time.time", return_value=13.0):
            shell._tick()

        force_probe_calls = [
            call
            for call in shell.device_service.refresh_state.call_args_list
            if call.kwargs.get("force_probe") is True
        ]
        self.assertEqual(len(force_probe_calls), 1)
        self.assertEqual(shell._last_connection_state, "connected")

class ReadThatFellShortTests(_NoWaitTestCase):
    """What the line next to Apply, the menu and the reports say once a read falls short."""

    def setUp(self) -> None:
        super().setUp()
        self.controller = _Controller(_whole_snapshot())
        self.store = MagicMock()
        self.store.find.return_value = None
        self.shell = _connected_shell(self.controller, self.store)
        self.shell._show_apply_failure_modal = MagicMock()
        self.service = self.shell.device_service

    def _read(self, answer=None, *, skipped: int = 0, asked_for: bool = True) -> str:
        # Everything is asked for once more after a timeout.
        self.controller.reads = [] if answer is None else [answer, answer]
        self.controller.last_read_skipped_fields = skipped
        self.shell.refresh_from_controller(asked_for=asked_for)
        self.controller.reads = []
        return self.shell._last_result_text()

    def _apply_vibration(self, *, how=WriteOutcome.OK) -> None:
        """Send another vibration than the controller has."""

        now = self.controller.held.vibration
        self.controller.goes["vibration"] = how
        _apply(self.shell, vibration=replace(now, left_grip_strength=now.left_grip_strength + 1))

    def test_the_line_says_so_until_everything_is_read(self) -> None:
        ready = i18n.t("bar.as_read", number=1)
        self.assertEqual(self._read(), "")
        self.assertEqual(self.shell.note(), (ready, False))
        for answer, skipped, says in (
            (TimeoutError("no answer"), 0, i18n.t("apply.read.not_responding")),
            (OSError("it broke"), 0, "it broke"),
            (empty_snapshot(), 0, i18n.t("apply.read.nothing_read")),
            (empty_snapshot(polling_rate=PollingRate.HZ_8000), 0, "Read failed for:"),
            (None, 2, i18n.t("apply.read.partial_budget", count=2)),
        ):
            with self.subTest(says):
                text = self._read(answer, skipped=skipped)
                self.assertIn(says, text)
                self.assertNotIn("\n", text)
                self.assertEqual(self.shell.note(), (text, True))
                self._read()
                self.assertEqual(self.shell.note(), (ready, False))

    def test_what_a_read_missed_is_named(self) -> None:
        text = self._read(_whole_snapshot(vibration=None, trigger_right=None, button_bindings={}))
        names = "Vibration, Right trigger, Button bindings"
        self.assertEqual(text, i18n.t("apply.read.missing_fields", fields=names))
        self.assertIn(names, _newest(self.shell))

    def test_an_earlier_result_comes_back_and_a_newer_one_wins(self) -> None:
        for record in (
            lambda text: self.service.record_apply_result(False, text),
            lambda text: self.shell._record_local_result(False, text),
        ):
            with self.subTest(record=record):
                record("the earlier result")
                self.assertEqual(
                    self._read(TimeoutError("no answer")), i18n.t("apply.read.not_responding")
                )
                self.assertEqual(self._read(), "the earlier result")
                self._read(TimeoutError("no answer"))
                record("the newer result")
                self.assertEqual(self.shell._last_result_text(), "the newer result")

    def test_unplugging_takes_it_down(self) -> None:
        self._read(TimeoutError("no answer"))
        self.shell._invalidate_cached_controller_settings()
        self.assertEqual(self.shell._last_result_text(), "")

    def test_it_is_translated_again_with_the_rest(self) -> None:
        self._read(TimeoutError("no answer"))
        i18n.set_locale("ko")
        self.assertEqual(
            self.shell._last_result_text(), i18n.t("apply.read.not_responding")
        )

    def test_an_apply_that_worked_does_not_hide_the_read_after_it_that_failed(self) -> None:
        self._read()
        self.assertEqual(self.service.state.sync_status, "Ready")
        self.controller.reads = [TimeoutError("no answer")] * 2

        self._apply_vibration()

        state = self.service.state
        self.assertEqual(state.last_write_result, "worked")
        self.assertTrue(state.settings_read_failed)
        self.assertEqual(state.data_freshness, "stale")
        self.assertEqual(state.sync_status, "Read Failed")
        self.assertNotIn("Settings Read", diagnostics.health_summary_text(state))
        self.assertIn("Changes sent", self.shell.note()[0])
        self.assertIn(i18n.t("apply.read.not_responding"), self.shell.note()[0])

    def test_an_apply_says_when_its_own_read_left_something_out(self) -> None:
        for how in (WriteOutcome.OK, WriteOutcome.WRITE_FAILED):
            with self.subTest(how):
                self._read()
                self.controller.reads = [_whole_snapshot(deadzones=None)]
                self._apply_vibration(how=how)
                text = self.shell._last_result_text()
                self.assertTrue(
                    text.startswith(render_log_message(self.service.last_apply_result)), text
                )
                self.assertIn("Read failed for:", text)

                self._apply_vibration(how=how)
                self.assertEqual(
                    self.shell._last_result_text(),
                    render_log_message(self.service.last_apply_result),
                )

    def test_a_read_nobody_asked_for_keeps_a_write_that_went_wrong(self) -> None:
        partly = i18n.t("apply.read.partial_budget", count=2)
        for confirmed, status in ((True, "Apply Failed"), (False, "Apply Unclear"), (None, "Apply Unclear")):
            with self.subTest(confirmed=confirmed):
                self.service.record_apply_result(False, "it went wrong", confirmed=confirmed)
                self.assertEqual(
                    self._read(skipped=2, asked_for=False), f"it went wrong {partly}"
                )
                self.assertEqual(self.service.state.sync_status, status)
                self.assertEqual(self._read(asked_for=False), "it went wrong")
                self.assertEqual(self.service.state.sync_status, status)
                self.assertEqual(
                    self._read(TimeoutError("no answer"), asked_for=False),
                    f"it went wrong {i18n.t('apply.read.not_responding')}",
                )
                self.assertEqual(self.service.state.sync_status, status)
                self.assertTrue(self.service.state.settings_read_failed)

                self.assertEqual(self._read(skipped=2), partly)
                self.assertEqual(self.service.state.sync_status, "Ready")

    def test_a_retry_is_not_hidden_by_its_own_read(self) -> None:
        partly = i18n.t("apply.read.partial_budget", count=2)
        for how, result, says in (
            (WriteOutcome.WRITE_FAILED, "failed", "Retried failed settings"),
            (WriteOutcome.OK, "worked", "Retried 1 failed settings"),
        ):
            for skipped in (2, 0):
                with self.subTest(how=how, skipped=skipped):
                    self._read()
                    self._apply_vibration(how=WriteOutcome.WRITE_FAILED)
                    self.controller.goes["vibration"] = how
                    self.controller.last_read_skipped_fields = skipped
                    self.shell._retry_failed_settings()
                    self.assertEqual(self.service.state.last_write_result, result)
                    if result == "failed":
                        self.assertEqual(self.service.state.sync_status, "Apply Failed")
                    retried = render_log_message(self.service.last_apply_result)
                    self.assertIn(says, retried)
                    self.assertEqual(
                        self.shell._last_result_text(),
                        f"{retried} {partly}" if skipped else retried,
                    )

    def test_an_import_read_back_later_still_says_what_went_wrong(self) -> None:
        self.service.record_apply_result(False, "the import fell short")
        self.shell.request_settings_service_hydration()
        self.shell._tick_settings_service_tasks(0.0)
        self.assertEqual(self.controller.events, [("read", "everything")])
        self.assertEqual(self.service.state.sync_status, "Apply Failed")
        self.assertEqual(self.shell._last_result_text(), "the import fell short")

    def _hear_about_the_controller(self) -> None:
        state = self.service.state
        for field in ("firmware", "battery", "active_profile"):
            state.summary_sources[field] = "protocol"
            self.service._mark_summary_field_refreshed_this_connection(field)
        state.firmware_version, state.battery_level = "1.24", "High"
        state.active_onboard_profile = 2
        self.assertEqual((self.shell.firmware, self.shell.profile_in_use), ("1.24", 2))

    def _assert_from_before(self) -> None:
        state = self.service.state
        self.assertEqual((self.shell.firmware, self.shell.profile_in_use), (None, None))
        self.assertEqual(state.battery_level, "Unknown")
        self.assertIsNone(state.last_read_time)
        self.assertEqual(state.data_freshness, "stale")

    def test_a_reconnect_too_quick_to_see_makes_it_all_last_read(self) -> None:
        self._read()
        _change(self.shell, step_size=7)
        self._hear_about_the_controller()
        self.controller.connection_requires_readmission = True

        self.shell._last_presence_poll = time.time()
        self.shell._request_presence_rebuild = MagicMock()
        self.shell._tick()
        self._assert_from_before()
        # Nothing of it can be shown, sent or saved as the current settings.
        self.assertIsNone(self.shell.draft)
        self.assertIsNone(self.shell.glance(1))
        self.assertIsNone(self.shell.last_controller_snapshot)
        self.assertIsNone(self.shell.last_snapshot_ts)
        self.assertIsNone(self.shell.last_snapshot_identity)
        self.shell._request_presence_rebuild.assert_called_once_with()
        self.shell.save_draft_as("Old")
        self.store.save.assert_not_called()
        self.store.save_new.assert_not_called()
        self.controller.events.clear()
        self.shell.apply_changes()
        self.assertEqual(self.controller.events, [])

        # Once: what is read from here on belongs to the connection there is.
        self._hear_about_the_controller()
        self.shell._note_a_lost_connection()
        self.assertEqual(self.shell.profile_in_use, 2)
        # It's the same controller, so what wasn't applied yet is still there.
        self._read()
        self.assertEqual(self.shell.draft.get("step_size"), 7)

    def test_that_reconnect_keeps_what_went_wrong_before_it(self) -> None:
        self.service.record_apply_result(False, "it went wrong")
        both = self._read(TimeoutError("no answer"), asked_for=False)
        hint = self.shell.last_snapshot_status
        self.controller.connection_requires_readmission = True
        self.shell._note_a_lost_connection()
        self.assertEqual(self.shell._last_result_text(), both)
        self.assertEqual(self.shell.last_snapshot_status, hint)
        self.assertEqual(self.service.state.sync_status, "Apply Failed")

        self.shell._note_a_lost_connection()  # Still noted, so nothing happens again.
        self.controller.connection_requires_readmission = False
        self.shell._note_a_lost_connection()
        self._read()
        self.controller.connection_requires_readmission = True
        self.shell._note_a_lost_connection()
        self.assertEqual(self.shell.last_snapshot_status, "")  # Not "Controller read."

    def test_a_second_loss_while_connecting_again_is_noted_too(self) -> None:
        def connect() -> None:
            self.controller.connection_requires_readmission = False

        def lost_again_after_the_read():
            self.controller.connection_requires_readmission = True
            return _whole_snapshot()

        self.controller.stop.side_effect = connect
        self.controller.let_go_of_another_controller.side_effect = connect
        self.controller.get_all_settings = lost_again_after_the_read

        def start_again() -> None:
            self.shell._restart_settings_service_for_current_presence()
            self.shell._tick_settings_service_tasks(0.0)

        def restart_waiting_for_a_job() -> None:
            self.shell._needs_service_restart = True
            self.shell._tick_settings_service_tasks(0.0)

        def attached_late() -> None:
            self.shell._last_connection_state = "connected"
            self.shell._check_presence_before_hydration = True
            with patch.object(self.service, "refresh_state"):
                self.shell._tick_settings_service_tasks(0.0)

        for recover in (
            self.shell.read_current_connection, start_again, restart_waiting_for_a_job, attached_late
        ):
            with self.subTest(recover=recover):
                self.controller.connection_requires_readmission = True
                self.shell._note_a_lost_connection()
                lost = self.shell.connections_lost
                recover()
                self.assertIsNotNone(self.shell.draft)

                self.shell._note_a_lost_connection()
                self.shell._note_a_lost_connection()
                self.assertEqual(self.shell.connections_lost, lost + 1)
                self.assertIsNone(self.shell.draft)
                self.assertIsNone(self.shell.last_controller_snapshot)
                self.assertFalse(self.service.summary_field_refreshed_this_connection("firmware"))

    def test_what_an_apply_could_not_send_stays_open_when_it_ended_the_connection(self) -> None:
        failed = ApplyResult(total_attempted=1)
        self.shell._last_apply_result = failed
        self.controller.connection_requires_readmission = True
        with patch("zd_app.ui.app_shell.dpg") as gui:
            gui.does_item_exist.return_value = True
            self.shell._dpg_context_ready = True

            def closed() -> list[str]:
                return [call.args[0] for call in gui.delete_item.call_args_list]

            self.shell._note_a_lost_connection()
            self.assertIs(self.shell._last_apply_result, failed)
            # A question about what isn't there any more can't be answered.
            self.assertIn(APPLY_NO_RESTORE_POINT_MODAL, closed())
            self.assertIn(REPLACE_PROFILE_MODAL, closed())
            self.assertNotIn("apply_failure_modal", closed())

            # The next read can reach another controller, so its Retry goes first.
            self.shell.refresh_from_controller = MagicMock()
            self.shell.read_current_connection()
            self.assertIsNone(self.shell._last_apply_result)
            self.assertIn("apply_failure_modal", closed())

    def test_pressing_read_after_that_starts_over_even_if_it_fails(self) -> None:
        self._read()
        self._hear_about_the_controller()
        self.controller.connection_requires_readmission = True
        self.controller.reads = [TimeoutError("no answer")] * 2

        self.shell.read_current_connection()

        self._assert_from_before()
        self.assertEqual(self.service.state.sync_status, "Read Failed")
        self.assertTrue(self.service.state.settings_read_failed)

    def test_how_much_a_read_left_out_is_about_the_read_on_screen(self) -> None:
        self._read(skipped=5)
        self.assertEqual(self.shell.last_snapshot_skipped_fields, 5)
        self.shell._publish_restore_readback(
            _whole_snapshot(),
            self.shell._controller_presence_key(),
            self.shell._controller_presence_generation,
        )
        self.assertEqual(self.shell.last_snapshot_skipped_fields, 0)


class ReadingTests(_DpgContextTestCase):
    """One more try after a timeout, and what a read that failed leaves behind.

    The first read after a few writes timed out twice on a real controller (2026-06-10).
    """

    def _read(self, *reads, **about):
        """Reads once, and returns the shell, the controller and how long it waited."""

        controller = _Controller(_whole_snapshot())
        controller.reads = list(reads)
        for name, value in about.items():
            setattr(controller, name, value)
        shell = _connected_shell(controller)
        with patch("zd_app.ui.app_shell.time.sleep") as sleep:
            shell.refresh_from_controller()
        return shell, controller, [call.args[0] for call in sleep.call_args_list]

    def _assert_nothing_is_known(self, shell) -> None:
        self.assertIsNone(shell.draft)
        self.assertIsNone(shell.last_controller_snapshot)
        self.assertIsNone(shell.last_snapshot_ts)

    def test_a_timeout_is_tried_once_more(self) -> None:
        with self.assertLogs("zd_app.ui.app_shell", level="INFO") as logs:
            shell, controller, waited = self._read(TimeoutError("no answer"))
        self.assertEqual(controller.events, [("read", "everything")] * 2)
        self.assertEqual(waited, [READ_TIMEOUT_RETRY_SETTLE_S])
        self.assertTrue(any("retrying once" in line for line in logs.output))
        self.assertEqual(shell.draft.read, _whole_snapshot())
        self.assertIs(shell.last_controller_snapshot, controller.held)
        self.assertIsNotNone(shell.last_snapshot_ts)
        self.assertEqual(shell.last_snapshot_status, i18n.t("apply.read.success"))

    def test_a_second_timeout_is_the_end(self) -> None:
        # It must not raise: the first read comes before there's a window.
        shell, controller, waited = self._read(
            TimeoutError("no answer"), TimeoutError("still no answer")
        )
        self.assertEqual(controller.events, [("read", "everything")] * 2)
        self.assertEqual(waited, [READ_TIMEOUT_RETRY_SETTLE_S])
        self._assert_nothing_is_known(shell)
        silent = i18n.t("apply.read.not_responding")
        self.assertEqual(
            shell.last_snapshot_status, silent + "\n" + i18n.t("apply.read.check_firmware")
        )
        self.assertEqual(shell._last_result_text(), silent)
        # What exactly went wrong is in the log.
        self.assertIn("still no answer", _newest(shell))

    def test_it_is_not_tried_again_once_the_controller_takes_nothing(self) -> None:
        # That ends the connection, so another read could only find nothing.
        timeout = TimeoutError("no answer")
        blocked = ControllerNotAcceptingWritesError("HID write timed out")
        for reads in ([blocked], [timeout, blocked]):
            with self.subTest(len(reads)):
                shell, controller, waited = self._read(*reads)
                self.assertEqual(len(controller.events), len(reads))
                self.assertEqual(len(waited), len(reads) - 1)
                self._assert_nothing_is_known(shell)
                # Not the firmware's fault.
                self.assertEqual(
                    shell.last_snapshot_status, i18n.t("apply.read.not_responding")
                )

    def test_a_blocked_write_is_not_blamed_on_the_firmware(self) -> None:
        # The same, when only the connection remembers it.
        shell, _controller, _waited = self._read(empty_controller_snapshot(), write_timed_out=True)
        self.assertEqual(shell.last_snapshot_status, i18n.t("apply.read.nothing_read"))

    def test_another_error_is_not_tried_again(self) -> None:
        for error in (SettingsServiceError("it broke"), OSError("handle yanked")):
            with self.subTest(type(error).__name__):
                shell, controller, waited = self._read(error)
                self.assertEqual((len(controller.events), waited), (1, []))
                self._assert_nothing_is_known(shell)
                self.assertEqual(
                    shell.last_snapshot_status, i18n.t("apply.read.failed", reason=error)
                )
                self.assertIn(str(error), _newest(shell))

    def test_a_read_that_found_nothing_has_failed(self) -> None:
        for skipped in (0, 27):  # Without any, nothing was even asked.
            with self.subTest(skipped=skipped):
                shell, _controller, _waited = self._read(
                    empty_controller_snapshot(), last_read_skipped_fields=skipped
                )
                self.assertEqual(
                    shell.last_snapshot_status,
                    i18n.t("apply.read.nothing_read") + "\n" + i18n.t("apply.read.check_firmware"),
                )
                self._assert_nothing_is_known(shell)

    def test_what_was_read_before_a_failed_read_or_a_restore_is_not_offered_any_more(self) -> None:
        def read_nothing(shell) -> None:
            shell.settings_service.reads = [empty_controller_snapshot()]
            shell.refresh_from_controller()

        for retire in (read_nothing, AppShell._prepare_controller_snapshot_for_restore):
            with self.subTest(retire.__name__):
                shell, controller, _waited = self._read()
                _change(shell, step_size=7)
                retire(shell)
                self._assert_nothing_is_known(shell)
                controller.events.clear()
                shell.save_draft_as("Stale")
                shell.apply_changes()
                shell.wrapper_profile_store.save_new.assert_not_called()
                self.assertEqual(controller.events, [])
                # What was changed is still there once it can be read again.
                self.assertIn(i18n.t("status.config.slot", slot=1), shell.note()[0])
                shell.refresh_from_controller()
                self.assertEqual(shell.draft.get("step_size"), 7)

    def test_without_a_settings_service_it_waits(self) -> None:
        shell = _make_shell(None)
        shell.refresh_from_controller()
        self.assertEqual(shell.last_snapshot_status, "Waiting for controller...")
        shell.device_service.log_i18n_event.assert_called_with("log.read.waiting")

    def test_the_controller_gets_time_to_settle_after_it_was_sent_something(self) -> None:
        controller = _Controller(_other_snapshot())
        controller.goes["polling_rate"] = [WriteOutcome.WRITE_FAILED, WriteOutcome.OK]
        shell = _shell_on(controller)
        shell._show_apply_failure_modal = MagicMock()
        with patch(
            "zd_app.ui.app_shell.time.sleep",
            side_effect=lambda seconds: controller.events.append(("wait", seconds)),
        ):
            _apply(shell, polling_rate=PollingRate.HZ_8000)
            by_apply = list(controller.events)
            controller.events.clear()
            shell._retry_failed_settings()
        for events in (by_apply, controller.events):
            self.assertEqual(
                events[:3],
                [
                    ("sent", "polling_rate"), ("wait", POST_APPLY_READ_SETTLE_S),
                    ("read", "polling_rate"),
                ],
            )
            # Then everything for the page, after what was sent was read back.
            self.assertEqual(events[-1], ("read", "everything"))
            self.assertEqual({kind for kind, _what in events[2:]}, {"read"})


class StartupWindowedViewportTests(_DpgContextTestCase):
    """The 2026-06-21 maximize-on-startup rule was reversed on 2026-07-02.

    The app now launches as a standard window at the suite-budgeted 1480x1040
    size with non-collapsing minimums, best-effort centered on the primary
    display. Users can maximize manually when they want the wide rail layout.
    """

    def setUp(self) -> None:
        i18n.set_locale("en")

    def tearDown(self) -> None:
        i18n.set_locale("en")

    @contextmanager
    def _startup(self, shell):
        """Patches what ``run()`` shows, and gives the fake Dear PyGui."""

        fake_dpg = MagicMock()
        with patch("zd_app.ui.app_shell.dpg", fake_dpg), \
                patch("zd_app.ui.app_shell._primary_display_size", return_value=(2560, 1440)), \
                patch("zd_app.ui.app_shell.install_dearpygui_i18n"), \
                patch("zd_app.ui.app_shell.register_fonts"), \
                patch("zd_app.ui.app_shell.bind_default_font"), \
                patch.object(shell, "_setup_theme"), \
                patch.object(shell, "_build_ui"), \
                patch.object(shell, "_bind_viewport_resize_callback"), \
                patch.object(shell, "_set_window_title"), \
                patch.object(
                    shell,
                    "_show_first_run_acknowledgment_modal_if_needed",
                    return_value=True,
                ), \
                patch.object(shell, "_emit_session_start_event"):
            yield fake_dpg

    def test_run_opens_windowed_viewport_without_maximize(self) -> None:
        shell = _make_shell()
        # Skip the render loop entirely — we only care about the
        # create -> setup -> show startup sequence.
        with self._startup(shell) as fake_dpg:
            fake_dpg.is_dearpygui_running.return_value = False
            shell.run()

        # Standard windowed startup: no automatic maximize.
        fake_dpg.maximize_viewport.assert_not_called()

        # Launch size stays at the suite-budgeted window and the layout can't
        # collapse below a workable minimum.
        _, kwargs = fake_dpg.create_viewport.call_args
        self.assertEqual(kwargs.get("width"), 1480)
        self.assertEqual(kwargs.get("height"), 1040)
        self.assertEqual(kwargs.get("min_width"), 1180)
        self.assertEqual(kwargs.get("min_height"), 760)
        self.assertEqual(kwargs.get("x_pos"), 540)
        self.assertEqual(kwargs.get("y_pos"), 200)

        names = [call[0] for call in fake_dpg.method_calls]
        self.assertIn("show_viewport", names)
        self.assertNotIn("maximize_viewport", names)

    def test_a_connection_from_before_the_window_is_checked_first(self) -> None:
        shell = _make_shell()
        shell.settings_service = service = MagicMock()
        order: list = []
        service.let_go_of_another_controller.side_effect = lambda: order.append("checked")
        with self._startup(shell) as fake_dpg, patch.object(
            shell.device_service, "refresh_state", side_effect=lambda **_k: order.append("found")
        ), patch.object(
            shell, "refresh_from_controller", side_effect=lambda: order.append("read")
        ):
            fake_dpg.is_dearpygui_running.return_value = False
            shell.run()
        self.assertEqual(order, ["found", "checked", "read"])

    def test_after_the_last_frame_nothing_changes_the_screen(self) -> None:
        shell = _make_shell()
        late = MagicMock()
        with self._startup(shell) as fake_dpg, patch.object(
            shell, "_release_modal_swap_slot", side_effect=lambda: shell._defer_ui_call(late)
        ):
            fake_dpg.is_dearpygui_running.return_value = False
            shell.run()
        late.assert_not_called()

    def test_clicks_run_right_after_their_frame_on_the_window_thread(self) -> None:
        shell = _make_shell()
        order: list = []
        here = threading.get_ident()

        def click(sender, value, *, name="click"):
            order.append((name, sender, value, threading.get_ident() == here))

        def broken():
            raise RuntimeError("no")

        with self._startup(shell) as fake_dpg, patch.object(
            shell, "_tick", side_effect=lambda: order.append("tick")
        ), self.assertLogs("zd_app.ui.app_shell", level="ERROR"):
            fake_dpg.is_dearpygui_running.side_effect = [True, True, False]
            fake_dpg.render_dearpygui_frame.side_effect = lambda: order.append("frame")
            fake_dpg.get_callback_queue.side_effect = [
                [(None, 1, 2, 3), (broken, 1, 2, 3), (click, "slider", 5, None)], None,
            ]
            shell.run()
        self.assertEqual(
            order, ["tick", "frame", ("click", "slider", 5, True), "tick", "frame"]
        )
        self.assertEqual(fake_dpg.get_callback_queue.call_count, 2)
        # Without this, Dear PyGui calls them itself, on another thread.
        names = [call[0] for call in fake_dpg.method_calls]
        fake_dpg.configure_app.assert_called_once_with(manual_callback_management=True)
        self.assertLess(names.index("configure_app"), names.index("setup_dearpygui"))

    def test_a_real_window_leaves_its_callbacks_to_the_window_thread(self) -> None:
        # In a process of its own: a second real window can crash Dear PyGui.
        result = subprocess.run(
            [sys.executable, "-m", "unittest", "tests.isolated_clicks_on_window_thread"],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_callbacks_get_what_dear_pygui_would_pass(self) -> None:
        shell = _make_shell()
        seen = []
        side = "left"
        callbacks = [
            lambda: seen.append(()),
            lambda *args: seen.append(args),
            lambda _s, value: seen.append((_s, value)),
            lambda _s=None, _v=None, _u=None, *, chosen=side: seen.append((_s, _v, _u, chosen)),
            shell._last_result_text,
        ]
        with patch("zd_app.ui.app_shell.dpg.get_callback_queue") as queue, patch(
            "zd_app.ui.app_shell.logger.exception"
        ) as failed:
            queue.return_value = [(callback, "tag", 5, "mine") for callback in callbacks]
            shell._run_clicks()
        failed.assert_not_called()
        self.assertEqual(seen, [(), (), ("tag", 5), ("tag", 5, "mine", "left")])

    def test_windowed_viewport_sizes_down_and_clamps_position_on_small_display(self) -> None:
        with patch("zd_app.ui.app_shell._primary_display_size", return_value=(1366, 768)):
            kwargs = _windowed_viewport_kwargs()

        self.assertEqual(kwargs["width"], 1366)
        self.assertEqual(kwargs["height"], 768)
        self.assertEqual(kwargs["min_width"], 1180)
        self.assertEqual(kwargs["min_height"], 760)
        self.assertEqual(kwargs["x_pos"], 0)
        self.assertEqual(kwargs["y_pos"], 0)


class GeometryLoggingTests(unittest.TestCase):
    """The permanent geometry diagnostic (PART C, 2026-06-21).

    AppShell logs one ``geometry: ...`` line at INFO after the startup maximize,
    on each screen rebuild, and (debounced) on resize, so a post-smoke read of
    zd_wrapper.log recovers the operator's REAL maximized client height + each
    screen's real root y_scroll_max — values the headless overflow probe can't
    see. The read is deferred a few frames (via the render-loop ``_tick`` drain)
    so layout has settled before it is measured.
    """

    def setUp(self) -> None:
        i18n.set_locale("en")

    def test_geometry_log_request_defers_until_countdown_elapses(self) -> None:
        shell = _make_shell()
        with patch.object(shell, "_log_geometry") as mock_log:
            shell._request_geometry_log("startup")
            # The settle countdown must elapse before anything is emitted, so a
            # newly-built (un-laid-out) screen is never measured.
            for _ in range(_GEOMETRY_LOG_SETTLE_FRAMES):
                shell._drain_geometry_log()
            mock_log.assert_not_called()
            shell._drain_geometry_log()
            mock_log.assert_called_once_with("startup")
            # Slot cleared — no repeat emit on subsequent frames.
            shell._drain_geometry_log()
            mock_log.assert_called_once_with("startup")

    def test_geometry_log_repeated_request_resets_countdown_debounce(self) -> None:
        # A continuous resize drag fires many requests; each resets the
        # countdown so no emit lands mid-drag — only the settled size logs.
        shell = _make_shell()
        with patch.object(shell, "_log_geometry") as mock_log:
            shell._request_geometry_log("resize")
            shell._drain_geometry_log()  # countdown advances one frame
            shell._request_geometry_log("resize")  # drag continues -> reset
            for _ in range(_GEOMETRY_LOG_SETTLE_FRAMES):
                shell._drain_geometry_log()
            mock_log.assert_not_called()
            shell._drain_geometry_log()
            mock_log.assert_called_once_with("resize")

    def test_log_geometry_emits_required_fields_at_info(self) -> None:
        import dearpygui.dearpygui as dpg

        shell = _make_shell()
        shell.current_screen = "sticks"
        dpg.create_context()
        try:
            with dpg.window():
                with dpg.child_window(
                    tag="content_region", height=400, no_scrollbar=True
                ):
                    # content_region's first child is the screen root — the real
                    # scroll surface the diagnostic reports on.
                    with dpg.child_window(autosize_y=True):
                        dpg.add_text("geometry probe row")
            shell._dpg_context_ready = True
            with self.assertLogs("zd_app.ui.app_shell", level="INFO") as captured:
                shell._log_geometry("startup")
        finally:
            dpg.destroy_context()

        line = "\n".join(captured.output)
        self.assertIn("geometry: screen=sticks", line)
        for token in (
            "viewport_client=(",
            "content_region_clip_h=",
            "root_rect_h=",
            "root_y_scroll_max=",
            "trigger=startup",
        ):
            with self.subTest(token=token):
                self.assertIn(token, line)

    def test_log_geometry_noops_without_content_region(self) -> None:
        # Guarded: before the UI exists (or after teardown) the diagnostic must
        # neither raise nor emit.
        import dearpygui.dearpygui as dpg

        shell = _make_shell()
        shell._dpg_context_ready = True
        dpg.create_context()
        try:
            with self.assertNoLogs("zd_app.ui.app_shell", level="INFO"):
                shell._log_geometry("startup")  # no content_region built
        finally:
            dpg.destroy_context()
