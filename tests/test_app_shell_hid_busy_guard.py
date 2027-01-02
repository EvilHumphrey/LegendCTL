"""While the controller is busy, nothing else that needs it can start.

A read, an Apply or a restore takes seconds on the worker thread, and the window
stays usable meanwhile. Messages of two of them at once could mix, or take each
other's answers. So everything else is refused, with a word about why, and never
waits in line: by the time it ran it could be about something else.

Jobs wait in ``self.jobs`` here, like on a worker that isn't done yet.
"""

from __future__ import annotations

import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import dearpygui.dearpygui as dpg

from tests import test_pending_consent_write_registry as registry
from tests.r2_shell_test_helpers import empty_snapshot
from tests.test_apply_changes import AppCase
from tests.test_restore_points_screen import (
    _FakeService as _FakeRpScreenService,
    _PatchedScreen,
    _rp,
    _shell_with as _rp_screen_shell_with,
)
from zd_app import i18n
from zd_app.models import WrapperProfile
from zd_app.services.settings_apply_coordinator import ApplyFailure
from zd_app.services.settings_service import WriteOutcome
from zd_app.ui import page_reads
from zd_app.ui.app_shell import _HID_FLOW_BUTTON_TAGS
from zd_app.ui.pages import frame
from zd_app.ui.safe_import_model import SELECTABLE_CATEGORIES, ImportAudit, ImportResult
from zd_app.ui.screens import restore_points as rp_screen
from zd_app.ui.screens import safe_import as safe_import_screen
from zd_app.ui.screens import stick_check


def _busy_note() -> str:
    return i18n.t("apply.status.failure_prefix", message=i18n.t("apply.busy"))


class _BusyCase(AppCase):
    def setUp(self) -> None:
        super().setUp()
        self.saved = self.shell.wrapper_profile_store.save_new
        self.shell.wrapper_profile_store.find.return_value = None

    def start_reading(self) -> None:
        self.shell.refresh_from_controller()
        self.assertEqual(len(self.jobs), 1)
        self.assertTrue(self.shell.hid_busy)

    def plant_import(self, **fields) -> ImportAudit:
        """An imported file whose preview is open, ready to be saved and applied."""

        audit = ImportAudit()
        self.shell._safe_import_result = ImportResult(
            ok=True, profile=WrapperProfile("Import", empty_snapshot(**fields)),
            generated_name="Imported", audit=audit,
            categories={category: [] for category in SELECTABLE_CATEGORIES},
        )
        self.shell._safe_import_selected = set(SELECTABLE_CATEGORIES)
        self.shell._safe_import_presence_key = self.shell._controller_presence_key()
        self.shell._safe_import_presence_generation = self.shell._controller_presence_generation
        for tag in (safe_import_screen.PREVIEW_MODAL, safe_import_screen.CONFIRM_MODAL):
            if not dpg.does_item_exist(tag):
                dpg.add_window(tag=tag)
        return audit

    def open_import_windows(self) -> set[str]:
        return {
            tag for tag in (
                safe_import_screen.PREVIEW_MODAL, safe_import_screen.CONFIRM_MODAL,
                safe_import_screen.RESULT_MODAL,
            ) if dpg.does_item_exist(tag)
        }


