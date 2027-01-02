"""The pages with the controller's settings: what they show, and what an edit does."""

from __future__ import annotations

import re
import subprocess
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import dearpygui.dearpygui as dpg

from tests.r2_shell_test_helpers import empty_snapshot
from tests.test_controller_profiles_app import _ProfilesInTheAppTestCase
from tools import render_pictures
from zd_app import i18n
from zd_app.i18n import t
from zd_app.models import WrapperProfile
from zd_app.services.settings_service import (
    AxisInversion,
    BackPaddleBinding,
    ButtonMapping,
    ButtonSlot,
    ControllerButtonTarget,
    FrontAction,
    LightingMode,
    LightingSettings,
    LightingZone,
    MacroSlot,
    PaddleMacro,
    PaddleStep,
    PollingRate,
    RgbColor,
    SensitivityAnchor,
    StickDeadzones,
    TriggerMode,
    TriggerSettings,
    TriggerVibrationMode,
    VibrationSettings,
)
from zd_app.ui import pictures
from zd_app.ui.app_shell import (
    APPLY_NO_RESTORE_POINT_CANCEL_BUTTON,
    APPLY_NO_RESTORE_POINT_CONTINUE_BUTTON,
    APPLY_NO_RESTORE_POINT_MODAL,
    REPLACE_PROFILE_MODAL,
    _callback_arg_count,
)
from zd_app.ui.curves import PRESETS, PRESETS_8POINT
from zd_app.ui.draft import Change, Draft
from zd_app.ui.pages import frame
from zd_app.ui.pages.page import SECTIONS, WITH_SIDES
from zd_app.ui.pages.profiles import NAME_TAG, SAVE_TAG, USE_TAG, summary

A, B = (ButtonMapping.controller_button(ControllerButtonTarget[name]) for name in "AB")
A_KEY = ButtonMapping(0x02, 0x00, 0x04)
MACRO = BackPaddleBinding(
    None, macro=PaddleMacro((PaddleStep(0x10, 20, 40), PaddleStep(0x11, 20, 40)))
)
OFF = LightingSettings(False, LightingMode.OFF, 0, RgbColor(0, 0, 0))

READ = empty_snapshot(
    polling_rate=PollingRate.HZ_1000,
    vibration=VibrationSettings(50, 50, 50, 50, TriggerVibrationMode.NATIVE),
    deadzones=StickDeadzones(0, 0, 4, 4),
    axis_inversion_left=AxisInversion(False, False),
    axis_inversion_right=AxisInversion(False, False),
    sensitivity_left=PRESETS["Default"],
    sensitivity_right=PRESETS["Default"],
    sensitivity_left_8point=PRESETS_8POINT["Linear"],
    sensitivity_right_8point=PRESETS_8POINT["Linear"],
    trigger_left=TriggerSettings(10, 90, TriggerMode.LONG),
    trigger_right=TriggerSettings(10, 90, TriggerMode.LONG),
    button_bindings={slot: B for slot in ButtonSlot},
    lighting_zones={zone: OFF for zone in LightingZone},
    back_paddle_bindings={slot: BackPaddleBinding(None) for slot in MacroSlot},
    step_size=73,
)
OLDER = replace(READ, sensitivity_left_8point=None, sensitivity_right_8point=None)


