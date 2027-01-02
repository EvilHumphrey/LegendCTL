"""The list of what Apply would change."""

from __future__ import annotations

import unittest
from dataclasses import replace

import dearpygui.dearpygui as dpg

from tests.test_apply_changes import _LIGHT, _MACRO, _TO_B, EDITS, AppCase, start
from tests.test_pages import A_KEY
from zd_app import i18n
from zd_app.services.button_binding_formatting import format_slot_names
from zd_app.services.restore_field_formatting import describe_macro
from zd_app.services.settings_service import (
    BackPaddleBinding,
    ButtonSlot,
    ControllerButtonTarget,
    LightingMode,
    LightingZone,
    MacroSlot,
    SensitivityAnchor,
    StickDeadzones,
)
from zd_app.ui.curves import PRESETS_8POINT
from zd_app.ui.draft import Draft
from zd_app.ui.pages import frame
from zd_app.ui.pages.changes import CHANGES_MODAL, rows


class RowTests(unittest.TestCase):
    def setUp(self) -> None:
        i18n.set_locale("en")
        self.addCleanup(i18n.set_locale, "en")

    def listed(self, *edits, read=None) -> list[tuple]:
        draft = Draft(read or start())
        for field, slot, value in edits:
            draft.put(field, value, slot)
        return [tuple(row) for row in rows(draft)]

    def test_only_the_parts_that_change_are_listed(self) -> None:
        light = replace(_LIGHT, mode=LightingMode.FADE, brightness_byte=255)
        points = tuple(SensitivityAnchor(n, n) for n in (0, 9, 20, 30, 40, 50, 60, 100))
        for edit, expected in (
            (("deadzones", None, StickDeadzones(5, 2, 3, 0)), [
                ("Left stick: Center deadzone", "1%", "5%"),
                ("Right stick: Outer deadzone", "4%", "0%"),
            ]),
            (("step_size", None, 1), [("Step size", "146", "1")]),
            (EDITS[0], [("Polling rate", "8000 Hz", "1000 Hz")]),
            (EDITS[4], [
                ("Left stick: Flip left and right", "On", "Off"),
                ("Left stick: Flip up and down", "Off", "On"),
            ]),
            (EDITS[8], [
                ("Left trigger: Starts at", "13%", "31%"), ("Left trigger: Full at", "77%", "32%"),
                ("Left trigger: Travel", "Long", "Short"),
            ]),
            (EDITS[6], [("Left stick: Curve", "Linear", "Smooth")]),
            (("sensitivity_left_8point", None, points), [
                ("Left stick: Curve", "Linear",
                 "0/0  9/9  20/20  30/30  40/40  50/50  60/60  100/100"),
            ]),
            (("button_bindings", ButtonSlot.B, _TO_B), [("Buttons: B", "A", "B")]),
            (("back_paddle_bindings", MacroSlot.M1, BackPaddleBinding(None)), [
                ("Extra buttons: M1", "A", "Unbound"),
            ]),
            (("lighting_zones", LightingZone.HOME, light), [
                ("Home button: Effect", "Always On", "Fade"),
                ("Home button: Brightness", "20%", "100%"),
            ]),
        ):
            with self.subTest(edit=edit):
                self.assertEqual(self.listed(edit), expected)

    def test_two_values_never_read_the_same(self) -> None:
        dark = replace(_LIGHT, light_on=False)
        for read, edit in (
            (start(), ("lighting_zones", LightingZone.HOME, replace(_LIGHT, brightness_byte=51))),
            (start(lighting_zones=dict.fromkeys(LightingZone, dark)),
             ("lighting_zones", LightingZone.HOME, replace(_LIGHT, mode=LightingMode.OFF))),
            (start(back_paddle_bindings=dict.fromkeys(MacroSlot, _MACRO)),
             ("back_paddle_bindings", MacroSlot.M1, replace(
                 _MACRO, macro=replace(_MACRO.macro, loop=False)))),
            (start(), ("back_paddle_bindings", MacroSlot.M1, BackPaddleBinding(
                ControllerButtonTarget.A, 25, 300))),
            (start(), ("back_paddle_bindings", MacroSlot.M1, BackPaddleBinding(
                ControllerButtonTarget.A, 25, 0))),
        ):
            with self.subTest(edit=edit):
                (row,) = self.listed(edit, read=read)
                self.assertNotEqual(row[1], row[2])

    def test_every_edit_is_listed_in_every_language(self) -> None:
        for locale in ("en", "zh-CN", "ko"):
            i18n.set_locale(locale)
            listed = self.listed(*EDITS[:13])
            self.assertEqual(len({name for name, _was, _now in listed}), len(listed))
            self.assertNotIn("[", "".join("".join(row) for row in listed))
            for _name, was, now in listed:
                self.assertNotEqual(was, now)

    def test_a_list_of_names_reads_as_one_in_every_language(self) -> None:
        for locale, between in (("en", ", "), ("ko", ", "), ("zh-CN", "\u3001")):
            i18n.set_locale(locale)
            self.assertEqual(i18n.listed(["M1", "M2"]), f"M1{between}M2")
            self.assertEqual(format_slot_names(["M1", "M2"]), f"M1{between}M2")
            self.assertEqual(
                format_slot_names(["UP", "LM"]),
                i18n.t("controller.back_paddles.target.UP") + between + "LM",
            )
            self.assertIn(between, describe_macro(_MACRO.macro))

    def test_what_is_not_known_says_so(self) -> None:
        key = start(button_bindings={ButtonSlot.A: A_KEY})
        self.assertEqual(
            self.listed(("button_bindings", ButtonSlot.A, _TO_B), read=key),
            [("Buttons: A", "A key", "B")],
        )
        draft = Draft(start())
        draft.put("step_size", 1)
        draft.read_again(start(step_size=None), wrote=True)
        self.assertEqual([tuple(row) for row in rows(draft)], [("Step size", "Couldn't read this", "1")])

    def test_what_is_set_back_while_it_is_sent_is_listed(self) -> None:
        draft = Draft(start())
        was = draft.get("deadzones")
        draft.put("deadzones", StickDeadzones(9, 9, 9, 9))
        draft.sending(draft.to_send())
        draft.put("deadzones", was)
        self.assertEqual(len(rows(draft)), 1)