class EntryPointBusyRefusalTests(_BusyCase):
    def setUp(self) -> None:
        super().setUp()
        self.controller.profile = 0
        self.controller.select_profile = MagicMock(return_value=True)
        self.controller.has_8point_sensitivity = True
        self.page = SimpleNamespace(
            wants_settings=True, waiting=True, ask=0, reading=False, shown=None
        )

    def send_changes(self) -> None:
        self.shell._send_changes(
            self.shell.draft.to_send(),
            self.shell._controller_presence_key(), self.shell._controller_presence_generation,
        )

    def retry(self) -> None:
        self.shell._retry_failed_settings(
            [ApplyFailure("step_size", "no", True, retry_fn=MagicMock())]
        )

    def restore(self) -> None:
        state = self.shell.restore_points_screen_state = rp_screen.RestorePointsScreenState(
            view=rp_screen.VIEW_IN_PROGRESS, selected_rp_id="rp",
            prepared_restore=MagicMock(restore_point_id="rp"),
        )
        with patch.object(
            rp_screen, "_identity_acknowledgement_is_current", return_value=True
        ), patch.object(
            rp_screen, "_prepared_session_matches_cached", return_value=True
        ), patch.object(self.shell, "rebuild_current_screen"):
            rp_screen._execute_restore(self.shell)
        if not self.jobs or self.reading:
            # It doesn't go on saying that it restores.
            self.assertEqual(
                (state.view, state.status_text), (rp_screen.VIEW_CONFIRM, i18n.t("apply.busy"))
            )

    def check_sticks(self) -> None:
        stick_check._read_settings(
            self.shell, SimpleNamespace(only_controller=True), self.page
        )
        self.assertEqual(self.page.wants_settings, self.reading)

    def every_entry_point(self) -> dict:
        """What to do for each, and whether it says why it was refused."""

        shell = self.shell
        return {
            "ui/app_shell.py:AppShell.apply_changes": (shell.apply_changes, True),
            "ui/app_shell.py:AppShell._send_changes": (self.send_changes, True),
            "ui/app_shell.py:AppShell._retry_failed_settings": (self.retry, True),
            "ui/app_shell.py:AppShell.use_controller_profile": (
                lambda: shell.use_controller_profile(2), True
            ),
            "ui/app_shell.py:AppShell.safe_import_apply": (
                lambda: shell.safe_import_apply(apply_to_controller=True), True
            ),
            "ui/app_shell.py:AppShell.edit_controller_profile": (
                lambda: shell.edit_controller_profile(2), True
            ),
            "ui/app_shell.py:AppShell.save_draft_as": (lambda: shell.save_draft_as("Mine"), True),
            "ui/app_shell.py:AppShell.refresh_from_controller": (
                shell.refresh_from_controller, True
            ),
            "ui/app_shell.py:AppShell.read_current_connection": (
                shell.read_current_connection, True
            ),
            "ui/app_shell.py:AppShell.manual_save_restore_point": (
                lambda: shell.manual_save_restore_point(lambda _rp: None), True
            ),
            "ui/page_reads.py:read_for_page": (
                lambda: page_reads.read_for_page(shell, self.capture, lambda _found: None), True
            ),
            "ui/screens/restore_points.py:_execute_restore": (self.restore, True),
            # Nobody clicked for that one. It tries again by itself.
            "ui/screens/stick_check.py:_read_settings": (self.check_sticks, False),
        }

    def test_they_are_all_here(self) -> None:
        gates = {"_hid_available_or_refuse", "_hid_write_available_or_refuse"}
        needs_it = set().union(*map(registry.used_by, (*gates, "_run_hid_job")))
        self.assertEqual(
            set(self.every_entry_point()),
            needs_it - {f"ui/app_shell.py:AppShell.{gate}" for gate in gates},
        )

    def test_each_is_refused_and_works_again_after(self) -> None:
        shell = self.shell
        for name, (enter, says_why) in self.every_entry_point().items():
            with self.subTest(name):
                self.put(90, "step_size")
                audit = self.plant_import(step_size=90)
                self.reading = True
                self.start_reading()
                shell._clear_apply_banner()
                with patch.object(dpg, "get_value") as looked:
                    enter()
                looked.assert_not_called()
                self.assertEqual(len(self.jobs), 1)
                self.assertEqual(self.controller.sent, [])
                for untouched in (self.capture, self.saved, self.controller.select_profile):
                    untouched.assert_not_called()
                self.assertEqual(audit, ImportAudit())
                self.assertEqual(len(self.open_import_windows()), 2)
                self.assertEqual(self.changes(), [("step_size", None)])
                self.assertEqual(shell.note()[0] == _busy_note(), says_why)

                self.reading = False
                self.run_jobs()
                self.assertFalse(shell.hid_busy)
                enter()
                if name.endswith("save_draft_as"):
                    self.saved.assert_called_once()
                elif name.endswith("edit_controller_profile"):
                    self.controller.select_profile.assert_called_once_with(1)
                else:
                    self.assertEqual(len(self.jobs), 1)
                    self.assertTrue(shell.hid_busy)
                self.jobs.clear()
                shell._hid_job_in_flight = False
                self.saved.reset_mock()
                self.controller.select_profile.reset_mock()
                self.shell.request_settings_service_hydration()
                self.read()
                self.capture.reset_mock()

    def test_saving_an_import_without_applying_it_stays_available(self) -> None:
        # It's only a file on this PC.
        audit = self.plant_import(step_size=90)
        self.start_reading()
        self.shell.safe_import_apply(apply_to_controller=False)
        self.saved.assert_called_once()
        self.assertEqual(audit.controller_write, "not_performed")
        self.assertEqual((len(self.jobs), self.controller.sent), (1, []))