class _PagesTestCase(_ProfilesInTheAppTestCase):
    """The pages over a controller that was read, without anything being asked."""

    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(i18n.set_locale, "en")
        self.take(READ)

    def take(self, read) -> None:
        self.shell._drafts.clear()
        self.shell._take_read(read, self.shell.device_service.state.stable_identifier)

    @property
    def draft(self) -> Draft:
        return self.shell.draft

    def open_page(self, page: str = "profiles") -> None:
        if not dpg.does_item_exist("content_region"):
            super().open_page(page)
        else:
            self.shell.current_screen = page
            self.shell.rebuild_current_screen()

    def items(self, kind: str, parent: int | str = "content_region") -> list[int]:
        """Everything of that kind in there, from top to bottom."""

        found = []
        for children in dpg.get_item_children(parent).values():
            for item in children:
                if dpg.get_item_type(item) == f"mvAppItemType::{kind}":
                    found.append(item)
                found += self.items(kind, item)
        return found

    def do(self, item: int | str, value=None) -> None:
        """What using that control does."""

        if value is not None:
            dpg.set_value(item, value)
        if dpg.get_item_type(item) == "mvAppItemType::mvInputInt":
            dpg.get_item_user_data(item)(value)
            return
        callback = dpg.get_item_callback(item)
        args = (item, value, dpg.get_item_user_data(item))
        callback(*args[: _callback_arg_count(callback)])

    def press(self, label: str) -> None:
        found = [b for b in self.items("mvButton") if dpg.get_item_label(b) == label]
        self.assertEqual(len(found), 1, label)
        self.do(found[0])