class WindowTests(AppCase):
    def open_it(self) -> None:
        dpg.get_item_callback(frame.CHANGES_TAG)(
            0, None, dpg.get_item_user_data(frame.CHANGES_TAG)
        )

    def test_it_opens_from_the_bar_and_sends_nothing(self) -> None:
        frame.refresh_bar(self.shell)
        self.assertFalse(dpg.get_item_configuration(frame.CHANGES_TAG)["show"])
        self.put(90, "step_size")
        frame.refresh_bar(self.shell)
        self.assertTrue(dpg.get_item_configuration(frame.CHANGES_TAG)["show"])
        self.open_it()
        self.assertTrue(dpg.does_item_exist(CHANGES_MODAL))
        self.assertEqual(self.controller.sent, [])
        self.plug("zd-unit-b")
        self.assertFalse(dpg.does_item_exist(CHANGES_MODAL))

    def test_it_does_not_open_without_changes(self) -> None:
        self.open_it()
        self.assertFalse(dpg.does_item_exist(CHANGES_MODAL))

    def test_it_closes(self) -> None:
        self.put(90, "step_size")
        self.open_it()
        (button,) = [
            item for item in dpg.get_item_children(CHANGES_MODAL, 1)
            if dpg.get_item_type(item) == "mvAppItemType::mvButton"
        ]
        dpg.get_item_callback(button)()
        self.assertFalse(dpg.does_item_exist(CHANGES_MODAL))
        self.assertEqual(len(self.changes()), 1)
