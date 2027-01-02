"""What was changed on the pages, from Apply to the result."""

from __future__ import annotations

import tempfile
import threading
import unittest
from dataclasses import fields, replace
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import dearpygui.dearpygui as dpg

from tests.r2_shell_test_helpers import empty_snapshot, make_shell
from tests.test_controller_profiles import PATH, FakeController
from zd_app import i18n
from zd_app.models import WrapperProfile
from zd_app.services import restore_point_service
from zd_app.services.device_service import DeviceService
from zd_app.services.restore_point_service import CaptureSource, RestorePointService
from zd_app.services.settings_service import (
    AxisInversion,
    BackPaddleBinding,
    ButtonMapping,
    ButtonSlot,
    ControllerButtonTarget,
    ControllerSnapshot,
    LightingMode,
    LightingSettings,
    LightingZone,
    MacroSlot,
    PaddleStep,
    PollingRate,
    RgbColor,
    SensitivityAnchor,
    StickDeadzones,
    StrandedReadTimeout,
    TriggerMode,
    TriggerSettings,
    TriggerVibrationMode,
    VibrationSettings,
    WriteOutcome,
)
from zd_app.services.write_verification import read_setting
from zd_app.storage.restore_point_store import RestorePointStore
from zd_app.ui import app_shell
from zd_app.ui.app_shell import _restore_point_covers
from zd_app.ui.curves import PRESETS_8POINT
from zd_app.ui.pages import frame
from zd_app.ui.verification_details import verification_field_label

ZD = "zd_ultimate_legend"
_SETTERS = {
    "polling_rate": ("set_polling_rate",),
    "step_size": ("set_step_size", "set_step_size_verified"),
    "vibration": ("set_vibration",),
    "deadzones": ("set_all_deadzones",),
    **{f"trigger_{side}": (f"set_{side}_trigger_settings",) for side in ("left", "right")},
    **{f"axis_inversion_{side}": (f"set_{side}_stick_inversion",) for side in ("left", "right")},
    **{
        f"sensitivity_{side}{points}": (f"set_{side}_stick_sensitivity_curve{points}",)
        for side in ("left", "right") for points in ("", "_8point")
    },
}
_SLOT_SETTERS = {
    "button_bindings": ("set_button_binding",),
    "back_paddle_bindings": ("set_back_paddle_binding",),
    "lighting_zones": ("set_zone_lighting", "set_zone_lighting_verified"),
}


class Controller:
    """Holds settings like a controller would, and lists what it was sent."""

    def __init__(self, held: ControllerSnapshot) -> None:
        self.held = held
        self.sent: list[tuple] = []
        self.setting_writes_begun = 0
        self.silent = False
        self.keeps_writes = True
        self.outcome = WriteOutcome.OK
        for field, names in _SETTERS.items():
            for name in names:
                setattr(self, name, lambda value, field=field: self._set(field, value))
        for field, names in _SLOT_SETTERS.items():
            for name in names:
                setattr(
                    self, name, lambda slot, value, field=field: self._set(field, value, slot)
                )

    def stop(self) -> None:
        """Nothing to close."""

    let_go_of_another_controller = stop

    def supports_8point_sensitivity(self) -> bool:
        return self.held.sensitivity_left_8point is not None

    def _get(self, field):
        if self.silent:
            raise TimeoutError("no reply")
        return getattr(self.held, field)

    def _set(self, field, value, slot=None):
        self.sent.append((field, value) if slot is None else (field, slot, value))
        self.setting_writes_begun += self.outcome is not WriteOutcome.NOT_SENT
        if self.keeps_writes and self.outcome is WriteOutcome.OK:
            if slot is not None:
                value = {**getattr(self.held, field), slot: value}
            self.held = replace(self.held, **{field: value})
        return SimpleNamespace(outcome=self.outcome, error_code=None)

    def get_all_settings(self):
        if self.silent:
            raise TimeoutError("no reply")
        return self.held

    def get_vibration(self):
        return self._get("vibration")

    def get_deadzones(self):
        return self._get("deadzones")

    def get_trigger_settings(self):
        return self._get("trigger_left"), self._get("trigger_right")

    def get_axis_inversion(self):
        return self._get("axis_inversion_left"), self._get("axis_inversion_right")

    def get_step_size(self):
        return self._get("step_size")

    def get_polling_rate(self):
        return self._get("polling_rate")

    def get_sensitivity_curves(self):
        return self._get("sensitivity_left"), self._get("sensitivity_right")

    def get_sensitivity_curve_8point(self, stick):
        return self._get(f"sensitivity_{('left', 'right')[stick]}_8point")

    def get_button_binding(self, slot):
        return self._get("button_bindings").get(slot)

    def get_zone_lighting(self, zone):
        return self._get("lighting_zones").get(zone)

    def get_back_paddle_binding(self, slot):
        return self._get("back_paddle_bindings").get(slot)

    def get_motion_settings(self):
        return self._get("motion_settings")


_LIGHT = LightingSettings(True, LightingMode.ALWAYS_ON, 50, RgbColor(1, 2, 3))
_TO_A, _TO_B = (
    ButtonMapping.controller_button(t) for t in (ControllerButtonTarget.A, ControllerButtonTarget.B)
)
_PRESSES_A, _PRESSES_B = (
    BackPaddleBinding(t) for t in (ControllerButtonTarget.A, ControllerButtonTarget.B)
)
_MACRO = BackPaddleBinding.from_steps(
    (PaddleStep(0x0F, 300, 600), PaddleStep(0x04, 20, 20, keyboard=True)), loop=True
)
_WEAK, _STRONG = (VibrationSettings(n, n, n, n, TriggerVibrationMode.NATIVE) for n in (11, 85))
_3_POINTS = tuple(SensitivityAnchor(n, n) for n in (0, 50, 100))
_BENT = (SensitivityAnchor(0, 0), SensitivityAnchor(40, 60), SensitivityAnchor(100, 100))


def start(**changed) -> ControllerSnapshot:
    """Everything a controller has. It gives its 8-point curves as three points, too."""

    linear = PRESETS_8POINT["Linear"]
    return empty_snapshot(**{
        "polling_rate": PollingRate.HZ_8000,
        "step_size": 146,
        "vibration": _WEAK,
        "deadzones": StickDeadzones(1, 2, 3, 4),
        "axis_inversion_left": AxisInversion(True, False),
        "axis_inversion_right": AxisInversion(False, True),
        "sensitivity_left": _3_POINTS,
        "sensitivity_right": _3_POINTS,
        "sensitivity_left_8point": linear,
        "sensitivity_right_8point": linear,
        "trigger_left": TriggerSettings(13, 77, TriggerMode.LONG),
        "trigger_right": TriggerSettings(14, 88, TriggerMode.SHORT),
        "lighting_zones": dict.fromkeys(LightingZone, _LIGHT),
        "button_bindings": dict.fromkeys(ButtonSlot, _TO_A),
        "back_paddle_bindings": dict.fromkeys(MacroSlot, _PRESSES_A),
        **changed,
    })


