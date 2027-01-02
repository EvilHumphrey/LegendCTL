"""The Stick Check page: what it shows, asks the controller and saves."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import dearpygui.dearpygui as dpg

from tests.r2_shell_test_helpers import make_shell
from tests.test_stick_check import RECORD, SETTINGS, _Pads
from zd_app import i18n
from zd_app.services.module_passport import ModulePassportService
from zd_app.services.settings_service import ControllerInfo, PollingRate, StickDeadzones
from zd_app.services.stick_check.check import STEPS, Phase, SettingsAsk, StickCheck
from zd_app.services.stick_check.sampling import Sample
from zd_app.storage.module_passport_models import ModuleFingerprint
from zd_app.storage.stick_check_models import CheckSettings, Releases, Rest
from zd_app.ui.screens import stick_check as page


class _Controller:
    """The three settings the page asks for."""

    profile = 0

    def __init__(self) -> None:
        self.step_size = 1
        self.info = ControllerInfo("1.24", 0)

    def read_info(self):
        return self.info

    def get_polling_rate(self):
        return PollingRate.HZ_8000

    def get_step_size(self):
        return self.step_size

    def get_deadzones(self):
        return StickDeadzones(left_center=0, left_outer=4, right_center=2, right_outer=6)


class StickCheckScreenTests(unittest.TestCase):
    def setUp(self) -> None:
        i18n.set_locale("en")
        dpg.create_context()
        self.addCleanup(dpg.destroy_context)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.controller = _Controller()
        self.pads = _Pads(0)
        self.shell = shell = make_shell(settings_service=self.controller)
        shell.stick_check = self.check = StickCheck(self.pads)
        shell.module_passport_service = self.modules = ModulePassportService(base_dir=self.folder)
        state = shell.device_service.state
        state.connection_state = "connected"
        state.device_class = "zd_ultimate_legend"
        state.stable_identifier = "zd-unit-a"
        shell._observe_controller_presence()
        shell.current_screen = "stick_check"
        shell._dpg_context_ready = True
        with dpg.window():
            dpg.add_child_window(tag="content_region")
        self.jobs: list = []
        shell._hid_executor = lambda job, deliver: self.jobs.append((job, deliver))
        shell.rebuild_current_screen()

    # ------------------------------------------------------------------

    def _run_job(self) -> None:
        job, deliver = self.jobs.pop()
        deliver(job())
        self.shell._drain_hid_job_completions()

    def _tick(self) -> None:
        page.tick(self.shell)

    def _click(self, tag: str) -> None:
        self.assertTrue(dpg.get_item_configuration(tag)["enabled"], tag)
        callback = dpg.get_item_callback(tag)
        callback(*(tag, None, dpg.get_item_user_data(tag))[: callback.__code__.co_argcount])

    def _text(self) -> str:
        found, todo = [], ["content_region"]
        while todo:
            item = todo.pop()
            kind = dpg.get_item_type(item)
            if kind.endswith(("mvText", "mvInputText", "mvCombo")):
                found.append(str(dpg.get_value(item)))
            found.append(dpg.get_item_label(item) or "")
            for children in reversed(dpg.get_item_children(item).values()):
                todo.extend(reversed(children))
        return "\n".join(text for text in found if text)

    def _finish(self, record=RECORD, *, settings=SETTINGS) -> None:
        """Every step is over, with the same figures on both sides."""

        check = self.check
        check.start(0)
        check._over = set(range(len(STEPS)))
        check._found = {
            (side, part): getattr(record, part)
            for side in ("left", "right") for part in ("rest", "releases", "circle", "trigger")
        }
        check._last = dict.fromkeys(("left", "right"), (1, record.measured_at_utc))
        check._measured = 1
        check._settings = [
            SettingsAsk(n, {"left": settings, "right": settings}, alone=True) for n in (0, 1)
        ]
        page._page(self.shell).asked_at = 1
        check.phase = Phase.DONE
        self.shell.rebuild_current_screen()

    # ------------------------------------------------------------------

    def test_settings_of_another_profile_are_not_read_for_it(self) -> None:
        # The sticks go by the profile the controller uses, not the one shown here.
        self.assertEqual(page._ask_settings(self.controller)["left"].step_size, 1)
        for self.controller.info in (ControllerInfo("1.24", 2), ControllerInfo("1.24", None), None):
            with self.subTest(info=self.controller.info):
                self.assertEqual(
                    page._ask_settings(self.controller), dict.fromkeys(page.SIDES, CheckSettings())
                )

    def test_they_are_asked_for_again_if_something_was_in_the_way(self) -> None:
        self._click(page.START)
        with patch.object(self.shell, "_run_hid_job", return_value=False):
            self._tick()
        self.assertEqual(self.jobs, [])
        self._tick()
        self.assertEqual(len(self.jobs), 1)

    def test_a_check_reads_the_settings_first_and_sends_nothing(self) -> None:
        self._click(page.START)
        self.assertEqual(self.check.phase, Phase.READY)
        self._tick()
        self.assertEqual(len(self.jobs), 1)
        self.assertFalse(dpg.get_item_configuration(page.BEGIN)["enabled"])
        self._run_job()
        self._tick()
        self.assertEqual(self.jobs, [])
        (ask,) = self.check._settings
        self.assertEqual(ask.after, 0)
        self.assertEqual(
            ask.answer, {"left": CheckSettings(8000, 1, 0, 4), "right": CheckSettings(8000, 1, 2, 6)}
        )
        self._click(page.BEGIN)
        self.assertTrue(self.check.sampling)
        self._tick()
        self._click(page.STOP)
        self.assertFalse(self.check.sampling)
        self._tick()
        self.assertTrue(dpg.does_item_exist(page.BEGIN))

    def test_the_settings_are_read_again_at_the_end(self) -> None:
        self._click(page.START)
        self._tick()
        self._run_job()
        for index, step in enumerate(STEPS[:-1]):
            self._tick()
            self.assertEqual(self.check.step, index)
            self.assertIn(i18n.t(f"stick_check.step.{step.key}.how"), self._text())
            self._click(page.SKIP)
        self._tick()
        self.assertEqual(self.jobs, [])
        # Something was measured in the last one.
        self._measured(RECORD.trigger)
        self.assertEqual(self.check.phase, Phase.DONE)
        self.assertEqual(len(self.jobs), 1)
        # Saved now, it wouldn't have them.
        self.assertFalse(dpg.get_item_configuration(page.side_tag("save", "left"))["enabled"])
        self._run_job()
        self._tick()
        self.assertTrue(dpg.get_item_configuration(page.side_tag("save", "left"))["enabled"])
        self.assertEqual(self.check.record("left").settings, CheckSettings(8000, 1, 0, 4))

    def _measured(self, figures) -> None:
        """The step that's up gave these for both sides."""

        self.check.phase = Phase.MEASURING
        self.check._measuring = type("Done", (), {"is_alive": lambda _self: False})()
        self.check._results = {"left": figures, "right": figures}
        self._tick()

    def _check_up_to(self, steps: int) -> None:
        self._click(page.START)
        self._tick()
        self._run_job()
        for figures in (RECORD.rest, RECORD.releases, RECORD.circle, RECORD.circle, RECORD.trigger)[:steps]:
            self._measured(figures)

    def test_they_are_read_at_the_end_also_if_the_last_step_is_skipped(self) -> None:
        self._check_up_to(4)
        self.assertEqual(self.jobs, [])
        self._click(page.SKIP)
        self.assertEqual(self.check.phase, Phase.DONE)
        self._tick()
        self._run_job()
        self._tick()
        self.assertEqual(self.check.record("left").settings, CheckSettings(8000, 1, 0, 4))
        self.assertEqual(self.jobs, [])

    def test_a_setting_changed_before_a_step_is_done_over_is_noticed(self) -> None:
        self._check_up_to(5)
        self._run_job()
        self._tick()
        self.assertEqual(self.check.record("left").settings.step_size, 1)
        self.controller.step_size = 255
        self._click("stick_check_again_rest")
        self._measured(RECORD.rest)
        self._run_job()
        self._tick()
        self.assertEqual(self.check.record("left").settings, CheckSettings())

    def test_an_answer_that_comes_too_late_does_not_count(self) -> None:
        with patch.object(page.time, "monotonic", return_value=100.0) as clock:
            self._click(page.START)
            self._tick()
            clock.return_value = 106.0
            self._tick()
            # The step can begin now, so these may be from after a change.
            self.assertTrue(dpg.get_item_configuration(page.BEGIN)["enabled"])
            self._run_job()
        self.assertEqual([ask.answer for ask in self.check._settings], [None])

    def test_the_time_it_could_not_be_asked_counts_too(self) -> None:
        # Busy all along, and a later answer is about the side done over only.
        self._check_up_to(4)
        with patch.object(page.time, "monotonic", return_value=100.0) as clock:
            self.shell._hid_job_in_flight = True
            self._click(page.SKIP)
            self._tick()
            clock.return_value = 106.0
            self._tick()
            self.shell._hid_job_in_flight = False
            self.assertEqual(self.jobs, [])
            self._click("stick_check_again_right_circle")
            self.check._results = {"right": RECORD.circle}
            self.check.phase = Phase.MEASURING
            self._tick()
            self._run_job()
        self.assertEqual(self.check.record("right").settings, CheckSettings(8000, 1, 2, 6))
        self.assertEqual(self.check.record("left").settings, CheckSettings())

    def test_an_answer_from_before_it_was_asked_again_does_not_count(self) -> None:
        self._check_up_to(4)
        with patch.object(page.time, "monotonic", return_value=100.0) as clock:
            self._click(page.SKIP)
            self._tick()
            clock.return_value = 106.0  # Still reading, but it didn't wait for that.
            self._tick()
            self._click("stick_check_again_right_circle")
            self.check._results = {"right": RECORD.circle}
            self.check.phase = Phase.MEASURING
            self._tick()
            self._run_job()
            self._tick()
            self._run_job()
        self.assertEqual(self.check.record("right").settings, CheckSettings(8000, 1, 2, 6))
        self.assertEqual(self.check.record("left").settings, CheckSettings())

    def test_it_says_which_side_is_still_missing(self) -> None:
        self._check_up_to(1)
        for left, right, name in (
            (None, None, None), (RECORD.releases, None, "right"),
            (None, None, "right"), (RECORD.releases, None, "right"),
        ):
            self.check.phase = Phase.MEASURING
            self.check._results = {"left": left, "right": right}
            self._tick()
            text = self._text()
            self.assertIn(i18n.t("stick_check.step.releases.missed"), text)
            for side in ("left", "right"):
                self.assertEqual(
                    i18n.t("stick_check.missed_one", name=i18n.t(f"stick_check.stick.{side}")) in text,
                    side == name,
                )

    def test_a_controller_plugged_in_while_asking_is_noticed(self) -> None:
        for when in ("before", "while asking"):
            with self.subTest(when):
                self.pads.slots = (0,)
                page._on_start(self.shell)
                if when == "before":
                    self.pads.slots = (0, 1)
                self._tick()
                self.pads.slots = (0, 1)
                if when == "before":
                    self.assertEqual(self.jobs, [])
                else:
                    self._run_job()
                self.assertFalse(self.check.only_controller)

    def test_saved_is_only_said_of_what_was_saved(self) -> None:
        saved = i18n.t("stick_check.saved")
        save = page.side_tag("save", "left")
        self.modules.assign("left", "First")
        self._finish()
        self._click(save)
        self.assertIn(saved, self._text())
        # Another module has nothing saved yet.
        dpg.set_value(page.side_tag("other_name", "left"), "Second")
        self._click(page.side_tag("other_save", "left"))
        self.assertNotIn(saved, self._text())
        self.assertTrue(dpg.does_item_exist(save))
        self._click(save)
        self.assertEqual(self.modules.get("left").checks, (RECORD,))
        self.assertFalse(dpg.does_item_exist(save))
        # Nor has a step that was done over.
        self.check._found[("left", "rest")] = Rest(0.3, 0.0, 0.0, False)
        self.shell.rebuild_current_screen()
        self.assertNotIn(saved, self._text())
        self.assertTrue(dpg.does_item_exist(save))
        self._click(save)
        self.assertIn(saved, self._text())
        self.assertEqual(len(self.modules.get("left").checks), 2)

    def test_the_drawing_stays_open_where_the_stick_did_not_get(self) -> None:
        note = i18n.t("stick_check.note.circle_gap")
        whole = replace(RECORD.circle, outline=(1.0,) * 72)
        gap = replace(RECORD.circle, outline=(None,) * 7 + (1.0,) * 65)
        self.assertEqual(len(page._edge(whole.outline)), 72)
        lines = page._edge(gap.outline)
        self.assertEqual(len(lines), 64)
        # Each one is a single five-degree step.
        self.assertLess(max(abs(a[0] - b[0]) + abs(a[1] - b[1]) for a, b in lines), 12)
        self._finish(replace(RECORD, circle=whole))
        self.assertNotIn(note, self._text())
        self._finish(replace(RECORD, circle=gap))
        self.assertIn(note, self._text())

    def test_settings_asked_for_by_an_earlier_check_are_not_used(self) -> None:
        self._click(page.START)
        self._tick()
        page._on_start(self.shell)
        self._run_job()
        self.assertEqual([ask for ask in self.check._settings if ask.answer], [])
        self._tick()
        self._run_job()
        self.assertEqual(len(self.check._settings), 1)

    def test_it_only_asks_the_controller_it_listens_to(self) -> None:
        state = self.shell.device_service.state
        for why in ("two controllers", "another kind", "swapped while asking", "its answer failed"):
            with self.subTest(why):
                self.pads.slots = (0, 1) if why == "two controllers" else (0,)
                state.device_class = "generic_xinput" if why == "another kind" else "zd_ultimate_legend"
                self.shell._observe_controller_presence()
                with patch.object(self.shell, "selected_xinput_user_index", return_value=0):
                    page._on_start(self.shell)
                if why == "its answer failed":
                    self.controller.get_step_size = None
                self._tick()
                if self.jobs:
                    self.assertIn(why, ("swapped while asking", "its answer failed"))
                    if why == "swapped while asking":
                        state.stable_identifier = "zd-unit-b"
                        self.shell._observe_controller_presence()
                        self._run_job()
                        self.assertEqual([ask for ask in self.check._settings if ask.answer], [])
                    else:
                        job, deliver = self.jobs.pop()
                        deliver(RuntimeError("gone"))
                        self.shell._drain_hid_job_completions()
                        self.assertEqual([ask for ask in self.check._settings if ask.answer], [])
                self._tick()
                self.assertTrue(dpg.get_item_configuration(page.BEGIN)["enabled"])

    def test_a_busy_controller_doesnt_hold_it_up_for_long(self) -> None:
        self.shell._hid_job_in_flight = True
        with patch.object(page.time, "monotonic", return_value=100.0) as clock:
            self._click(page.START)
            self._tick()
            self.assertFalse(dpg.get_item_configuration(page.BEGIN)["enabled"])
            clock.return_value = 106.0
            self._tick()
            self.assertTrue(dpg.get_item_configuration(page.BEGIN)["enabled"])
            self.shell._hid_job_in_flight = False
            self._tick()
        self.assertEqual(self.jobs, [])

    def test_the_drawing_follows_the_sticks(self) -> None:
        self.check.start(0)
        self.shell.rebuild_current_screen()
        self.pads.sample = Sample(1, left_x=32767, left_y=0, right_x=0, right_y=-32767)
        self.check.begin()
        self._tick()
        self._tick()
        dots = [dpg.get_item_configuration(page.side_tag("dot", s))["center"][:2] for s in ("left", "right")]
        middle = page._PAD / 2
        self.assertGreater(dots[0][0], middle + 50)
        self.assertAlmostEqual(dots[0][1], middle, 3)
        self.assertGreater(dots[1][1], middle + 50, "down is down")
        self.check.close()

    def test_every_state_has_its_own_words(self) -> None:
        for phase, key in (
            (Phase.IDLE, "ready"), (Phase.NO_XINPUT, "no_xinput"), (Phase.LOST, "lost"),
            (Phase.NO_CONTROLLER, "no_controller"), (Phase.CHOOSE, "choose"),
        ):
            with self.subTest(phase):
                self.check.phase = phase
                self.shell.rebuild_current_screen()
                self.assertIn(i18n.t(f"stick_check.{key}"), self._text())
                self.assertEqual(dpg.does_item_exist(page.START), phase is not Phase.CHOOSE)
        self._click(page.STOP)
        self.assertEqual(self.check.phase, Phase.IDLE)

    def test_saving_needs_a_name_once(self) -> None:
        self._finish()
        self._click(page.side_tag("save", "left"))
        self.assertIsNone(self.modules.get("left"))
        self.assertIn(i18n.t("stick_check.module.no_name"), self._text())
        for side in ("left", "right"):
            tag = page.side_tag("name", side)
            dpg.set_value(tag, f"K-Silver {side}")
            dpg.get_item_callback(tag)(tag, f"K-Silver {side}")
        self._click(page.side_tag("save", "left"))
        self.assertEqual(self.modules.get("left").checks, (RECORD,))
        self.assertFalse(dpg.does_item_exist(page.side_tag("save", "left")), "it's saved")
        # What was typed on the other side is still there.
        self._click(page.side_tag("save", "right"))
        self.assertEqual(self.modules.get("right").module_id, "K-Silver right")
        self.assertEqual(self.modules.get("right").checks, (RECORD,))

    def test_a_failed_save_can_be_tried_again(self) -> None:
        self.modules.assign("left", "K-Silver")
        self._finish()
        with patch.object(self.modules, "_persist", return_value=False):
            self._click(page.side_tag("save", "left"))
        self.assertIn(i18n.t("stick_check.save_failed"), self._text())
        self._click(page.side_tag("save", "left"))
        self.assertEqual(self.modules.get("left").checks, (RECORD,))

    def test_nothing_measured_is_not_offered_for_saving(self) -> None:
        self.modules.assign("left", "K-Silver")
        self.check.start(0)
        self.check.phase = Phase.DONE
        self.shell.rebuild_current_screen()
        self.assertFalse(dpg.does_item_exist(page.side_tag("save", "left")))
        self.assertIn(i18n.t("stick_check.nothing_yet"), self._text())

    def test_the_check_it_compares_with_stays_the_same_one(self) -> None:
        def made(when: str, jitter: float):
            return replace(
                RECORD, measured_at_utc=f"2026-06-01T12:{when}Z",
                rest=replace(RECORD.rest, jitter=jitter),
            )

        self.modules.assign("left", "One")
        self.modules.append_check("left", made("00:10", 0.11))
        self._finish(made("00:25", 0.22))
        combo = page.side_tag("compare", "left")

        def names():
            return dpg.get_item_configuration(combo)["items"][1:]

        dpg.get_item_callback(combo)(combo, names()[0])
        self.assertIn("0.11%", self._text())
        self.assertEqual(len(names()[0].split(":")), 2)  # No seconds needed.
        self.modules.append_check("left", made("00:25", 0.22))
        self._finish(made("00:46", 0.33))
        self.assertEqual([name[-3:] for name in names()], [":25", ":10"])
        self.assertEqual(dpg.get_value(combo), names()[1])
        text = self._text()
        self.assertIn("0.11%", text)
        self.assertNotIn("0.22%", text)
        # Even two of the same second can be told apart.
        for jitter in (0.44, 0.55):
            self.modules.append_check("left", made("00:25", jitter))
        self.shell.rebuild_current_screen()
        self.assertEqual(
            [name.split(":")[-1] for name in names()], ["25", "25 (2)", "25 (3)", "10"]
        )
        self.assertEqual(dpg.get_value(combo), names()[3])
        dpg.get_item_callback(combo)(combo, i18n.t("stick_check.compare.nothing"))
        self.assertNotIn("0.11%", self._text())

    def test_settings_of_a_controller_that_left_are_not_noted(self) -> None:
        self._finish()
        self.check._settings.clear()
        page._page(self.shell).want_settings(self.check)
        self._tick()
        self.check._pads.slots = ()
        self._run_job()
        self.assertEqual([ask for ask in self.check._settings if ask.answer], [])

    def test_it_names_different_settings_also_if_another_is_unknown(self) -> None:
        other = replace(
            RECORD, settings=replace(SETTINGS, step_size=None, center_deadzone=99)
        )
        notes = page._notes(replace(RECORD, settings=SETTINGS), other)
        self.assertEqual(
            notes[-2:],
            [i18n.t("stick_check.note.settings_differ",
                    settings=i18n.t("stick_check.setting.center_deadzone")),
             i18n.t("stick_check.note.settings_unknown")],
        )

    def test_it_compares_with_any_earlier_check_of_that_side(self) -> None:
        def made(year: int, jitter: float, **settings):
            return replace(
                RECORD, measured_at_utc=f"{year}-06-01T12:00:00Z",
                rest=replace(RECORD.rest, jitter=jitter), settings=replace(SETTINGS, **settings),
            )

        self.modules.assign("left", "Old one")
        self.modules.append_check("left", made(2024, 0.55, step_size=200))
        self.modules.assign("left", "New one")
        self.modules.append_check("left", made(2025, 0.22, step_size=None))
        self.modules.append_check("left", made(2026, 0.33))
        self._finish()
        combo = page.side_tag("compare", "left")
        names = dpg.get_item_configuration(combo)["items"]
        self.assertEqual(
            [name[:12] for name in names[1:]], ["New one, 202", "New one, 202", "Old one, 202"]
        )
        self.assertFalse(dpg.does_item_exist(page.side_tag("compare", "right")))
        self.assertNotIn("0.55%", self._text())
        dpg.get_item_callback(combo)(combo, names[3])
        text = self._text()
        self.assertIn("0.10%", text)
        self.assertIn("0.55%", text)
        self.assertIn(
            i18n.t("stick_check.note.settings_differ", settings=i18n.t("stick_check.setting.step_size")),
            text,
        )
        dpg.get_item_callback(combo)(combo, names[1])
        self.assertIn("0.33%", self._text())
        self.assertNotIn("different settings", self._text())
        self.assertNotIn(i18n.t("stick_check.note.settings_unknown"), self._text())
        dpg.get_item_callback(combo)(combo, names[2])
        self.assertIn(i18n.t("stick_check.note.settings_unknown"), self._text())
        dpg.get_item_callback(combo)(combo, names[1])
        # Without a new check it shows the last one that was saved.
        self.check.close()
        self.shell.rebuild_current_screen()
        self.assertIn("2026-06-01", self._text())
        self.assertEqual(len(dpg.get_item_configuration(combo)["items"]), 3)

    def test_it_says_what_the_figures_cant_show(self) -> None:
        still = replace(RECORD, rest=Rest(0.0, 0.0, 0.0, True), releases=None)
        self._finish(still, settings=CheckSettings())
        text = self._text()
        self.assertIn(i18n.t("stick_check.note.hidden"), text)
        self.assertIn(i18n.t("stick_check.value.hidden"), text)
        self.assertIn(i18n.t("stick_check.value.none"), text)
        self.assertIn(i18n.t("stick_check.value.unknown"), text)
        self.assertNotIn("0.00%", text)

    def test_it_says_how_many_releases_counted_also_when_they_read_0(self) -> None:
        self._finish(replace(RECORD, releases=Releases(17, 0.0, 0.0, True)))
        text = self._text()
        self.assertIn(i18n.t("stick_check.value.hidden"), text)
        self.assertIn("17", text)

    def test_a_different_module_starts_over_and_keeps_the_old_one(self) -> None:
        self.modules.assign("left", "Old one", notes="from the shop")
        self.modules.append_check("left", RECORD)
        self.shell.rebuild_current_screen()
        dpg.set_value(page.side_tag("name", "left"), "Renamed")
        dpg.set_value(page.side_tag("notes", "left"), "a year old")
        self._click(page.side_tag("module_save", "left"))
        now = self.modules.get("left")
        self.assertEqual((now.module_id, now.notes, now.checks), ("Renamed", "a year old", (RECORD,)))
        dpg.set_value(page.side_tag("other_name", "left"), "New one")
        self._click(page.side_tag("other_save", "left"))
        self.assertEqual(self.modules.get("left").checks, ())
        self.assertEqual([m.module_id for m in self.modules.list_archive("left")], ["Renamed"])
        self.assertIn("Renamed", self._text())
        self.assertIn("a year old", self._text())

    def test_results_of_the_old_test_stay_readable_without_a_verdict(self) -> None:
        self.modules.assign("left", "Old one")
        old = ModuleFingerprint(
            timestamp_utc="2026-05-01T12:00:00Z", side="left", duration_ms=60000,
            samples_count=100, noise_floor_percent=3.21, centering_offset_x=0.0123,
            centering_offset_y=-0.0456, circularity_coverage_percent=0.9,
            outer_deadzone_min_axis=0.9, outer_deadzone_max_axis=1.0, asymmetry_score=0.1,
            bitness_observed=12, tremor_metric=0.2, linearity_score=0.3,
            overall_status="replace", notes=None,
        )
        self.modules._persist(replace(self.modules.get("left"), fingerprints=(old,)))
        self.shell.rebuild_current_screen()
        text = self._text()
        self.assertIn("3.21%", text)
        self.assertIn("-0.0456", text)
        self.assertNotIn("replace", text.lower())
        saved = json.loads((self.folder / "left.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["fingerprints"][0]["overall_status"], "replace")

    def test_leaving_the_page_stops_the_reading(self) -> None:
        for how in ("leaving", "closing"):
            with self.subTest(how):
                self.shell.current_screen = "stick_check"
                self.check.start(0)
                self.check.begin()
                self.shell._stop_stick_check_left_running()
                self.assertTrue(self.check.sampling)
                self.shell.current_screen = "home" if how == "leaving" else "stick_check"
                self.shell._stop_stick_check_left_running(closing=how == "closing")
                self.assertFalse(self.check.sampling)
                self.assertEqual(self.check.phase, Phase.READY)

    def test_the_app_moves_it_on_from_any_page(self) -> None:
        self.check.start(0)
        self.shell.current_screen = "home"
        self.pads.sample = Sample(1, connected=False)
        self.check._looked = 0.0
        with patch.object(self.shell, "rebuild_current_screen") as rebuild:
            # Not time to look for the controller again yet.
            self.shell._last_presence_poll = time.time()
            self.shell._tick()
            rebuild.assert_not_called()
        self.assertEqual(self.check.phase, Phase.LOST)

    def test_every_language_draws_the_page(self) -> None:
        self.addCleanup(i18n.set_locale, "en")
        self.modules.assign("left", "One")
        self.modules.append_check("left", replace(RECORD, measured_at_utc="2026-01-01T00:00:00Z"))
        for locale in ("zh-CN", "ko"):
            i18n.set_locale(locale)
            with self.subTest(locale):
                self._finish()
                self.assertIn(i18n.t("stick_check.done"), self._text())
                self.check.start(0)
                self.shell.rebuild_current_screen()
                self.assertIn(i18n.t("stick_check.step.rest"), self._text())


if __name__ == "__main__":
    unittest.main()