class HidBusyTests(_BusyCase):
    def test_it_is_busy_until_the_result_is_shown(self) -> None:
        self.assertFalse(self.shell.hid_busy)
        self.start_reading()
        self.run_job(lambda: self.assertTrue(self.shell.hid_busy))
        self.assertFalse(self.shell.hid_busy)

    def test_never_without_a_worker(self) -> None:
        self.shell._hid_executor = None
        read = self.controller.get_all_settings
        self.controller.get_all_settings = MagicMock(
            side_effect=lambda: self.assertFalse(self.shell.hid_busy) or read()
        )
        self.shell.refresh_from_controller()
        self.controller.get_all_settings.assert_called_once()
        self.assertFalse(self.shell.hid_busy)
        self.assertIsNotNone(self.shell.draft)

    def test_buttons_made_meanwhile_are_off_until_it_is_done(self) -> None:
        self.assertEqual(
            _HID_FLOW_BUTTON_TAGS,
            (frame.READ_TAG, frame.DISCARD_TAG, frame.APPLY_TAG,
             rp_screen.TAG_CONFIRM_RESTORE_BUTTON),
        )

        def build_restore_button(_shell, parent) -> None:
            dpg.add_button(tag=rp_screen.TAG_CONFIRM_RESTORE_BUTTON, parent=parent)

        def enabled() -> list[bool]:
            return [
                dpg.get_item_configuration(tag)["enabled"] for tag in _HID_FLOW_BUTTON_TAGS
            ]

        with patch.dict(
            self.shell.SCREEN_BUILDERS, {"restore_points": build_restore_button}
        ), patch.object(rp_screen, "is_confirmed", return_value=True):
            self.start_reading()
            self.shell.switch_screen("restore_points")
            self.assertEqual(enabled(), [False] * 4)
            self.shell.rebuild_current_screen()
            self.assertEqual(enabled(), [False] * 4)
            self.run_jobs()
            self.assertEqual(enabled(), [True] * 4)
            self.shell.rebuild_current_screen()
            self.assertEqual(enabled(), [True] * 4)


class RestorePointsBusyTests(_BusyCase):
    def test_open_confirm_refuses_then_works(self) -> None:
        shell = self.shell
        self.controller.profile = 0
        shell.restore_point_service._store.load.return_value = _rp()
        state = shell.restore_points_screen_state = rp_screen.RestorePointsScreenState(
            view=rp_screen.VIEW_LIST
        )
        self.start_reading()
        with patch.object(shell, "rebuild_current_screen") as rebuild:
            rp_screen._on_open_confirm(shell, "rp1")
            self.assertEqual(state.view, rp_screen.VIEW_LIST)  # stayed put
            self.assertIsNone(state.selected_rp_id)
            self.assertEqual(state.status_text, i18n.t("apply.busy"))
            self.assertEqual(state.status_kind, "warn")
            rebuild.assert_called_once()
            self.run_jobs()
            rp_screen._on_open_confirm(shell, "rp1")
        self.assertEqual(state.view, rp_screen.VIEW_CONFIRM)
        self.assertEqual(state.selected_rp_id, "rp1")
        self.assertEqual(state.status_text, "")

    def test_confirm_build_skips_preview_while_busy(self) -> None:
        # The preview reads the controller.
        rp = _rp()
        for busy in (True, False):
            with self.subTest(busy=busy):
                fake_service = _FakeRpScreenService(valid=[rp])
                state = rp_screen.RestorePointsScreenState(
                    view=rp_screen.VIEW_CONFIRM, selected_rp_id=rp.id
                )
                shell = _rp_screen_shell_with(fake_service, screen_state=state)
                shell.hid_busy = busy
                with _PatchedScreen(shell) as ps:
                    ps.build()
                asked = [name for name, _args, _kw in fake_service.calls]
                self.assertEqual("compute_restore_preview" in asked, not busy)

    def test_in_progress_build_mid_job_skips_frame_callback(self) -> None:
        # A second restore would be refused, and say so in place of the running one.
        rp = _rp()
        for busy in (True, False):
            with self.subTest(busy=busy):
                fake_service = _FakeRpScreenService(valid=[rp])
                state = rp_screen.RestorePointsScreenState(
                    view=rp_screen.VIEW_IN_PROGRESS, selected_rp_id=rp.id
                )
                shell = _rp_screen_shell_with(fake_service, screen_state=state)
                shell.hid_busy = busy
                with _PatchedScreen(shell) as ps:
                    ps.build()
                done = [name for name, _args, _kw in ps.calls]
                self.assertEqual("set_frame_callback" in done, not busy)
                self.assertEqual(state.view, rp_screen.VIEW_IN_PROGRESS)

    def test_saving_one_reads_on_the_worker(self) -> None:
        shell = self.shell
        for outcome in ("saved", "failed", "left"):
            with self.subTest(outcome), patch.object(
                shell, "rebuild_current_screen"
            ) as rebuild, patch("zd_app.ui.app_shell.logger"):
                self.capture.reset_mock()
                self.capture.side_effect = OSError("gone") if outcome == "failed" else self.save
                shell.current_screen = "restore_points"
                rp_screen._on_manual_save(shell)
                self.capture.assert_not_called()
                self.assertTrue(shell.hid_busy)
                if outcome == "left":
                    shell.current_screen = "about"
                self.run_jobs()
                self.capture.assert_called_once()
                self.assertEqual(rebuild.call_count, outcome != "left")
                said = shell.restore_points_screen_state.status_text
                self.assertEqual("Could not save" in said, outcome == "failed")
        still_this_one = self.capture.call_args.kwargs["presence_guard"]
        self.assertTrue(still_this_one())
        self.plug("zd-unit-b", noticed=False)
        self.assertFalse(still_this_one())