# Everything the pages can change: setting, slot, and what it becomes.
EDITS = (
    ("polling_rate", None, PollingRate.HZ_1000),
    ("step_size", None, 90),
    ("vibration", None, _STRONG),
    ("deadzones", None, StickDeadzones(21, 22, 23, 24)),
    ("axis_inversion_left", None, AxisInversion(False, True)),
    ("axis_inversion_right", None, AxisInversion(True, True)),
    ("sensitivity_left_8point", None, PRESETS_8POINT["Smooth"]),
    ("sensitivity_right_8point", None, PRESETS_8POINT["Smooth"]),
    ("trigger_left", None, TriggerSettings(31, 32, TriggerMode.SHORT)),
    ("trigger_right", None, TriggerSettings(41, 42, TriggerMode.LONG)),
    ("button_bindings", ButtonSlot.B, _TO_B),
    ("back_paddle_bindings", MacroSlot.LK, BackPaddleBinding(ControllerButtonTarget.B, 25, 300)),
    ("lighting_zones", LightingZone.LEFT_LIGHT, replace(_LIGHT, brightness_byte=77)),
    ("sensitivity_left", None, _BENT),
    ("sensitivity_right", None, _BENT),
)


class WindowCase(unittest.TestCase):
    """The real window's parts around a controller that isn't there.

    Jobs wait in ``jobs`` until :meth:`run_jobs`, as they would on the worker.
    """

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        dpg.create_context()
        cls.addClassCleanup(dpg.destroy_context)

    def setUp(self) -> None:
        i18n.set_locale("en")
        quiet = patch.object(app_shell.time, "sleep")
        quiet.start()
        self.addCleanup(quiet.stop)

    def open_app(self, service, **given) -> None:
        self.shell = shell = make_shell(settings_service=service, **given)
        self.device = shell.device_service = DeviceService(clock=lambda: 0.0)
        self.device.official_app_summary_service = MagicMock()
        self.device.official_app_summary_service.read_summary.return_value = None
        self.jobs: list = []
        shell._hid_executor = lambda job, deliver: self.jobs.append((job, deliver))
        shell._dpg_context_ready = True
        self.addCleanup(self._close_windows)
        with dpg.window(tag="main_window"):
            dpg.add_child_window(tag="content_region")
            frame.build_bar(shell)
        self.plug("zd-unit-a")
        shell.switch_screen("sticks")

    @staticmethod
    def _close_windows() -> None:
        for window in dpg.get_windows():
            dpg.delete_item(window)

    # -- what happens around the app -----------------------------------------

    def plug(self, unit: str | None, kind: str = ZD, *, noticed: bool = True) -> None:
        """Connect this one, or none. ``noticed`` is whether the app's poll saw it yet."""

        state = self.device.state
        state.connection_state = "connected" if unit else "no_device"
        state.device_class = kind if unit else "none"
        state.stable_identifier = unit or "unknown"
        if noticed:
            self.shell._handle_presence_change()

    # -- what's clicked ------------------------------------------------------

    def read(self) -> None:
        self.shell.refresh_from_controller(asked_for=True)
        self.run_jobs()
        self.assertIsNotNone(self.shell.draft)

    def run_job(self, before_the_result=lambda: None) -> None:
        job, deliver = self.jobs.pop(0)
        result = self.shell._call_hid_job(job)
        before_the_result()
        deliver(result)
        self.shell._drain_hid_job_completions()

    def run_jobs(self) -> None:
        while self.jobs:
            self.run_job()

    def put(self, value, field="vibration", slot=None) -> None:
        self.shell.draft.put(field, value, slot)

    def apply(self) -> None:
        dpg.get_item_callback(frame.APPLY_TAG)(0, None, dpg.get_item_user_data(frame.APPLY_TAG))

    def asked(self) -> str | None:
        """The title of the question before sending, if it's open."""

        question = app_shell.APPLY_NO_RESTORE_POINT_MODAL
        return dpg.get_item_label(question) if dpg.does_item_exist(question) else None

    def question_text(self) -> str:
        children = dpg.get_item_children(app_shell.APPLY_NO_RESTORE_POINT_MODAL, 1)
        return dpg.get_value(children[0])

    def answer(self, yes: bool) -> None:
        dpg.get_item_callback(
            app_shell.APPLY_NO_RESTORE_POINT_CONTINUE_BUTTON if yes
            else app_shell.APPLY_NO_RESTORE_POINT_CANCEL_BUTTON
        )()
        self.assertIsNone(self.asked())

    # -- what came of it -----------------------------------------------------

    def said(self) -> str:
        return self.shell._last_result_text()

    def changes(self) -> list:
        return [tuple(change) for change in self.shell.draft.changes()]

    def _still_busy(self) -> str | None:
        """What it says it's doing, if it says so."""

        key = getattr(self.shell._apply_status_message, "key", "")
        return key if key in ("apply.changes.saving", "apply.changes.sending") else None


class AppCase(WindowCase):
    """With a controller that holds what it was sent."""

    def setUp(self) -> None:
        super().setUp()
        self.controller = Controller(start())
        self.open_app(self.controller)
        self.capture = self.shell.restore_point_service.capture
        self.capture.side_effect = self.save
        self.read()
        self.capture.reset_mock()  # The first read saves one, too.

    def save(self, *_args, **_kwargs):
        """A restore point with everything the controller has right now."""

        return SimpleNamespace(id="rp", title="rp", snapshot=self.controller.held)

    def change_elsewhere(self, **changed) -> None:
        self.controller.held = replace(self.controller.held, **changed)

    def assert_nothing_sent(self, said: str | None = None) -> None:
        """Nor is anything on its way, or recorded as a write."""

        self.assertEqual((self.controller.sent, self.jobs), ([], []))
        self.assertIsNone(self.device.state.last_apply_time)
        self.assertIsNone(self.shell._last_apply_result)
        self.assertIsNone(self._still_busy())
        if said is not None:
            self.assertEqual(self.said(), i18n.t(said))


