"""What the pages show, and what can be saved, around a read and an Apply."""

from __future__ import annotations

import unittest
from dataclasses import replace
from unittest.mock import patch

import dearpygui.dearpygui as dpg

from tests.r2_shell_test_helpers import empty_snapshot
from tests.test_apply_changes import AppCase, start
from zd_app.i18n import SUPPORTED_LOCALES, set_locale, t
from zd_app.services.settings_service import PollingRate
from zd_app.ui.curves import PRESETS_8POINT
from zd_app.ui.pages import frame
from zd_app.ui.pages.page import SECTIONS


class ControllerReadbackStateTests(AppCase):
    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(set_locale, "en")
        self.shell.wrapper_profile_store.find.return_value = None
        self.saved = self.shell.wrapper_profile_store.save_new

    def items(self, kind: str, parent: int | str = "content_region") -> list[int]:
        """Everything of that kind on the page, from top to bottom."""

        found = []
        for children in dpg.get_item_children(parent).values():
            for item in children:
                if dpg.get_item_type(item) == f"mvAppItemType::{kind}":
                    found.append(item)
                found += self.items(kind, item)
        return found

    def texts(self) -> str:
        return "\n".join(dpg.get_value(item) for item in self.items("mvText"))

    def step_slider(self) -> int:
        return next(
            item for item in self.items("mvSliderInt")
            if dpg.get_item_configuration(item)["min_value"] == 1
        )

    def drag(self, item: int, value: int) -> None:
        dpg.set_value(item, value)
        dpg.get_item_callback(item)(item, value)

    def save_profile(self, name: str = "Mine"):
        """What was saved, or None if it was refused."""

        self.saved.reset_mock()
        self.shell.save_draft_as(name)
        return self.saved.call_args.args[0].snapshot if self.saved.called else None

    def test_while_it_applies_nothing_is_saved_and_then_the_new_values_are(self) -> None:
        self.drag(self.step_slider(), 147)
        self.apply()
        while self.jobs:
            self.assertIsNone(self.save_profile())
            self.assertIn(t("apply.busy"), self.shell.note()[0])
            self.run_job()
        self.assertEqual(self.changes(), [])
        self.assertEqual(self.save_profile(), replace(start(), step_size=147))

    def test_the_bar_says_what_is_going_on_in_every_language(self) -> None:
        self.put(147, "step_size")
        self.apply()
        for said in (t("apply.changes.saving"), t("apply.changes.sending", number=1)):
            self.assertEqual(self.shell.note()[0], said)
            key = self.shell._apply_status_message.key
            for locale in SUPPORTED_LOCALES:
                with self.subTest(key, locale=locale):
                    set_locale(locale)
                    # Neither that it worked nor that it didn't.
                    self.assertEqual(self.shell.note()[0], t(key, number=1))
            set_locale("en")
            self.run_job()

    def test_every_polling_rate_ends_up_on_the_page(self) -> None:
        self.shell.switch_screen("connection")
        for rate in PollingRate:
            with self.subTest(rate):
                self.controller.held = start(
                    polling_rate=next(other for other in PollingRate if other is not rate)
                )
                self.read()
                self.put(rate, "polling_rate")
                self.apply()
                self.run_jobs()
                self.assertEqual(self.controller.sent[-1], ("polling_rate", rate))
                self.assertEqual(self.shell.draft.was("polling_rate"), rate)
                self.assertEqual(self.changes(), [])
                self.assertEqual(self.save_profile().polling_rate, rate)

    def test_a_page_built_again_while_sending_ends_up_with_the_new_value(self) -> None:
        # Otherwise the next edit would send the older one along.
        self.drag(self.step_slider(), 147)
        self.apply()
        for _ in range(2):
            self.shell.rebuild_current_screen()
            self.assertEqual(dpg.get_value(self.step_slider()), 147)
            self.run_job()
        self.assertEqual(dpg.get_value(self.step_slider()), 147)
        self.shell.rebuild_current_screen()
        self.assertEqual(dpg.get_value(self.step_slider()), 147)
        self.assertEqual(self.changes(), [])

    def test_what_was_sent_but_not_read_again_is_not_shown_with_its_value_from_before(self) -> None:
        self.put(147, "step_size")
        self.apply()
        self.run_job()
        with patch.object(
            self.controller, "get_all_settings",
            side_effect=lambda: replace(self.controller.held, step_size=None),
        ), patch.object(self.controller, "get_step_size", return_value=None):
            self.run_jobs()
        self.assertEqual(self.controller.held.step_size, 147)
        self.assertNotEqual(self.shell.draft.was("step_size"), 146)
        self.shell.discard_changes()
        self.assertNotEqual(self.save_profile().step_size, 146)

    def test_a_failed_read_stops_offering_the_earlier_values(self) -> None:
        self.put(147, "step_size")
        self.controller.silent = True
        self.shell.refresh_from_controller()
        self.run_jobs()
        self.assertIsNone(self.shell.last_controller_snapshot)
        self.assertIsNone(self.shell.draft)
        self.assertEqual(self.items("mvSliderInt"), [])
        self.assertIsNone(self.save_profile())
        self.shell.apply_changes()
        self.assertEqual(self.jobs, [])
        # The edit is still there once it can be read.
        self.controller.silent = False
        self.read()
        self.assertEqual(dpg.get_value(self.step_slider()), 147)

    def test_a_read_that_found_nothing_is_a_failed_one(self) -> None:
        self.controller.held = empty_snapshot()
        self.shell._tick_settings_service_tasks(1.0)
        self.run_jobs()
        self.assertIsNone(self.shell.draft)
        self.assertIsNone(self.save_profile())
        self.assertIn(t("page.state.silent"), self.texts())

    def test_a_failed_first_read_is_not_presented_as_still_reading(self) -> None:
        self.plug("zd-unit-b")
        reading = t("page.state.reading", number=1)
        self.controller.silent = True
        self.shell._tick_settings_service_tasks(1.0)
        self.assertIn(reading, self.texts())
        self.assertEqual(self.items("mvSliderInt"), [])
        self.run_jobs()
        self.assertNotIn(reading, self.texts())
        self.assertIn(t("page.state.silent"), self.texts())
        self.assertIn(self.shell.last_snapshot_status, self.texts())

    def test_the_first_read_fills_in_the_page(self) -> None:
        self.plug("zd-unit-b")
        self.shell._tick_settings_service_tasks(1.0)
        self.assertEqual(self.items("mvDragPoint"), [])
        self.run_jobs()
        self.assertEqual(len(self.items("mvDragPoint")), len(PRESETS_8POINT["Linear"]))
        self.assertEqual(dpg.get_value(self.step_slider()), 146)
        self.assertNotIn(t("page.state.reading", number=1), self.texts())

    def test_without_a_controller_there_are_no_values_and_no_word_about_another_one(self) -> None:
        self.put(147, "step_size")
        self.plug(None)
        for section in SECTIONS[1:]:
            with self.subTest(section):
                self.shell.switch_screen(section)
                self.assertIn(t("page.state.none"), self.texts())
                self.assertNotIn(t("page.state.other"), self.texts())
                for kind in ("mvSliderInt", "mvDragPoint", "mvColorEdit"):
                    self.assertEqual(self.items(kind), [])
        self.assertFalse(dpg.get_item_configuration(frame.APPLY_TAG)["show"])
        self.apply()
        self.assertEqual((self.jobs, self.controller.sent), ([], []))
        self.assertIsNone(self.save_profile())

    def test_typed_values_stay_in_range(self) -> None:
        # Ctrl+click on a slider takes any number otherwise.
        for section in SECTIONS[1:]:
            self.shell.switch_screen(section)
            for kind in ("mvSliderInt", "mvInputInt"):
                for item in self.items(kind):
                    with self.subTest(section, item=kind):
                        about = dpg.get_item_configuration(item)
                        if kind == "mvSliderInt":
                            self.assertTrue(about["clamped"])
                        else:
                            self.assertTrue(about["min_clamped"] and about["max_clamped"])
                        self.assertLess(about["min_value"], about["max_value"])


if __name__ == "__main__":
    unittest.main()