class SafeImportApplyTests(_BusyCase):
    """Saving and applying an import is one job. What came of it is shown after."""

    def setUp(self) -> None:
        super().setUp()
        self.order: list[str] = []
        self.capture.side_effect = lambda *_a, **_k: self.order.append("capture") or self.save()
        self.saved.side_effect = lambda _profile: self.order.append("save")
        send = self.controller._set
        self.controller._set = lambda *about: self.order.append("send") or send(*about)
        self.read_all = self.shell.restore_point_service.read_current_state_with_provenance
        self.read_all.side_effect = lambda: (
            self.order.append("read") or (self.controller.held, {}, {})
        )

    def save_and_apply(self) -> None:
        self.shell.safe_import_apply(apply_to_controller=True)

    def test_everything_runs_in_order_and_is_shown_after(self) -> None:
        for on_a_worker in (True, False):
            with self.subTest(on_a_worker=on_a_worker):
                self.controller.held = replace(self.controller.held, step_size=146)
                self.controller.sent.clear()
                self.order.clear()
                self.device.forget_last_write()
                audit = self.plant_import(step_size=90)
                if on_a_worker:
                    self.save_and_apply()
                    # The windows stepped aside, and nothing was done yet.
                    self.assertEqual(self.open_import_windows(), set())
                    self.assertEqual(self.order, [])
                    self.assertTrue(self.shell.hid_busy)
                    self.run_job(before_the_result=self._assert_nothing_shown)
                else:
                    self.shell._hid_executor = None
                    self.save_and_apply()
                self.assertEqual(self.order, ["capture", "save", "send", "read"])
                self.assertEqual(self.controller.sent, [("step_size", 90)])
                self.assertFalse(self.shell.hid_busy)
                self.assertEqual(self.open_import_windows(), {safe_import_screen.RESULT_MODAL})
                self.assertFalse(dpg.does_item_exist("apply_failure_modal"))
                self.assertEqual(self.device.state.last_write_result, "worked")
                self.assertEqual(audit.restore_point_name, "rp")
                self.assertTrue(audit.verified)
                dpg.delete_item(safe_import_screen.RESULT_MODAL)

    def _assert_nothing_shown(self) -> None:
        """Done with the controller, and still busy until it's shown."""

        self.assertEqual(self.order, ["capture", "save", "send", "read"])
        self.assertTrue(self.shell.hid_busy)
        self.assertEqual(self.open_import_windows(), set())
        self.assertIsNone(self.device.state.last_write_result)
        self.assertIsNone(self.shell._last_apply_result)
        self.shell.use_controller_profile(2)
        self.assertEqual(self.jobs, [])
        self.assertEqual(self.shell.note()[0], _busy_note())

    def test_another_controller_does_not_get_the_result(self) -> None:
        for when in ("while sending", "before it's shown"):
            with self.subTest(when):
                self.plug("zd-unit-a")
                self.read()
                self.order.clear()
                audit = self.plant_import(step_size=90 if when == "while sending" else 91)
                self.save_and_apply()
                if when == "while sending":
                    send = self.controller._set

                    def swap_then_send(*about):
                        self.plug("zd-unit-b", noticed=False)
                        return send(*about)

                    with patch.object(self.controller, "_set", swap_then_send):
                        self.run_job()
                    self.assertNotIn("read", self.order)
                    self.assertFalse(audit.verified)
                else:
                    self.run_job(lambda: self.plug("zd-unit-b", noticed=False))
                self.assertEqual(audit.controller_write, "sent")
                self.assertIsNone(self.shell._last_apply_result)
                self.assertEqual(self.open_import_windows(), set())
                self.assertIsNone(self.device.state.last_write_result)
                self.assertEqual(self.said(), i18n.t("apply.device_changed_after_write"))

    def test_the_result_window_does_not_open_for_another_controller(self) -> None:
        self.plant_import(step_size=90)
        self.shell._defer_ui_armed = True
        self.save_and_apply()
        self.run_job()
        # Windows are closed in one frame, and the next one opens in the one after.
        self.shell._drain_deferred_ui_calls()
        self.assertEqual(self.open_import_windows(), set())
        self.plug("zd-unit-b")
        for _ in range(3):
            self.shell._drain_deferred_ui_calls()
        self.assertEqual(self.open_import_windows(), set())
        self.assertIsNone(self.shell._last_apply_result)

    def test_a_preview_from_another_controller_saves_and_sends_nothing(self) -> None:
        audit = self.plant_import(step_size=90)
        self.plug("zd-unit-b", noticed=False)
        with patch.object(dpg, "get_value") as looked:
            self.save_and_apply()
        looked.assert_not_called()
        self.assertEqual((self.order, self.jobs, self.controller.sent), ([], [], []))
        self.assertEqual(audit, ImportAudit())
        self.assertEqual(self.open_import_windows(), set())
        self.assertFalse(self.shell.has_apply_details())
        # Told, but there was no write to record.
        self.assertIsNone(self.device.state.last_write_result)
        self.assertEqual(self.said(), i18n.t("apply.device_changed"))

    def test_what_failed_is_shown_instead_of_the_result_window(self) -> None:
        # Two windows at once would hide each other.
        audit = self.plant_import(step_size=90)
        self.controller.outcome = WriteOutcome.WRITE_FAILED
        self.save_and_apply()
        self.run_job(lambda: self.assertFalse(dpg.does_item_exist("apply_failure_modal")))
        self.assertTrue(dpg.does_item_exist("apply_failure_modal"))
        self.assertEqual(self.open_import_windows(), set())
        self.assertEqual(audit.controller_write, "sent")
        self.assertFalse(audit.verified)
        self.assertEqual(self.order, ["capture", "save", "send"])
        self.assertEqual(self.device.state.last_write_result, "failed")
        self.assertIn("1 failed", self.said())
        self.assertIn("Saved profile: ", self.said())

    def test_only_saving_needs_no_job(self) -> None:
        audit = self.plant_import(step_size=90)
        self.shell.safe_import_apply(apply_to_controller=False)
        self.assertEqual(self.open_import_windows(), {safe_import_screen.RESULT_MODAL})
        self.assertEqual((self.order, self.jobs, self.controller.sent), (["save"], [], []))
        self.assertFalse(self.shell.hid_busy)
        self.assertEqual(audit.controller_write, "not_performed")

    def test_the_values_of_another_controller_are_not_called_current(self) -> None:
        for unit, current in (("zd-unit-a", 146), ("zd-unit-b", None)):
            with self.subTest(unit):
                self.device.state.stable_identifier = unit
                change = SimpleNamespace(key="step_size", current_value=None)
                self.shell._fill_safe_import_current_values(
                    SimpleNamespace(categories={"device": [change]})
                )
                self.assertEqual(change.current_value, current)


if __name__ == "__main__":
    unittest.main()