class SendingTests(AppCase):
    def test_nothing_covers_the_window_after_the_first_read(self) -> None:
        windows = [w for w in dpg.get_windows() if "mvWindowAppItem" in dpg.get_item_type(w)]
        self.assertEqual([dpg.get_item_alias(w) for w in windows], ["main_window"])

    def test_only_what_was_changed_is_sent_and_then_shown_as_read_back(self) -> None:
        self.assertEqual(
            {field for field, _slot, _value in EDITS},
            {field.name for field in fields(ControllerSnapshot)} - {"motion_settings"},
        )
        for field, slot, value in EDITS:
            with self.subTest(field):
                # A controller has one kind of curve.
                older = field in ("sensitivity_left", "sensitivity_right")
                self.controller.held = start(**(
                    {"sensitivity_left_8point": None, "sensitivity_right_8point": None}
                    if older else {}
                ))
                self.read()
                self.controller.sent.clear()
                self.put(value, field, slot)
                self.apply()
                self.run_jobs()
                self.assertEqual(
                    self.controller.sent,
                    [(field, value) if slot is None else (field, slot, value)],
                )
                self.assertEqual(self.changes(), [])
                self.assertEqual(self.shell.draft.was(field, slot), value)
                self.assertEqual(self.shell.last_controller_snapshot, self.controller.held)
                self.assertEqual(self.device.state.last_write_result, "worked")
                self.assertIn(i18n.t("apply.result.readback_all_verified"), self.said())
                self.assertIn("(Profile 1)", self.said())

    def test_several_go_out_together_with_one_restore_point(self) -> None:
        self.put(_STRONG)
        self.put(90, "step_size")
        self.put(_TO_B, "button_bindings", ButtonSlot.X)
        self.apply()
        self.run_jobs()
        self.assertCountEqual(
            self.controller.sent,
            [("vibration", _STRONG), ("step_size", 90), ("button_bindings", ButtonSlot.X, _TO_B)],
        )
        self.capture.assert_called_once()
        self.assertEqual(self.shell._last_apply_result.sent, 3)

    def test_the_restore_point_comes_before_anything_is_sent(self) -> None:
        order: list = []
        self.capture.side_effect = lambda *_a, **_k: order.append("save") or self.save()
        send, read = self.controller._set, self.controller.get_vibration
        self.controller._set = lambda *about: order.append("send") or send(*about)
        self.controller.get_vibration = lambda: order.append("read") or read()
        self.put(_STRONG)
        self.apply()
        self.assertEqual(order, [])  # Not on the window's thread.
        self.assertEqual(self._still_busy(), "apply.changes.saving")
        self.run_job()
        self.assertEqual(order, ["save"])
        self.assertEqual(self._still_busy(), "apply.changes.sending")
        self.run_job()
        self.assertEqual(order, ["save", "send", "read"])
        trigger = self.capture.call_args.args[0]
        self.assertEqual(trigger.type, "before_profile_apply")
        # What's read from a controller that came later isn't saved as this one's.
        still_this_one = self.capture.call_args.kwargs["presence_guard"]
        self.assertTrue(still_this_one())
        self.plug("zd-unit-b", noticed=False)
        self.assertFalse(still_this_one())

    def test_nothing_happens_without_changes_or_settings(self) -> None:
        self.apply()
        self.put(_STRONG)
        self.shell._profiles_read.clear()  # It wasn't read over this connection.
        self.apply()
        self.assert_nothing_sent()
        self.capture.assert_not_called()

    def test_what_is_there_already_is_not_sent(self) -> None:
        self.put(_STRONG)
        self.put(90, "step_size")
        self.change_elsewhere(vibration=_STRONG, step_size=90)
        self.apply()
        self.run_jobs()
        self.assert_nothing_sent()
        self.assertEqual(self.said(), i18n.t("apply.changes.there_already") + " (Profile 1)")
        self.assertEqual(self.changes(), [])

    def test_a_change_made_while_it_is_sent_waits_for_the_next_apply(self) -> None:
        self.put(_STRONG)
        self.apply()
        self.run_job()
        newer = replace(_STRONG, left_grip_strength=7)
        self.put(newer)
        self.put(90, "step_size")
        self.run_jobs()
        self.assertEqual(self.controller.sent, [("vibration", _STRONG)])
        self.assertCountEqual(self.changes(), [("step_size", None), ("vibration", None)])
        self.assertEqual(self.shell.draft.get("vibration"), newer)
        self.assertEqual(self.shell.draft.get("step_size"), 90)

    def test_setting_it_back_while_it_is_sent_is_a_change(self) -> None:
        self.put(_STRONG)
        self.apply()
        self.run_job()
        self.put(_WEAK)
        self.run_jobs()
        self.assertEqual(self.controller.held.vibration, _STRONG)
        self.assertEqual(self.shell.draft.get("vibration"), _WEAK)
        self.assertEqual(self.changes(), [("vibration", None)])

    def test_an_edit_made_while_the_restore_point_is_saved_waits_for_the_next_apply(self) -> None:
        # That takes seconds, and the pages stay open meanwhile.
        self.put(_STRONG)
        self.apply()
        self.put(90, "step_size")
        self.run_jobs()
        self.assertEqual(self.controller.sent, [("vibration", _STRONG)])
        self.assertEqual(self.changes(), [("step_size", None)])
        self.apply()
        self.run_jobs()
        self.assertEqual(self.controller.sent[1:], [("step_size", 90)])

    def test_what_is_not_wanted_any_more_by_then_is_not_sent(self) -> None:
        def load_a_profile() -> None:
            self.shell.wrapper_profile_store.load.return_value = WrapperProfile(
                name="Race", snapshot=start(step_size=90, polling_rate=PollingRate.HZ_1000)
            )
            self.shell.load_saved_profile("Race")

        def edit_it_again() -> None:
            self.put(replace(_STRONG, left_grip_strength=40))

        for meanwhile, left in (
            (load_a_profile, {"polling_rate", "step_size"}),
            (edit_it_again, {"vibration"}),
            (self.shell.discard_changes, set()),
        ):
            with self.subTest(meanwhile.__name__):
                self.shell.draft.discard()
                self.put(_STRONG)
                self.apply()
                meanwhile()
                self.run_jobs()
                self.assert_nothing_sent()
                self.assertEqual({field for field, _slot in self.changes()}, left)


