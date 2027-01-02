"""The Live Input page: what Windows gets from the controller right now."""

from __future__ import annotations

import unittest
from dataclasses import replace
from unittest.mock import MagicMock

import dearpygui.dearpygui as dpg

from tests.r2_shell_test_helpers import make_shell
from zd_app.i18n import set_locale, t
from zd_app.services.settings_service import ControllerButtonTarget
from zd_app.services.xinput_poll_service import XInputPollService, XInputSnapshot
from zd_app.ui.screens import live_input

NONE = XInputSnapshot.disconnected()
PRESSED = replace(
    NONE, connected=True, slot=1, buttons=frozenset({ControllerButtonTarget.A}),
    right_trigger=255, left_stick_x=-32768, left_stick_y=0, right_stick_x=0, right_stick_y=32767,
)


class LiveInputTests(unittest.TestCase):
    def setUp(self) -> None:
        dpg.create_context()
        self.addCleanup(dpg.destroy_context)
        set_locale("en")
        self.service = MagicMock(
            spec=XInputPollService, active_slot=None, selection_mode="auto",
            **{"get_snapshot.return_value": NONE},
        )
        self.shell = make_shell()
        self.shell._xinput_poll_service = self.service
        with dpg.window() as self.window:
            live_input.build(self.shell, self.window)

    def see(self, now: XInputSnapshot) -> None:
        self.service.get_snapshot.return_value = now
        live_input.refresh(self.shell)

    def shown(self, *parts: str) -> bool:
        return dpg.get_item_configuration("live_input_" + "_".join(parts))["show"]

    def test_it_shows_sticks_triggers_and_buttons(self) -> None:
        self.see(PRESSED)
        self.assertEqual(dpg.get_value(live_input.STATE_TAG), t("live_input.reading", number=2))
        for side, x, y in (("left", "-100.0", "+0.0"), ("right", "+0.0", "+100.0")):
            self.assertEqual(
                dpg.get_value(f"live_input_{side}_values"), t("live_input.stick", x=x, y=y)
            )
        # Up on the stick is up on the screen.
        x, y = dpg.get_item_configuration("live_input_right_dot")["center"][:2]
        self.assertEqual((round(x), round(y)), (100, 8))
        pulled = [dpg.get_value(f"live_input_{side}_pulled") for side in live_input.SIDES]
        self.assertEqual(pulled, ["0%", "100%"])
        pressed = [b.name for b in live_input.BUTTONS if self.shown(b.name, "pressed")]
        self.assertEqual(pressed, ["A"])
        self.see(NONE)
        self.assertEqual(dpg.get_value(live_input.STATE_TAG), t("live_input.none"))
        self.assertEqual(dpg.get_value("live_input_left_values"), "")
        self.assertFalse(self.shown("A", "pressed"))
        self.see(XInputSnapshot.disconnected(dll_available=False))
        self.assertEqual(dpg.get_value(live_input.STATE_TAG), t("live_input.unavailable"))

    def test_which_controller_can_be_picked(self) -> None:
        pick = dpg.get_item_callback(live_input.PLAYER_TAG)
        auto, *players = dpg.get_item_configuration(live_input.PLAYER_TAG)["items"]
        pick(None, players[2])
        self.service.select_slot.assert_called_once_with(2)
        pick(None, auto)
        self.service.select_auto.assert_called_once_with()

    def test_it_reads_only_while_the_page_is_open(self) -> None:
        self.service.start.assert_called_once_with()
        live_input.refresh(self.shell)
        self.service.stop.assert_not_called()
        dpg.delete_item(self.window)
        live_input.refresh(self.shell)
        self.service.stop.assert_called_once_with()

    def test_nothing_is_started_before_the_page_was_ever_open(self) -> None:
        shell = make_shell()
        live_input.refresh(shell)
        self.assertIsNone(shell.started_xinput_poll_service)


if __name__ == "__main__":
    unittest.main()