class EveryPageTests(_PagesTestCase):
    def test_the_mouse_reaches_every_control_in_a_real_window(self) -> None:
        # In a process of its own: a second real window can crash Dear PyGui.
        result = subprocess.run(
            [sys.executable, "-m", "unittest", "tests.isolated_mouse_on_controls"],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=300,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_they_open_in_every_language_with_and_without_settings(self) -> None:
        pages = [page for group in self.shell.NAV_SECTIONS.values() for page in group]
        self.shell._build_screen_error = self.fail
        self.open_page()
        for locale in ("en", "zh-CN", "ko"):
            i18n.set_locale(locale)
            for what, read in (
                ("8 points", READ), ("3 points", OLDER), ("unread", empty_snapshot()), ("none", None),
            ):
                if read is None:
                    self.shell._profiles_read.clear()
                else:
                    self.take(read)
                for page in pages:
                    with self.subTest(locale=locale, page=page, read=what):
                        self.open_page(page)
                        said = self.texts() + "".join(
                            dpg.get_item_label(item) or "" for item in self.items("mvButton")
                        )
                        self.assertIsNone(re.search(r"\[[a-z_]+\.[a-z_.0-9]+\]", said), said)

    def test_every_setting_can_be_changed(self) -> None:
        for read in (READ, OLDER):
            self.take(read)
            for section in SECTIONS[1:]:
                for side in ("left", "right") if section in WITH_SIDES else ("left",):
                    self.shell.side = side
                    self.open_page(section)
                    for slider in self.items("mvSliderInt"):
                        self.do(slider, dpg.get_value(slider) + 1)
                    for combo in self.items("mvCombo", "page_scroll"):
                        now, picks = dpg.get_value(combo), dpg.get_item_configuration(combo)["items"]
                        self.do(combo, next(pick for pick in picks if pick != now))
                    for color in self.items("mvColorEdit"):
                        self.do(color, (1.0, 0.0, 0.0, 1.0))
                    for button in self.items("mvButton"):
                        if dpg.get_item_user_data(button) in (*LightingMode, *PRESETS, *PRESETS_8POINT):
                            self.do(button)
                        elif dpg.get_item_user_data(button) in TriggerMode:
                            self.do(button)
                    for name in "xy":
                        clicks = f"page_kit.toggle.axis_inversion_{side}.{name}_inverted"
                        if section == "sticks":
                            dpg.get_item_callback(dpg.get_item_children(clicks, 1)[0])()
            changed = {(change.field, change.slot) for change in self.draft.changes()}
            curve = "_8point" if read is READ else ""
            self.assertEqual(
                changed,
                {
                    (field, None)
                    for field in (
                        "polling_rate", "vibration", "deadzones", "axis_inversion_left",
                        "axis_inversion_right", f"sensitivity_left{curve}",
                        f"sensitivity_right{curve}", "trigger_left", "trigger_right", "step_size",
                    )
                }
                | {("button_bindings", slot) for slot in ButtonSlot}
                | {("back_paddle_bindings", slot) for slot in MacroSlot}
                | {("lighting_zones", zone) for zone in LightingZone},
            )

    def test_a_setting_that_was_not_read_says_so_and_has_no_control(self) -> None:
        self.take(replace(READ, step_size=None, button_bindings={ButtonSlot.A: B}))
        self.open_page("sticks")
        self.assertEqual(self.texts().count(t("page.unread")), 1)
        self.assertEqual(len(self.items("mvSliderInt")), 2)
        self.shell.switch_screen("buttons")
        self.assertEqual(self.texts().count(t("page.unread")), len(ButtonSlot) - 1)

    def test_without_settings_it_says_why(self) -> None:
        self.shell._profiles_read.clear()
        self.open_page("sticks")
        self.assertIn(t("page.state.silent"), self.texts())
        self.shell.read_current_connection = MagicMock()
        self.press(t("bar.read"))
        self.shell.read_current_connection.assert_called_once_with()
        self.shell.device_service.state.connection_state = "disconnected"
        self.shell.open_page.refresh()
        self.assertIn(t("page.state.none"), self.texts())
        self.assertNotIn(t("bar.read"), [dpg.get_item_label(b) for b in self.items("mvButton")])

    def test_an_edit_changes_only_that_part_and_only_on_that_side(self) -> None:
        self.shell.side = "right"
        self.open_page("sticks")
        self.do(self.items("mvSliderInt")[0], 7)
        self.assertEqual(self.draft.to_send(), empty_snapshot(deadzones=StickDeadzones(0, 7, 4, 4)))
        self.shell.pick_side("left")
        self.assertEqual(dpg.get_value(self.items("mvSliderInt")[0]), 0)
        self.assertEqual(self.draft.changes(), [Change("deadzones")])

    def test_discard_shows_what_the_controller_has(self) -> None:
        self.open_page("sticks")
        self.do(self.items("mvSliderInt")[2], 5)
        self.shell.discard_changes()
        self.assertEqual(dpg.get_value(self.items("mvSliderInt")[2]), 73)
        self.assertEqual(self.draft.changes(), [])


class NoIdentifierTests(_PagesTestCase):
    def test_edits_stay_as_long_as_it_is_connected(self) -> None:
        self.shell.device_service.state.stable_identifier = "unknown"
        self.shell._observe_controller_presence()
        self.read()
        self.draft.put("step_size", 1)
        self.read()
        self.assertEqual(self.draft.changes(), [Change("step_size")])
        self.shell._invalidate_cached_controller_settings()
        self.read()
        self.assertEqual(self.draft.changes(), [])


class CurveTests(_PagesTestCase):
    def test_a_point_stops_at_its_neighbours(self) -> None:
        self.open_page("sticks")
        second = self.items("mvDragPoint")[1]
        dpg.set_value(second, (99.0, 0.4))
        dpg.get_item_callback(second)(second, None, 1)
        curve = self.draft.get("sensitivity_left_8point")
        self.assertEqual(curve[1], SensitivityAnchor(28, 0))
        self.assertEqual(curve[:1] + curve[2:], READ.sensitivity_left_8point[:1] + READ.sensitivity_left_8point[2:])
        self.assertEqual(tuple(dpg.get_value(second)[:2]), (28.0, 0.0))

    def test_the_point_that_was_moved_can_be_typed_exactly(self) -> None:
        self.open_page("sticks")
        third = self.items("mvDragPoint")[2]
        dpg.set_value(third, (30.0, 40.0))
        dpg.get_item_callback(third)(third, None, 2)
        x, y = self.items("mvInputInt")
        self.assertEqual((dpg.get_value(x), dpg.get_value(y)), (30, 40))
        self.do(y, 41)
        self.assertEqual(
            self.draft.get("sensitivity_left_8point")[2], SensitivityAnchor(30, 41)
        )
        self.assertEqual(tuple(dpg.get_value(third)[:2]), (30.0, 41.0))

    def test_every_preset_rises(self) -> None:
        for presets, count in ((PRESETS, 3), (PRESETS_8POINT, 8)):
            for name, curve in presets.items():
                with self.subTest(name=name, count=count):
                    self.assertEqual(len(curve), count)
                    self.assertEqual(list(curve), sorted(curve, key=lambda p: (p.x, p.y)))
                    ys = [point.y for point in curve]
                    self.assertEqual(ys, sorted(ys))


class TriggerTests(_PagesTestCase):
    def test_the_start_takes_the_end_along(self) -> None:
        self.open_page("triggers")
        start, end = self.items("mvSliderInt")
        self.do(start, 95)
        self.assertEqual(self.draft.get("trigger_left"), TriggerSettings(95, 95, TriggerMode.LONG))
        self.assertEqual(dpg.get_value(end), 95)
        self.do(end, 20)
        self.assertEqual(self.draft.get("trigger_left"), TriggerSettings(20, 20, TriggerMode.LONG))


class LightTests(_PagesTestCase):
    def test_picking_an_effect_turns_a_light_on(self) -> None:
        self.open_page("lights")
        first = {dpg.get_item_user_data(b): b for b in self.items("mvButton")[::-1]}
        self.do(first[LightingMode.FADE])
        home = Change("lighting_zones", LightingZone.HOME)
        self.assertEqual(self.draft.changes(), [home])
        self.assertEqual(self.draft.get(*home), replace(OFF, light_on=True, mode=LightingMode.FADE))
        self.do(first[LightingMode.OFF])
        self.assertIs(self.draft.get(*home).mode, LightingMode.OFF)


class ExtraButtonTests(_PagesTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.take(
            replace(READ, back_paddle_bindings={
                **READ.back_paddle_bindings,
                MacroSlot.M1: BackPaddleBinding(ControllerButtonTarget.A, 30, 200),
                MacroSlot.M2: MACRO,
            })
        )
        self.open_page("buttons")

    def choice(self, slot: MacroSlot) -> int:
        place = list(MacroSlot).index(slot)
        return self.items("mvCombo", "page_scroll")[len(ButtonSlot) + place]

    def now(self, slot: MacroSlot) -> BackPaddleBinding:
        return self.draft.get("back_paddle_bindings", slot)

    def name(self, target) -> str:
        return t(f"controller.back_paddles.target.{target.name}")

    def test_picking_the_button_it_had_is_not_a_change(self) -> None:
        # That one has times the controller stores and does nothing with.
        which = self.choice(MacroSlot.M1)
        self.do(which, self.name(ControllerButtonTarget.LB))
        self.assertEqual(self.now(MacroSlot.M1), BackPaddleBinding(ControllerButtonTarget.LB))
        self.do(which, t("controller.back_paddles.unbound"))
        self.assertEqual(self.now(MacroSlot.M1), BackPaddleBinding(None))
        self.do(which, self.name(ControllerButtonTarget.A))
        self.assertEqual(self.draft.changes(), [])

    def test_only_the_two_that_have_them_offer_the_factory_actions(self) -> None:
        extra = {self.name(action) for action in FrontAction}
        for slot in MacroSlot:
            picks = set(dpg.get_item_configuration(self.choice(slot))["items"])
            has_them = slot in (MacroSlot.M3, MacroSlot.M4)
            self.assertEqual(picks & extra, extra if has_them else set(), slot)

    def test_an_import_can_put_them_on_another_one(self) -> None:
        self.draft.put(
            "back_paddle_bindings", BackPaddleBinding(FrontAction.CHANGE_LIGHTS), MacroSlot.LM
        )
        self.open_page("buttons")
        which = self.choice(MacroSlot.LM)
        self.assertEqual(dpg.get_value(which), self.name(FrontAction.CHANGE_LIGHTS))

    def test_a_macro_can_be_replaced_and_picked_again(self) -> None:
        macro = t("controller.back_paddles.macro")
        which = self.choice(MacroSlot.M2)
        self.assertEqual(dpg.get_value(which), macro)
        self.do(which, self.name(ControllerButtonTarget.A))
        self.assertEqual(self.now(MacroSlot.M2), BackPaddleBinding(ControllerButtonTarget.A))
        self.do(which, macro)
        self.assertEqual(self.draft.changes(), [])
        # It isn't offered where there is none: LegendCTL can't make one.
        self.assertNotIn(macro, dpg.get_item_configuration(self.choice(MacroSlot.LM))["items"])

    def test_a_saved_profile_can_bring_a_macro_back(self) -> None:
        saved = empty_snapshot(back_paddle_bindings={MacroSlot.LM: MACRO})
        self.shell.wrapper_profile_store.load.return_value = WrapperProfile("Mine", saved)
        self.shell.load_saved_profile("Mine")
        which = self.choice(MacroSlot.LM)
        self.assertEqual(dpg.get_value(which), t("controller.back_paddles.macro"))
        self.do(which, self.name(ControllerButtonTarget.A))
        self.do(which, t("controller.back_paddles.macro"))
        self.assertEqual(self.draft.to_send(), saved)


class FrontButtonKeyTests(_PagesTestCase):
    """A keyboard key on a front button: it's shown, and can be put back."""

    HELD = A_KEY
    SHOWN = "A key"

    def setUp(self) -> None:
        super().setUp()
        answer = self.controller._answer

        def with_a_key(category, profile, selector, part=0):
            r = answer(category, profile, selector, part)
            return r[:8] + bytes((self.HELD.target_kind, 0, self.HELD.target_value)) + r[11:] if (category, selector) == (2, ButtonSlot.A.value) else r

        self.controller._answer = with_a_key
        self.shell._drafts.clear()
        self.read()
        self.assertEqual(self.draft.was("button_bindings", ButtonSlot.A), self.HELD)
        self.open_page("buttons")
        self.which = self.items("mvCombo", "page_scroll")[list(ButtonSlot).index(ButtonSlot.A)]

    def buttons_sent(self) -> list[bytes]:
        return [payload[7:11] for payload in self.sent_writes() if payload[5] == 0x02]

    def test_it_asks_before_replacing_it(self) -> None:
        other = self.SHOWN
        self.assertEqual(dpg.get_value(self.which), other)
        self.do(self.which, t("controller.back_paddles.target.B"))
        self.shell.apply_changes()
        self.assertEqual(self.sent_writes(), [])
        self.assertEqual(self.asked(), self.ASKS)
        self.do(APPLY_NO_RESTORE_POINT_CANCEL_BUTTON)
        self.assertEqual(self.sent_writes(), [])
        self.assertEqual(len(self.draft.changes()), 1)
        # It can also be picked again.
        self.do(self.which, other)
        self.assertEqual(self.draft.changes(), [])
        self.do(self.which, t("controller.back_paddles.target.B"))
        self.shell.apply_changes()
        self.do(APPLY_NO_RESTORE_POINT_CONTINUE_BUTTON)
        self.assertEqual(self.buttons_sent()[:1], [bytes((ButtonSlot.A.value, 1, 0, B.target_value))])

    ASKS = ["apply.macros.replaced", "apply.macros.undo"]

    def asked(self) -> list[str]:
        said = self.texts(APPLY_NO_RESTORE_POINT_MODAL)
        said = said if isinstance(said, str) else "\n".join(said)
        keys = ("apply.macros.replaced", "apply.macros.undo", "apply.front.replaced")
        return [key for key in keys if t(key, slots="A") in said]

    def load(self) -> None:
        saved = empty_snapshot(step_size=5, button_bindings={ButtonSlot.A: B})
        self.shell.wrapper_profile_store.load.return_value = WrapperProfile("Mine", saved)
        self.shell.load_saved_profile("Mine")

    def test_a_saved_profile_can_replace_it(self) -> None:
        self.load()
        self.assertIn(Change("button_bindings", ButtonSlot.A), self.draft.changes())
        self.shell.apply_changes()
        self.assertEqual(self.sent_writes(), [])
        self.assertEqual(self.asked(), self.ASKS)


class LoadedKeyTests(_PagesTestCase):
    def test_a_key_from_a_saved_profile_is_shown_and_can_be_picked_again(self) -> None:
        self.shell._drafts.clear()
        self.read()
        self.open_page("buttons")
        saved = empty_snapshot(button_bindings={ButtonSlot.A: A_KEY})
        self.shell.wrapper_profile_store.load.return_value = WrapperProfile("Mine", saved)
        self.shell.load_saved_profile("Mine")
        self.open_page("buttons")
        which = self.items("mvCombo", "page_scroll")[list(ButtonSlot).index(ButtonSlot.A)]
        self.assertEqual(dpg.get_value(which), "A key")
        self.do(which, t("controller.back_paddles.target.B"))
        self.assertEqual(self.draft.get("button_bindings", ButtonSlot.A), B)
        self.do(which, "A key")
        self.shell.apply_changes()
        sent = [payload[7:11] for payload in self.sent_writes() if payload[5] == 0x02]
        self.assertEqual(sent, [bytes((ButtonSlot.A.value, 2, 0, 4))])


class FrontButtonMacroTests(FrontButtonKeyTests):
    """A macro on a front button: it's shown, but couldn't be put back."""

    HELD = ButtonMapping(0x03, 0x00, 0x04)
    SHOWN = "Macro"
    ASKS = ["apply.front.replaced"]

    def test_a_saved_profile_can_replace_it(self) -> None:
        # It can't. The macro is left alone, and it says so.
        self.load()
        self.assertEqual(self.draft.changes(), [Change("step_size")])
        self.assertIn("A", self.shell.note()[0].split(":")[-1])


class FrontButtonStickTests(FrontButtonMacroTests):
    """A stick direction on a front button, which this app can't set yet."""

    HELD = ButtonMapping(0x01, 0x00, 4)
    SHOWN = "Left stick down"


class ProfilesPageTests(_PagesTestCase):
    def setUp(self) -> None:
        super().setUp()
        saved = WrapperProfile("Mine", READ)
        self.shell.wrapper_profile_store.list_profiles.return_value = [saved]
        self.shell.wrapper_profile_store.find.return_value = saved

    def menu_entries(self, label: str) -> list[int]:
        return [item for item in dpg.get_all_items() if dpg.get_item_label(item) == label]

    def test_a_page_leaves_no_menus_behind(self) -> None:
        for _ in range(3):
            self.open_page()
        self.assertEqual(len(self.menu_entries(t("footer.delete"))), 1)

    def test_a_card_tells_profiles_apart(self) -> None:
        self.assertEqual(summary(READ)[1:], ("Deadzones 0/4%, 0/4%", "1000 Hz"))
        self.assertIn("73", summary(READ)[0])
        self.assertEqual(summary(empty_snapshot()), ("", "", ""))

    def test_the_other_cards_are_filled_too(self) -> None:
        self.read()
        self.open_page()
        for number, step in enumerate(self.controller.steps, start=1):
            self.assertEqual(self.shell.glance(number).step_size, step)
            self.assertIn(t("page.profiles.step", step=step), self.texts())
        # The one that was shown keeps its card while the next one is read.
        self.shell.edit_controller_profile(1)
        self.assertEqual(self.shell.glance(3).step_size, 30)
        self.assertEqual(self.sent_writes(), [])

    def test_when_it_was_saved_last(self) -> None:
        profile = WrapperProfile("Mine", READ)
        profile.created_at = "2026-01-01T12:00:00+00:00"
        profile.last_modified_at = "2026-05-05T12:00:00+00:00"
        self.shell.wrapper_profile_store.list_profiles.return_value = [profile]
        self.open_page()
        self.assertIn("2026-05-05", self.texts())
        self.assertNotIn("2026-01-01", self.texts())

    def test_the_name_outlives_the_page_being_made_again(self) -> None:
        self.open_page()
        dpg.set_value(NAME_TAG, "Ranked")
        self.show(1)
        self.shell.open_page.refresh()
        self.assertEqual(dpg.get_value(NAME_TAG), "Ranked")
        self.shell.save_draft_as = MagicMock()
        self.do(SAVE_TAG)
        self.shell.save_draft_as.assert_called_once_with("Ranked")

    def test_only_a_controller_that_is_there_can_switch(self) -> None:
        self.controller.in_use = 0
        self.show(1)
        self.open_page()
        self.show(2)
        self.shell.open_page.refresh()
        use = dpg.get_item_configuration(USE_TAG)
        self.assertEqual((use["show"], use["label"]), (True, t("controller_profiles.use", number=2)))
        self.shell.device_service.state.connection_state = "no_device"
        self.shell.open_page.refresh()
        self.assertFalse(dpg.get_item_configuration(USE_TAG)["show"])

    def test_no_other_question_can_be_opened_while_one_may_be_coming(self) -> None:
        # Apply could have to ask something at the end, and two at once never show.
        self.open_page()
        leading = [
            b for b in self.items("mvButton")
            if dpg.get_item_label(b) in (t("page.profiles.more"), t("page.profiles.choose"))
        ]
        self.assertEqual(len(leading), 2)
        for busy in (True, False):
            self.shell._hid_job_in_flight = busy
            self.shell.open_page.refresh()
            for button in leading:
                self.assertEqual(dpg.is_item_enabled(button), not busy)

    def test_replacing_a_saved_profile_asks_first(self) -> None:
        self.open_page()
        replace_it = t("page.profiles.replace", number=self.shell.edited_profile)
        self.do(self.menu_entries(replace_it)[0])
        store = self.shell.wrapper_profile_store
        store.save.assert_not_called()
        self.do(f"{REPLACE_PROFILE_MODAL}_yes")
        store.save.assert_called_once()
        self.assertEqual(store.save.call_args.args[0].name, "Mine")


class AroundThePageTests(_PagesTestCase):
    def test_every_page_has_its_pictures(self) -> None:
        made = set(render_pictures.pages())
        self.assertEqual({path.stem for path in pictures.folder().glob("*.png")}, made)
        views = [section for section in SECTIONS if section != "sticks"]
        for name in (
            *(f"i-{section}" for group in self.shell.MENU for section in group),
            *(f"{theme}-{view}" for theme in ("dark", "light")
              for view in (*views, "sticks-left", "sticks-right")),
        ):
            self.assertIn(name, made)

    def test_a_missing_picture_is_no_problem(self) -> None:
        with patch.object(pictures, "folder", return_value=pictures.folder() / "none"):
            self.open_page("rumble")
        self.assertEqual(len(self.items("mvSliderInt")), 4)

    def test_the_bar_offers_what_makes_sense(self) -> None:
        self.shell._dpg_context_ready = True
        with dpg.window() as window:
            frame.build_bar(self.shell)
        self.addCleanup(dpg.delete_item, window)
        shown = lambda tag: dpg.get_item_configuration(tag)["show"]  # noqa: E731
        for edited in (False, True):
            if edited:
                self.draft.put("step_size", 1)
            frame.refresh_bar(self.shell)
            self.assertEqual(
                [shown(tag) for tag in (frame.APPLY_TAG, frame.DISCARD_TAG, frame.READ_TAG)],
                [edited, edited, not edited],
            )

    def test_the_picture_keeps_its_size_within_limits(self) -> None:
        self.assertEqual([frame.hero_height(h) for h in (300, 700, 2000)], [170, 252, 300])
        self.assertEqual(frame.column_width(5000), frame.PAGE_WIDTH)
        self.assertGreater(frame.column_width(10), 0)

    def test_profiles_are_named_after_the_one_in_use(self) -> None:
        shell = SimpleNamespace(profile_in_use=3)
        names = frame.profile_names(shell)
        self.assertEqual(len(set(names)), 4)
        self.assertEqual(names[2], t("page.profiles.in_use", number=3))


if __name__ == "__main__":
    unittest.main()