class ChangedElsewhereTests(AppCase):
    """Another app changed something after the page was read."""

    def test_the_parts_it_changed_stay(self) -> None:
        for field, edit, theirs, both in (
            ("vibration", {"left_grip_strength": 55}, {"right_grip_strength": 92},
             replace(_WEAK, left_grip_strength=55, right_grip_strength=92)),
            ("deadzones", {"left_center": 9}, {"right_outer": 30}, StickDeadzones(9, 2, 3, 30)),
            ("trigger_left", {"range_min": 20}, {"mode": TriggerMode.SHORT},
             TriggerSettings(20, 77, TriggerMode.SHORT)),
            ("axis_inversion_left", {"y_inverted": True}, {"x_inverted": False},
             AxisInversion(False, True)),
        ):
            with self.subTest(field):
                self.controller.held = start()
                self.read()
                self.controller.sent.clear()
                was = getattr(self.controller.held, field)
                self.put(replace(was, **edit), field)
                self.change_elsewhere(**{field: replace(was, **theirs)})
                self.apply()
                self.run_jobs()
                self.assertEqual(self.controller.sent, [(field, both)])

    def test_other_settings_and_buttons_are_left_alone(self) -> None:
        self.put(_TO_B, "button_bindings", ButtonSlot.X)
        theirs = {**self.controller.held.button_bindings, ButtonSlot.Y: _TO_B}
        self.change_elsewhere(step_size=33, button_bindings=theirs)
        self.apply()
        self.run_jobs()
        self.assertEqual(self.controller.sent, [("button_bindings", ButtonSlot.X, _TO_B)])
        self.assertEqual(self.shell.draft.get("step_size"), 33)
        self.assertEqual(self.shell.draft.get("button_bindings", ButtonSlot.Y), _TO_B)

    def test_the_same_setting_is_only_replaced_by_a_second_apply(self) -> None:
        for field, slot, edit, theirs in (
            ("vibration", None, replace(_WEAK, left_grip_strength=55),
             replace(_WEAK, left_grip_strength=92)),
            ("step_size", None, 90, 33),
            ("sensitivity_left_8point", None, PRESETS_8POINT["Smooth"], tuple(
                replace(point, y=point.x // 2) for point in PRESETS_8POINT["Linear"][:-1]
            ) + PRESETS_8POINT["Linear"][-1:]),
            ("button_bindings", ButtonSlot.A, _TO_B,
             ButtonMapping.controller_button(ControllerButtonTarget.X)),
        ):
            with self.subTest(field):
                self.controller.held = start()
                self.shell.draft.discard()
                self.read()
                self.controller.sent.clear()
                self.put(edit, field, slot)
                held = theirs
                if slot is not None:
                    held = {**getattr(self.controller.held, field), slot: theirs}
                self.change_elsewhere(**{field: held})
                self.apply()
                self.run_jobs()
                self.assertEqual(self.controller.sent, [])
                self.assertIsNone(self.asked())
                name = field if slot is None else f"{field}[{slot.name}]"
                self.assertIn(i18n.t(
                    "apply.changes.elsewhere", names=verification_field_label(name)
                ), self.said())
                self.assertEqual(self.shell.draft.was(field, slot), theirs)
                self.assertEqual(self.shell.draft.get(field, slot), edit)
                self.apply()
                self.run_jobs()
                self.assertEqual(
                    self.controller.sent, [(field, edit) if slot is None else (field, slot, edit)]
                )

    def test_nothing_else_is_sent_either_until_then(self) -> None:
        self.put(_STRONG)
        self.put(90, "step_size")
        self.change_elsewhere(step_size=33)
        self.apply()
        self.run_jobs()
        self.assert_nothing_sent()
        self.assertIn(verification_field_label("step_size"), self.said())
        self.assertNotIn(verification_field_label("vibration"), self.said())
        self.apply()
        self.run_jobs()
        self.assertEqual(self.controller.sent, [("vibration", _STRONG), ("step_size", 90)])

    def test_a_macro_put_there_meanwhile_is_asked_about(self) -> None:
        self.put(_PRESSES_B, "back_paddle_bindings", MacroSlot.M1)
        self.change_elsewhere(
            back_paddle_bindings={**self.controller.held.back_paddle_bindings, MacroSlot.M1: _MACRO}
        )
        self.apply()
        self.run_jobs()
        self.assert_nothing_sent()
        self.assertEqual(self.asked(), i18n.t("apply.macros.title"))
        self.answer(False)
        self.assert_nothing_sent()
        self.assertEqual(self.shell.draft.was("back_paddle_bindings", MacroSlot.M1), _MACRO)


class AskingFirstTests(AppCase):
    NO_RESTORE_POINT = "apply.no_restore_point.title"
    REPLACES_A_MACRO = "apply.macros.title"

    def test_without_a_full_restore_point_nothing_is_sent_before_a_yes(self) -> None:
        saved = {
            "nothing": lambda *_a, **_k: None,
            "an error": OSError("disk full"),
            "not that setting": lambda *_a, **_k: SimpleNamespace(
                id="rp", title="rp", snapshot=replace(self.controller.held, vibration=None)
            ),
        }
        for what, side_effect in saved.items():
            for yes in (False, True):
                with self.subTest(what, yes=yes):
                    self.controller.held = start()
                    self.read()
                    self.controller.sent.clear()
                    self.device.forget_last_write()
                    self.shell._last_apply_result = None
                    self.capture.side_effect = side_effect
                    self.put(_STRONG)
                    self.apply()
                    with patch.object(app_shell.logger, "exception"):
                        self.run_jobs()
                    self.assert_nothing_sent()
                    self.assertEqual(self.asked(), i18n.t(self.NO_RESTORE_POINT))
                    self.assertIn("goes into the controller's Profile 1.", self.question_text())
                    self.answer(yes)
                    if not yes:
                        self.assert_nothing_sent()
                        self.assertEqual(self.changes(), [("vibration", None)])
                        continue
                    self.run_jobs()
                    self.assertEqual(self.controller.sent, [("vibration", _STRONG)])
                    self.assertIn(i18n.t("apply.result.no_restore_point_note"), self.said())
                    self.assertTrue(self.shell._last_apply_result.no_restore_point)

    def test_each_changed_setting_has_to_be_in_it(self) -> None:
        for field, slot, value in EDITS[:-2]:
            with self.subTest(field):
                missing = {
                    k: v for k, v in (getattr(self.controller.held, field) or {}).items()
                    if k is not slot
                } if slot is not None else None
                self.capture.side_effect = lambda *_a, field=field, missing=missing, **_k: (
                    SimpleNamespace(
                        id="rp", title="rp",
                        snapshot=replace(self.controller.held, **{field: missing}),
                    )
                )
                self.put(value, field, slot)
                self.apply()
                self.run_jobs()
                self.assert_nothing_sent()
                self.assertEqual(self.asked(), i18n.t(self.NO_RESTORE_POINT))
                self.answer(False)
                self.shell.draft.discard()
                # Without that one it's fine for everything else.
                other = ("step_size", 91) if field != "step_size" else ("vibration", _STRONG)
                self.put(other[1], other[0])
                self.apply()
                self.run_jobs()
                self.assertEqual(self.controller.sent, [other])
                self.controller.sent.clear()
                self.controller.held = start()
                self.device.forget_last_write()
                self.shell._last_apply_result = None
                self.read()

    def test_without_a_window_to_ask_in_nothing_is_sent(self) -> None:
        self.capture.side_effect = lambda *_a, **_k: None
        self.put(_STRONG)
        self.shell._dpg_context_ready = False
        self.shell.apply_changes()
        self.run_jobs()
        self.assert_nothing_sent()

    def _with_a_macro(self) -> None:
        held = {**start().back_paddle_bindings, MacroSlot.M1: _MACRO}
        self.controller.held = start(back_paddle_bindings=held)
        self.read()

    def test_a_macro_is_only_replaced_after_a_yes(self) -> None:
        for yes in (False, True):
            with self.subTest(yes=yes):
                self._with_a_macro()
                self.put(_PRESSES_B, "back_paddle_bindings", MacroSlot.M1)
                self.apply()
                self.run_jobs()
                self.assert_nothing_sent()
                self.assertEqual(self.asked(), i18n.t(self.REPLACES_A_MACRO))
                text = self.question_text()
                self.assertIn(i18n.t("apply.macros.replaced", slots="M1"), text)
                self.assertIn(i18n.t("apply.macros.undo"), text)
                self.capture.assert_called()  # It can be put back.
                self.answer(yes)
                self.run_jobs()
                self.assertEqual(
                    self.controller.sent,
                    [("back_paddle_bindings", MacroSlot.M1, _PRESSES_B)] if yes else [],
                )

    def test_a_macro_that_could_not_be_saved_is_named_without_promising_an_undo(self) -> None:
        self._with_a_macro()
        for saved in (
            None, SimpleNamespace(
                id="rp", title="rp",
                snapshot=replace(self.controller.held, back_paddle_bindings={}),
            ),
        ):
            with self.subTest(saved=saved is not None):
                self.capture.side_effect = lambda *_a, saved=saved, **_k: saved
                self.put(_PRESSES_B, "back_paddle_bindings", MacroSlot.M1)
                self.apply()
                self.run_jobs()
                self.assert_nothing_sent()
                self.assertEqual(self.asked(), i18n.t(self.NO_RESTORE_POINT))
                text = self.question_text()
                self.assertIn(i18n.t("apply.macros.replaced", slots="M1"), text)
                self.assertNotIn(i18n.t("apply.macros.undo"), text)
                self.answer(False)

    def test_other_changes_do_not_ask(self) -> None:
        self._with_a_macro()
        self.put(_PRESSES_B, "back_paddle_bindings", MacroSlot.M2)
        self.put(_STRONG)
        self.apply()
        self.run_jobs()
        self.assertIsNone(self.asked())
        self.assertEqual(len(self.controller.sent), 2)

    def test_everything_is_checked_again_after_the_answer(self) -> None:
        def unplug() -> None:
            self.plug(None, noticed=False)

        def swap() -> None:
            self.plug("zd-unit-b", noticed=False)

        def a_gamepad() -> None:
            self.plug("xinput-slot-0", "generic_xinput", noticed=False)

        def consent() -> None:
            self.shell._consent_pending_verify = True
            self.shell._show_first_run_acknowledgment_modal_if_needed = MagicMock()

        def busy() -> None:
            self.shell._run_hid_job(lambda: None, lambda _result: None)

        self.capture.side_effect = lambda *_a, **_k: None
        for meanwhile, said in (
            (unplug, "apply.device_unverified"), (swap, "apply.device_changed"),
            (a_gamepad, "apply.device_unverified"),
            (consent, "first_run.pending_write_blocked"), (busy, "apply.busy"),
        ):
            with self.subTest(meanwhile.__name__):
                self.plug("zd-unit-a")
                self.shell._consent_pending_verify = False
                self.read()
                self.put(_STRONG)
                self.apply()
                self.run_jobs()
                meanwhile()
                self.answer(True)
                self.assertIn(i18n.t(said), self.shell.note()[0])
                self.run_jobs()
                self.assert_nothing_sent()

    def test_the_question_goes_away_with_the_controller(self) -> None:
        self.capture.side_effect = lambda *_a, **_k: None
        for unit in ("zd-unit-b", None):
            with self.subTest(unit):
                self.plug("zd-unit-a")
                self.read()
                self.put(_STRONG)
                self.apply()
                self.run_jobs()
                self.assertIsNotNone(self.asked())
                self.plug(unit)
                self.assertIsNone(self.asked())
                self.assert_nothing_sent()


class WhoseChangesTests(AppCase):
    """Changes go to the controller, connection and profile they were made on."""

    def test_another_controller_gets_nothing(self) -> None:
        def while_saving() -> None:
            self.capture.side_effect = lambda *_a, **_k: (
                self.plug("zd-unit-b", noticed=False), self.save()
            )[1]
            self.apply()
            self.run_jobs()

        def after_saving() -> None:
            self.apply()
            self.run_job(lambda: self.plug("zd-unit-b", noticed=False))
            self.run_jobs()

        def before_sending() -> None:
            self.apply()
            self.run_job()
            self.plug("zd-unit-b", noticed=False)
            self.run_jobs()

        def while_connecting() -> None:
            self.apply()
            self.run_job()
            with patch.object(
                app_shell._EditSession, "open",
                side_effect=lambda: self.plug("zd-unit-b", noticed=False),
            ):
                self.run_jobs()

        for when in (while_saving, after_saving, before_sending, while_connecting):
            with self.subTest(when.__name__):
                self.plug("zd-unit-a")
                self.capture.side_effect = self.save
                self.read()
                self.put(_STRONG)
                when()
                self.assert_nothing_sent("apply.device_changed")
                self.assertIsNone(self.asked())
                # The new one starts with its own settings.
                self.assertIsNone(self.shell.draft)
                self.read()
                self.assertEqual(self.changes(), [])
                self.assertEqual(self.shell.draft.get("vibration"), _WEAK)

    def test_replugging_the_same_one_sends_nothing_and_keeps_the_changes(self) -> None:
        def replug() -> None:
            self.plug(None)
            self.plug("zd-unit-a")

        for when in ("while saving", "before sending"):
            with self.subTest(when):
                self.put(_STRONG)
                self.apply()
                if when == "before sending":
                    self.run_job()
                    replug()
                    self.run_job()
                else:
                    self.run_job(replug)
                self.assert_nothing_sent("apply.device_changed")
                self.assertIsNone(self.shell.draft)  # Until it's read again.
                self.read()
                self.assertEqual(self.changes(), [("vibration", None)])
                self.assertEqual(self.shell.draft.get("vibration"), _STRONG)
                self.assertEqual(self.controller.sent, [])
                self.shell.draft.discard()

    def test_a_result_is_not_taken_for_another_controllers(self) -> None:
        send, read = self.controller._set, self.controller.get_vibration

        def swap() -> None:
            self.plug("zd-unit-b", noticed=False)

        def while_sending(*about):
            swap()
            return send(*about)

        def while_reading_back():
            swap()
            return read()

        for when, name, instead in (
            ("while sending", "_set", while_sending),
            ("while reading back", "get_vibration", while_reading_back),
            ("before it's shown", "get_vibration", read),
        ):
            with self.subTest(when):
                self.plug("zd-unit-a")
                self.controller.held = start()
                self.controller.sent.clear()
                self.read()
                self.put(_STRONG)
                self.apply()
                self.run_job()
                with patch.object(self.controller, name, instead):
                    self.run_job(swap)
                self.assertEqual(self.controller.sent, [("vibration", _STRONG)])
                self.assertEqual(self.said(), i18n.t("apply.device_changed_after_write"))
                self.assertIsNone(self.shell._last_apply_result)
                self.assertIsNone(self.shell.last_controller_snapshot)
                self.assertIsNone(self.shell.draft)
                self.assertIsNone(self._still_busy())
                # Reports are about the one that's connected now.
                self.assertIsNone(self.device.state.last_write_result)

    def test_an_edit_stays_with_the_page_it_was_made_on(self) -> None:
        # Clicks of one frame run after each other, so the page can be another one by then.
        slider = next(
            item for item in dpg.get_all_items()
            if dpg.get_item_type(item) == "mvAppItemType::mvSliderInt"
        )
        edit = dpg.get_item_callback(slider)
        before = self.shell.draft
        self.controller.select_profile = MagicMock(return_value=True)
        self.controller.profile = 0
        queue = [
            (lambda: setattr(self.controller, "profile", 1), None, None, None),
            (lambda: self.shell._take_read(self.controller.held, "zd-unit-a"), None, None, None),
            (edit, slider, 44, None),
        ]
        with patch.object(dpg, "get_callback_queue", return_value=queue), self.assertLogs(
            app_shell.logger, "ERROR"  # The slider is gone.
        ):
            self.shell._run_clicks()
        self.assertEqual(self.shell.edited_profile, 2)
        self.assertEqual(self.changes(), [])
        self.assertEqual([change.field for change in before.changes()], ["deadzones"])

    def test_an_edit_and_apply_of_one_frame_both_count(self) -> None:
        slider = next(
            item for item in dpg.get_all_items()
            if dpg.get_item_type(item) == "mvAppItemType::mvSliderInt"
        )
        queue = [
            (dpg.get_item_callback(slider), slider, 44, None),
            (self.shell.apply_changes, None, None, None),
            (lambda: self.shell.switch_screen("lights"), None, None, None),
        ]
        with patch.object(dpg, "get_callback_queue", return_value=queue):
            self.shell._run_clicks()
        self.assertEqual(self.shell.current_screen, "lights")
        self.run_jobs()
        self.assertEqual(
            self.controller.sent,
            [("deadzones", replace(start().deadzones, left_center=44))],
        )


class ResultTests(AppCase):
    def _send(self) -> None:
        self.put(_STRONG)
        self.apply()
        self.run_jobs()

    def test_a_value_it_did_not_keep_is_shown_and_not_sent_again(self) -> None:
        self.controller.keeps_writes = False
        self._send()
        self.assertEqual(self.controller.sent, [("vibration", _STRONG)])
        self.assertIn(i18n.t("apply.result.readback_mismatch", n=1), self.said())
        self.assertEqual(self.device.state.last_write_result, "unconfirmed")
        self.assertEqual(self.shell.last_controller_snapshot.vibration, _WEAK)
        self.assertEqual(self.shell.draft.was("vibration"), _WEAK)
        # The change is still there, as one that isn't applied.
        self.assertEqual(self.shell.draft.get("vibration"), _STRONG)
        self.assertEqual(self.changes(), [("vibration", None)])
        self.assertTrue(dpg.does_item_exist("apply_failure_modal"))

    def test_what_could_not_be_read_back_is_not_called_confirmed(self) -> None:
        send = self.controller._set

        def then_go_silent(*about):
            self.controller.silent = True
            return send(*about)

        self.controller._set = then_go_silent
        self._send()
        self.assertEqual(self.controller.sent, [("vibration", _STRONG)])
        said = self.said()
        self.assertIn(i18n.t("apply.result.readback_unconfirmed", n=1), said)
        self.assertNotIn(i18n.t("apply.result.readback_all_verified"), said)
        # The read for the page failed as well, and that's told too.
        self.assertIn(i18n.t("apply.read.not_responding"), said)
        self.assertEqual(self.device.state.last_write_result, "unconfirmed")
        # The value from before isn't shown as if it was current, nor can it be saved.
        self.assertIsNone(self.shell.draft)
        self.assertIsNone(self.shell.last_controller_snapshot)
        self.shell.save_draft_as("Too soon")
        self.shell.wrapper_profile_store.save_new.assert_not_called()
        self.controller.silent = False
        self.read()
        self.assertEqual(self.shell.draft.was("vibration"), _STRONG)
        self.assertEqual(self.changes(), [])

    def test_a_read_back_that_breaks_is_told(self) -> None:
        with patch.object(app_shell, "fresh_read", side_effect=RuntimeError("boom")), patch.object(
            app_shell.logger, "warning"
        ):
            self._send()
        self.assertIn(i18n.t("apply.result.readback_unconfirmed", n=1), self.said())
        self.assertEqual(self.device.state.last_write_result, "unconfirmed")

    def test_what_did_not_go_through_stays_a_change(self) -> None:
        for outcome, result, said in (
            (WriteOutcome.WRITE_FAILED, "failed", "apply.changes.partial"),
            (WriteOutcome.NOT_SENT, None, "apply.result.nothing_sent"),
            (WriteOutcome.UNKNOWN, "unknown", "apply.changes.partial"),
        ):
            with self.subTest(outcome):
                self.device.forget_last_write()
                self.controller.outcome = outcome
                self._send()
                self.assertEqual(self.device.state.last_write_result, result)
                self.assertEqual(self.changes(), [("vibration", None)])
                self.assertEqual(self.shell.draft.was("vibration"), _WEAK)
                self.assertIn(
                    i18n.t(said, m=0, n=1, k=int(result == "failed")), self.said()
                )
                self.assertEqual(
                    i18n.t("apply.result.some_unknown", n=1) in self.said(), result == "unknown"
                )
                self.assertNotIn(i18n.t("apply.result.readback_all_verified"), self.said())
                self.assertTrue(dpg.does_item_exist("apply_failure_modal"))

    def test_one_that_went_through_and_one_that_did_not(self) -> None:
        refused = SimpleNamespace(outcome=WriteOutcome.WRITE_FAILED, error_code=None)
        self.controller.set_step_size_verified = lambda _value: refused
        self.put(90, "step_size")
        self._send()
        self.assertEqual(self.changes(), [("step_size", None)])
        self.assertIn(i18n.t("apply.changes.partial", m=1, n=2, k=1), self.said())
        self.assertEqual(self.device.state.last_write_result, "failed")

    def test_an_error_while_sending_leaves_it_open_whether_it_went_out(self) -> None:
        self.controller.set_vibration = MagicMock(side_effect=RuntimeError("boom"))
        self._send()
        self.controller.set_vibration.assert_called_once()
        self.assertIn(i18n.t("apply.result.some_unknown", n=1), self.said())
        self.assertEqual(self.device.state.last_write_result, "unknown")
        self.assertIsNone(self._still_busy())

    def test_a_retry_sends_only_what_failed(self) -> None:
        self.controller.outcome = WriteOutcome.WRITE_FAILED
        self._send()
        self.controller.outcome = WriteOutcome.OK
        self.controller.sent.clear()
        last = self.shell._last_apply_result
        self.shell._retry_failed_settings(list(last.failed), originating_result=last)
        self.run_jobs()
        self.assertEqual(self.controller.sent, [("vibration", _STRONG)])
        self.assertEqual(self.changes(), [])
        self.assertIn(i18n.t("apply.retry.success", n=1), self.said())

    def test_what_a_retry_sent_is_not_taken_for_a_change_by_something_else(self) -> None:
        for outcome, clashes in ((WriteOutcome.OK, False), (WriteOutcome.NOT_SENT, True)):
            with self.subTest(outcome):
                self.controller.held, self.controller.outcome = start(), WriteOutcome.NOT_SENT
                self.read()
                self._send()
                self.controller.outcome = outcome
                last = self.shell._last_apply_result
                self.shell._retry_failed_settings(list(last.failed), originating_result=last)
                missed = replace(start(), vibration=None)
                with patch.object(self.controller, "get_all_settings", return_value=missed):
                    self.run_jobs()
                self.put(replace(_STRONG, left_grip_strength=7))
                found = self.shell.draft.clashes(start(vibration=_STRONG))
                self.assertEqual(bool(found), clashes)
                self.shell.draft.discard()

    def test_setting_it_back_during_a_retry_is_a_change(self) -> None:
        self.controller.outcome = WriteOutcome.WRITE_FAILED
        self._send()
        self.controller.outcome = WriteOutcome.OK
        last = self.shell._last_apply_result
        self.shell._retry_failed_settings(list(last.failed), originating_result=last)
        self.put(_WEAK)
        self.run_jobs()
        self.assertEqual(self.controller.held.vibration, _STRONG)
        self.assertEqual(self.shell.draft.get("vibration"), _WEAK)
        self.assertEqual(self.changes(), [("vibration", None)])

    def test_a_retry_leaves_a_macro_alone_that_was_put_there_since(self) -> None:
        self.controller.outcome = WriteOutcome.WRITE_FAILED
        self.put(_PRESSES_B, "back_paddle_bindings", MacroSlot.M1)
        self.apply()
        self.run_jobs()
        self.controller.outcome = WriteOutcome.OK
        self.controller.sent.clear()
        self.change_elsewhere(
            back_paddle_bindings={**self.controller.held.back_paddle_bindings, MacroSlot.M1: _MACRO}
        )
        last = self.shell._last_apply_result
        self.shell._retry_failed_settings(list(last.failed), originating_result=last)
        self.run_jobs()
        self.assertEqual(self.controller.sent, [])
        self.assertIn(i18n.t("apply.result.macros_kept", slots="M1"), self.said())


class RefusedTests(AppCase):
    def test_while_the_controller_is_busy(self) -> None:
        self.put(_STRONG)
        self.apply()
        self.apply()  # A double click.
        self.assertEqual(len(self.jobs), 1)
        self.assertIn(i18n.t("apply.busy"), self.shell.note()[0])
        self.run_job()
        self.apply()
        self.assertEqual(len(self.jobs), 1)
        for tag in (frame.APPLY_TAG, frame.DISCARD_TAG):
            self.assertFalse(dpg.get_item_configuration(tag)["enabled"])
        self.run_jobs()
        self.assertEqual(self.controller.sent, [("vibration", _STRONG)])
        self.capture.assert_called_once()

    def test_a_refusal_keeps_the_changes_and_needs_no_restore_point(self) -> None:
        def read() -> None:
            self.shell.refresh_from_controller()

        def consent() -> None:
            self.shell._consent_pending_verify = True
            self.shell._show_first_run_acknowledgment_modal_if_needed = MagicMock()

        def another_makers() -> None:
            self.device.state.device_class = "generic_xinput"

        for why, said in (
            (read, "apply.busy"), (consent, "first_run.pending_write_blocked"),
            (another_makers, "apply.device_unverified"),
        ):
            with self.subTest(why.__name__):
                self.plug("zd-unit-a")
                self.put(_STRONG)
                why()
                waiting = len(self.jobs)
                self.apply()
                self.assertEqual(len(self.jobs), waiting)
                self.assertIn(i18n.t(said), self.shell.note()[0])
                self.capture.assert_not_called()
                self.run_jobs()
                self.assert_nothing_sent()
                self.assertEqual(self.changes(), [("vibration", None)])
                self.shell._consent_pending_verify = False


OTHER_PATH = PATH.replace("7&1", "8&2")


class ConnectionTests(WindowCase):
    """With the real connection, which can notice something before the window does."""

    def setUp(self) -> None:
        super().setUp()
        self.controller = FakeController()
        self.service = self.controller.service()
        self.addCleanup(self.service.stop)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.points = RestorePointService(
            store=RestorePointStore(folder.name),
            settings_service=self.service,
            apply_coordinator=MagicMock(),
            app_version="2.0.0-test",
            app_build_commit=None,
        )
        self.open_app(self.service, restore_point_service=self.points)
        self.service.confirm_controller = lambda path: path == PATH
        self.read()

    def sent(self) -> list[bytes]:
        return [payload for payload in self.controller.sent if payload[4] == 0x51]

    def assert_nothing_sent(self, said: str | None = None) -> None:
        self.run_jobs()
        self.assertEqual((self.sent(), self.controller.steps), ([], [10, 20, 30, 40]))
        self.assertIsNone(self.device.state.last_write_result)
        self.assertIsNone(self._still_busy())
        if said is not None:
            self.assertEqual(self.said(), i18n.t(said))

    def another_connects(self) -> None:
        """Another controller is there now. The window hasn't noticed."""

        self.service._enumerate_paths = lambda: [OTHER_PATH]

    def reconnects(self) -> None:
        self.another_connects()
        self.service.stop()
        self.service.start()

    def stops_answering(self) -> None:
        self.service._latch_identity_change(None, write_timed_out=True)

    def while_saving(self, happens) -> None:
        capture = self.points.capture

        def then(*args, **kwargs):
            happens()
            return capture(*args, **kwargs)

        with patch.object(self.points, "capture", side_effect=then):
            self.run_job()

    def no_restore_point(self) -> None:
        with patch.object(self.points, "capture", return_value=None):
            self.run_job()

    def start_over(self) -> None:
        self.service.stop()
        self.service._enumerate_paths = lambda: [PATH]
        self.controller.steps = [10, 20, 30, 40]
        self.controller.sent.clear()
        self.plug(None)
        self.plug("zd-unit-a")
        self.shell._unwritten_receipt = (None, None)
        self.device.forget_last_write()
        self.read()

    def test_the_restore_point_on_disk_holds_what_was_there_before(self) -> None:
        self.put(90, "step_size")
        self.apply()
        self.run_jobs()
        self.assertEqual(self.controller.steps, [90, 20, 30, 40])
        self.assertEqual({payload[6] for payload in self.sent()}, {0})
        self.assertEqual(self.changes(), [])
        found, skipped = self.points.list_with_skipped()
        self.assertEqual(skipped, [])
        saved = next(rp for rp in found if rp.trigger.type == "before_profile_apply")
        self.assertEqual(saved.title, "Before changing Profile 1")
        self.assertEqual(saved.snapshot.step_size, 10)
        self.assertEqual(saved.snapshot.button_bindings[ButtonSlot.A], _TO_A)

    def test_changes_stay_on_their_connection(self) -> None:
        for change in (self.another_connects, self.reconnects):
            for when in ("while saving", "before sending", "while asking"):
                with self.subTest(change.__name__, when=when):
                    self.start_over()
                    self.put(90, "step_size")
                    self.apply()
                    if when == "while saving":
                        self.while_saving(change)
                        if self.asked():
                            self.answer(True)
                    elif when == "while asking":
                        self.no_restore_point()
                        self.assertIsNotNone(self.asked())
                        change()
                        self.answer(True)
                    else:
                        self.run_job()
                        change()
                    self.assert_nothing_sent()
                    self.assertEqual(self.changes_kept(), [("step_size", None)])

    def changes_kept(self) -> list:
        """What's still to apply, if the same controller is read again."""

        self.service.stop()
        self.service._enumerate_paths = lambda: [PATH]
        self.read()
        return self.changes()

    def test_a_connection_that_ended_after_sending_confirms_nothing(self) -> None:
        self.put(90, "step_size")
        self.apply()
        self.run_job()
        read = self.service.get_all_settings

        def read_then_reconnect():
            found = read()
            self.reconnects()
            return found

        with patch.object(self.service, "get_all_settings", side_effect=read_then_reconnect):
            self.run_jobs()
        self.assertEqual(len(self.sent()), 1)
        self.assertEqual(
            self.said(), i18n.t("apply.device_changed_after_write") + " (Profile 1)"
        )
        self.assertEqual(self.device.state.last_write_result, "unknown")
        self.assertIsNone(self.shell.draft)

    def test_one_that_stopped_answering_is_not_called_changed(self) -> None:
        for when in ("before the click", "while saving", "before sending", "while asking"):
            with self.subTest(when):
                self.start_over()
                self.put(90, "step_size")
                if when == "before the click":
                    self.stops_answering()
                self.apply()
                if when == "while saving":
                    self.while_saving(self.stops_answering)
                elif when == "before sending":
                    self.run_job()
                    self.stops_answering()
                elif when == "while asking":
                    self.no_restore_point()
                    self.stops_answering()
                    self.answer(True)
                self.run_jobs()
                if self.asked():
                    self.answer(True)
                self.assert_nothing_sent()
                said = self.said()
                self.assertTrue(said.startswith(i18n.t("apply.result.nothing_sent", n=1)), said)
                self.assertTrue(said.endswith(i18n.t("apply.read.not_responding")), said)

    def test_a_read_back_that_hangs_says_the_change_may_be_there(self) -> None:
        hung = StrandedReadTimeout(
            "stuck", cancel_succeeded=False, cancel_error=1168, reader=threading.Thread()
        )
        self.put(90, "step_size")
        self.apply()
        self.run_job()

        def write(handle, payload):
            if payload[4] == 0x51:
                self.service._read_file = MagicMock(side_effect=hung)
            return self.controller.write(handle, payload)

        self.service._write_file = write
        self.run_jobs()
        self.assertEqual(self.controller.steps[0], 90)
        self.assertTrue(self.said().startswith(i18n.t("apply.not_responding_after_write")))
        # Only a write is called one.
        self.assertEqual(
            (self.service.write_timed_out, self.service.stopped_answering), (False, True)
        )
        self.assertIsNone(self.shell.draft)

    def test_another_profile_ends_the_question(self) -> None:
        self.put(90, "step_size")
        self.apply()
        pick = dpg.get_item_callback(frame.PROFILE_TAG)
        pick(0, "Profile 2")
        self.assertEqual(self.shell.edited_profile, 1)  # Not while it's busy.
        self.assertIn(i18n.t("apply.busy"), self.shell.note()[0])
        self.no_restore_point()
        yes = dpg.get_item_callback(app_shell.APPLY_NO_RESTORE_POINT_CONTINUE_BUTTON)
        pick(0, "Profile 2")
        self.assertEqual(self.shell.edited_profile, 2)
        self.assertIsNone(self.asked())
        yes()  # Clicked in the same frame.
        self.assert_nothing_sent()


class RestorePointCoverageTests(unittest.TestCase):
    def test_it_must_hold_what_will_change(self) -> None:
        def covers(saved, writing) -> bool:
            return _restore_point_covers(SimpleNamespace(snapshot=saved), writing)

        full = start()
        self.assertTrue(covers(full, full))
        for field in ("vibration", "polling_rate", "sensitivity_right_8point", "trigger_left"):
            with self.subTest(field):
                missing = replace(full, **{field: None})
                self.assertFalse(covers(missing, full))
                self.assertTrue(covers(missing, missing))
        for field in ("lighting_zones", "button_bindings", "back_paddle_bindings"):
            with self.subTest(field):
                first = dict(list(getattr(full, field).items())[:1])
                self.assertFalse(covers(replace(full, **{field: {}}), full))
                self.assertFalse(covers(replace(full, **{field: first}), full))
                self.assertTrue(covers(full, replace(full, **{field: first})))

    def test_a_curve_the_controller_does_not_have_needs_no_saving(self) -> None:
        curve = PRESETS_8POINT["Linear"]
        three_points = start(sensitivity_left_8point=None, sensitivity_right_8point=None)
        for side in ("left", "right"):
            both = replace(three_points, **{f"sensitivity_{side}_8point": curve})
            alone = replace(both, **{f"sensitivity_{side}": None})
            for writing in (both, alone):
                for knows, covered in ((False, True), (True, False), (None, False)):
                    with self.subTest(side=side, knows=knows):
                        service = SimpleNamespace(has_8point_sensitivity=knows)
                        saved = SimpleNamespace(
                            id="rp", title="rp", snapshot=three_points
                        )
                        self.assertEqual(_restore_point_covers(saved, writing, service), covered)
                        # An import saves one the same way.
                        shell = make_shell(settings_service=service)
                        shell.restore_point_service.capture.return_value = saved
                        self.assertEqual(
                            shell._create_safe_import_restore_point(writing),
                            "rp" if covered else None,
                        )
            # The 3-point one it's sent instead still has to be in there.
            saved = SimpleNamespace(snapshot=replace(three_points, **{f"sensitivity_{side}": None}))
            service = SimpleNamespace(has_8point_sensitivity=False)
            self.assertFalse(_restore_point_covers(saved, both, service))

    def test_what_it_covers_is_what_a_restore_sends(self) -> None:
        full = start()
        names = [f.name for f in fields(ControllerSnapshot) if f.name != "motion_settings"]
        empty = {name: {} if isinstance(getattr(full, name), dict) else None for name in names}
        for missing in names:
            saved = replace(full, **{missing: empty[missing]})
            read = {
                name: set(value) if isinstance(value := getattr(saved, name), dict)
                else value is not None
                for name in names
            }
            coverage = restore_point_service._build_coverage(saved, read, CaptureSource.FRESH_READ)
            sends, _ = restore_point_service._filter_snapshot_for_restore(saved, coverage, set())
            for changed in names:
                with self.subTest(missing=missing, changed=changed):
                    writing = replace(full, **{n: empty[n] for n in names if n != changed})
                    self.assertEqual(
                        _restore_point_covers(SimpleNamespace(snapshot=saved), writing),
                        getattr(sends, changed) == getattr(full, changed)
                        # That puts the whole curve back.
                        or getattr(sends, f"{changed}_8point", None) is not None,
                    )


class ReadSettingTests(unittest.TestCase):
    def test_each_setting_comes_from_its_own_side(self) -> None:
        held = start(sensitivity_right=_BENT, sensitivity_left_8point=PRESETS_8POINT["Smooth"])
        controller = Controller(held)
        for field, slot, _value in EDITS:
            with self.subTest(field):
                value = getattr(held, field)
                self.assertEqual(
                    read_setting(controller, field, slot), value if slot is None else value[slot]
                )
        controller.silent = True
        with patch("zd_app.services.write_verification.logger"):
            self.assertIsNone(read_setting(controller, "trigger_left"))
            self.assertIsNone(read_setting(controller, "lighting_zones", LightingZone.HOME))
