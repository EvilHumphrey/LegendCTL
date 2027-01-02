"""The controller's four profiles in the app: which one is shown, changed and in use."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import dearpygui.dearpygui as dpg

from tests.r2_shell_test_helpers import empty_snapshot, make_shell
from tests.test_controller_profiles import FakeController
from tests.test_wrapper_profile_import_export import _full_snapshot
from zd_app import i18n
from zd_app.models import WrapperProfile
from zd_app.services import settings_apply_coordinator
from zd_app.services._log_entry import in_profile, render_log_message
from zd_app.services.device_service import DeviceService
from zd_app.services.official_app_summary_service import OfficialAppSummary
from zd_app.services.restore_point_service import RestorePointService
from zd_app.services.settings_apply_coordinator import (
    ApplyFailure,
    ApplyResult,
    SettingsApplyCoordinator,
)
from zd_app.services.settings_service import (
    BackPaddleBinding,
    ButtonMapping,
    ButtonSlot,
    ControllerButtonTarget,
    LightingZone,
    MacroSlot,
    WriteOutcome,
)
from zd_app.storage.restore_point_models import RestorePointTrigger
from zd_app.storage.restore_point_store import RestorePointStore
from zd_app.storage.wrapper_profile_store import WrapperProfileError, WrapperProfileStore
from zd_app.ui.app_shell import (
    APPLY_NO_RESTORE_POINT_CONTINUE_BUTTON,
    APPLY_NO_RESTORE_POINT_MODAL,
    QUIET_LOOK_AFTER_A_MISS_S,
    QUIET_LOOK_EVERY_S,
    REPLACE_PROFILE_MODAL,
    _with_log_note_keys,
)
from zd_app.ui.pages import frame
from zd_app.ui.pages.profiles import USE_TAG
from zd_app.ui.safe_import_model import SELECTABLE_CATEGORIES, ImportAudit, ImportResult
from zd_app.ui.screens import restore_points, safe_import


class _ProfilesInTheAppTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        dpg.create_context()
        cls.addClassCleanup(dpg.destroy_context)

    def setUp(self) -> None:
        patcher = patch("zd_app.ui.app_shell.time.sleep")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.controller = FakeController(in_use=2)
        self.settings_service = self.controller.service()
        self.addCleanup(self.settings_service.stop)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.points = RestorePointService(
            store=RestorePointStore(folder.name),
            settings_service=self.settings_service,
            apply_coordinator=MagicMock(),
            app_version="2.0.0-test",
            app_build_commit=None,
        )
        self.shell = make_shell(
            settings_service=self.settings_service, restore_point_service=self.points
        )
        i18n.set_locale("en")
        service = self.shell.device_service = DeviceService(clock=lambda: 0.0)
        service.official_app_summary_service = MagicMock()
        service.official_app_summary_service.read_summary.return_value = None
        service.state.connection_state = "connected"
        service.state.device_class = "zd_ultimate_legend"
        service.state.stable_identifier = "USB\\VID_413D&PID_2104\\ABC123"
        self.shell._observe_controller_presence()
        self.shell._last_connection_state = "connected"
        self.shell._request_presence_rebuild = MagicMock()  # There's no page here.

    def read(self) -> None:
        self.shell.refresh_from_controller(asked_for=True)

    def shown_step(self) -> int | None:
        snapshot = self.shell.last_controller_snapshot
        self.assertIsNotNone(snapshot, self.shell.last_snapshot_status)
        return snapshot.step_size

    def sent_writes(self) -> list[bytes]:
        return [payload for payload in self.controller.sent if payload[4] == 0x51]

    def show(self, number: int) -> None:
        """Pick a profile and let the app read it."""

        self.assertTrue(self.shell.edit_controller_profile(number))
        self.shell._tick_settings_service_tasks(0.0)
        self.assertEqual(self.shell.edited_profile, number)

    def open_page(self, page: str = "profiles") -> None:
        self.shell._dpg_context_ready = True
        window = dpg.add_window()
        self.addCleanup(dpg.delete_item, window)
        dpg.add_child_window(tag="content_region", parent=window)
        self.shell.current_screen = page
        self.shell.rebuild_current_screen()
        self.assertIsNotNone(self.shell.open_page)

    def texts(self, item: int | str = "content_region") -> str:
        """Everything that's written there."""

        said, items = [], [item]
        while items:
            item = items.pop(0)
            if dpg.get_item_type(item) == "mvAppItemType::mvText":
                said.append(dpg.get_value(item))
            for children in dpg.get_item_children(item).values():
                items += children
        return "\n".join(said)


class PickingAProfileTests(_ProfilesInTheAppTestCase):
    def test_the_first_read_starts_with_the_profile_in_use(self) -> None:
        self.assertEqual(self.shell.edited_profile, 1)
        self.assertIsNone(self.shell.profile_in_use)
        self.read()
        self.assertEqual((self.shell.edited_profile, self.shell.profile_in_use), (3, 3))
        self.assertEqual(self.shown_step(), 30)
        self.assertEqual(self.shell.device_service.state.firmware_version, "1.24")
        self.assertEqual(
            frame.profile_names(self.shell),
            ["Profile 1", "Profile 2", "Profile 3 (in use)", "Profile 4"],
        )
        self.assertEqual(self.sent_writes(), [])

    def import_step(self, step: int) -> None:
        """A file with that step size was chosen, to be saved and sent."""

        self.shell._safe_import_result = ImportResult(
            ok=True,
            generated_name="Race",
            profile=WrapperProfile(name="Race", snapshot=empty_snapshot(step_size=step)),
            categories={category: [] for category in SELECTABLE_CATEGORIES},
            audit=ImportAudit(),
        )
        self.shell._safe_import_selected = set(SELECTABLE_CATEGORIES)
        self.shell._safe_import_presence_key = self.shell._controller_presence_key()
        self.shell._safe_import_presence_generation = self.shell._controller_presence_generation

    def test_a_yes_to_the_profile_before_does_not_write_to_the_one_picked(self) -> None:
        # Clicked after the controller was connected and before it was read.
        self.shell._dpg_context_ready = True
        for works in (True, False):
            with self.subTest(works=works):
                self.settings_service.select_profile(0)
                self.shell._profile_picked_for = None
                self.import_step(77)
                safe_import.open_apply_confirm(self.shell)
                self.assertIn(
                    "goes into the controller's Profile 1.", self.texts(safe_import.CONFIRM_MODAL)
                )
                broken = patch.object(
                    self.settings_service, "get_all_settings", side_effect=TimeoutError
                )
                with nullcontext() if works else broken:
                    self.read()
                self.assertEqual(self.shell.edited_profile, 3)
                self.shell.safe_import_apply(apply_to_controller=True)
                self.assertEqual(self.sent_writes(), [])
                self.assertEqual(self.controller.steps, [10, 20, 30, 40])
        # The next read doesn't pick one again.
        self.shell.edit_controller_profile(2)
        self.read()
        self.assertEqual(self.shell.edited_profile, 2)

    def test_what_is_written_before_the_first_read_keeps_its_profile(self) -> None:
        # The read after it would have gone to the profile in use.
        shell = self.shell
        shell.rebuild_current_screen = MagicMock()
        token = (shell._controller_presence_key(), shell._controller_presence_generation)
        self.import_step(77)
        shell.safe_import_apply(apply_to_controller=True)
        self.assertEqual({payload[6] for payload in self.sent_writes()}, {0})
        self.assertEqual(self.controller.steps, [77, 20, 30, 40])
        self.assertIn("(Profile 1)", shell._last_result_text())
        self.assertNotIn("changed", shell._last_result_text())
        self.read()
        self.assertEqual(shell.edited_profile, 1)
        self.assertTrue(shell._controller_presence_token_is_current(*token))

    def test_what_is_set_back_during_an_import_is_a_change(self) -> None:
        shell = self.shell
        shell.rebuild_current_screen = MagicMock()
        self.read()
        shell.draft.put("step_size", 55)
        self.import_step(77)
        jobs = []
        shell._hid_executor = lambda job, deliver: jobs.append((job, deliver))
        shell.safe_import_apply(apply_to_controller=True)
        shell.draft.put("step_size", 30)
        while jobs:
            job, deliver = jobs.pop(0)
            deliver(shell._call_hid_job(job))
            shell._drain_hid_job_completions()
        self.assertEqual(self.controller.steps, [10, 20, 77, 40])
        self.assertEqual((shell.draft.was("step_size"), shell.draft.get("step_size")), (77, 30))

    def test_an_import_that_sent_nothing_is_not_taken_for_a_write(self) -> None:
        shell = self.shell
        shell.rebuild_current_screen = MagicMock()
        for stops in ("no restore point", "not saved", "not sent", "sent"):
            with self.subTest(stops):
                self.controller.steps[2] = 30
                self.read()
                shell.draft.put("step_size", 55)
                self.import_step(77)
                with nullcontext() if stops == "sent" else {
                    "no restore point": patch.object(
                        shell, "_create_safe_import_restore_point", return_value=None
                    ),
                    "not saved": patch.object(
                        shell.wrapper_profile_store, "save_new", side_effect=WrapperProfileError
                    ),
                    "not sent": patch.object(
                        self.settings_service, "set_step_size_verified",
                        return_value=SimpleNamespace(
                            outcome=WriteOutcome.NOT_SENT, error_code=None
                        ),
                    ),
                }[stops], patch.object(shell, "_publish_restore_readback"):
                    shell.safe_import_apply(apply_to_controller=True)
                self.controller.steps[2] = 77
                clashes = shell.draft.clashes(empty_snapshot(step_size=77))
                self.assertEqual(bool(clashes), stops != "sent")
                shell.draft.discard()

    def test_so_does_a_restore(self) -> None:
        shell, kept = self.shell, []
        shell.rebuild_current_screen = MagicMock()
        service = shell.restore_point_service = MagicMock()
        service.restore.side_effect = lambda *_args, **_kwargs: (
            kept.append(shell._profile_picked_for), self.fail("far enough")
        )
        state = restore_points.RestorePointsScreenState(
            view=restore_points.VIEW_IN_PROGRESS,
            selected_rp_id="rp",
            prepared_restore=SimpleNamespace(restore_point_id="rp", write_only_paddle_slots=()),
        )
        shell.restore_points_screen_state = state
        token = (shell._controller_presence_key(), shell._controller_presence_generation)
        shell._profile_picked_for = None
        with patch.object(
            restore_points, "_identity_acknowledgement_is_current", return_value=True
        ), patch.object(restore_points, "_prepared_session_matches_cached", return_value=True):
            restore_points._execute_restore(shell)
        self.assertEqual(kept, [token])

    def test_a_later_read_stays_with_what_was_picked(self) -> None:
        self.read()
        self.assertTrue(self.shell.edit_controller_profile(1))
        self.controller.in_use = 3  # START + D-Pad
        self.read()
        self.assertEqual((self.shell.edited_profile, self.shell.profile_in_use), (1, 4))
        self.assertEqual(self.shown_step(), 10)
        self.assertEqual(frame.profile_names(self.shell)[3], "Profile 4 (in use)")

    def test_another_connection_starts_over(self) -> None:
        self.read()
        self.shell.edit_controller_profile(1)
        self.shell._controller_presence_generation += 1
        self.read()
        self.assertEqual(self.shell.edited_profile, 3)

    def test_one_that_does_not_say_gets_the_first(self) -> None:
        self.controller.silent_about_itself = 99
        self.read()
        self.assertEqual(self.shell.edited_profile, 1)
        self.assertIsNone(self.shell.profile_in_use)
        self.assertEqual(self.shown_step(), 10)
        self.shell.device_service.official_app_summary_service.read_summary.assert_called()

    def test_picking_one_sends_nothing_and_drops_what_was_shown(self) -> None:
        self.read()
        sent = len(self.controller.sent)
        before = self.shell._controller_presence_generation
        self.assertTrue(self.shell.edit_controller_profile(2))
        self.assertEqual(len(self.controller.sent), sent)
        self.assertIsNone(self.shell.last_controller_snapshot)
        self.assertGreater(self.shell._controller_presence_generation, before)
        self.assertEqual(self.controller.in_use, 2)
        # It's read right after, without asking.
        self.shell._tick_settings_service_tasks(0.0)
        self.assertEqual((self.shell.edited_profile, self.shown_step()), (2, 20))

    def test_picking_the_same_one_keeps_everything(self) -> None:
        self.read()
        snapshot = self.shell.last_controller_snapshot
        self.assertTrue(self.shell.edit_controller_profile(3))
        self.assertIs(self.shell.last_controller_snapshot, snapshot)

    def test_not_while_something_else_is_running(self) -> None:
        self.read()
        self.shell._hid_job_in_flight = True
        self.assertFalse(self.shell.edit_controller_profile(1))
        self.assertEqual(self.shell.edited_profile, 3)


class UsingAProfileTests(_ProfilesInTheAppTestCase):
    def result(self) -> str:
        return self.shell._last_result_text()

    def setUp(self) -> None:
        super().setUp()
        self.read()
        self.shell.edit_controller_profile(1)
        self.read()

    def test_it_switches_and_says_so(self) -> None:
        self.shell.use_controller_profile(1)
        self.assertEqual(self.controller.in_use, 0)
        self.assertEqual(self.shell.profile_in_use, 1)
        self.assertEqual(
            self.result(),
            "Asked the controller to use Profile 1, and right after it said it does.",
        )
        self.assertEqual(self.shell.device_service.state.last_write_result, "worked")
        self.assertEqual(len(self.sent_writes()), 1)
        self.assertEqual(self.controller.steps, [10, 20, 30, 40])

    def test_it_did_not_switch(self) -> None:
        self.controller.refuses_to_switch = True
        self.shell.use_controller_profile(1)
        self.assertEqual(self.shell.profile_in_use, 3)
        self.assertEqual(
            self.result(),
            "Asked the controller to use Profile 1. Right after, it said it's using Profile 3.",
        )
        # It took the request, and whether it switched in between isn't known.
        state = self.shell.device_service.state
        self.assertEqual(
            (state.last_write_result, state.sync_status), ("unconfirmed", "Apply Unclear")
        )

    def test_it_does_not_say_whether_it_did(self) -> None:
        self.controller.silent_about_itself = 99
        self.shell.use_controller_profile(1)
        self.assertIn("didn't say whether it does", self.result())
        # It may have switched, so what it said before isn't known anymore.
        self.assertIsNone(self.shell.profile_in_use)
        state = self.shell.device_service.state
        self.assertFalse(state.active_profile_protocol_verified_this_connection)
        self.assertNotEqual(self.shell.device_service.state.sync_status, "Applied")

    def test_something_went_wrong_while_switching(self) -> None:
        with patch.object(self.settings_service, "use_profile", side_effect=RuntimeError("no")):
            self.shell.use_controller_profile(1)
        self.assertIn("can't tell", self.result())
        self.assertIsNone(self.shell.profile_in_use)

    def test_nothing_is_sent_once_the_connection_changed(self) -> None:
        real = self.shell._run_hid_job

        def reconnect_first(job, on_done, **options):
            self.settings_service.stop()
            return real(job, on_done, **options)

        with patch.object(self.shell, "_run_hid_job", reconnect_first):
            self.shell.use_controller_profile(1)
        self.assertEqual(self.sent_writes(), [])
        self.assertEqual(self.controller.in_use, 2)
        self.assertIn("Nothing was sent", self.result())
        # That connection is over, so it's asked again which one it uses.
        self.assertIsNone(self.shell.profile_in_use)
        self.assertIsNotNone(self.shell._look_again_for)


class NoticingASwitchTests(_ProfilesInTheAppTestCase):
    """START + D-Pad on the controller, while the app shows which one it uses."""

    def setUp(self) -> None:
        super().setUp()
        self.read()
        self.jobs: list = []
        self.shell._hid_executor = lambda job, deliver: self.jobs.append((job, deliver))
        self.shell._dpg_context_ready = True
        in_front = patch("zd_app.ui.app_shell.this_app_is_in_front", return_value=True)
        self.in_front = in_front.start()
        self.addCleanup(in_front.stop)
        self.open_page()
        self.now = 1000.0

    def look(self, after: float = QUIET_LOOK_EVERY_S) -> bool:
        before = len(self.jobs)
        self.now += after
        self.shell._look_at_the_profile_in_use(self.now)
        return len(self.jobs) > before

    def finish(self) -> None:
        job, deliver = self.jobs.pop()
        deliver(job())

    def test_it_is_noticed_and_shown(self) -> None:
        self.assertIn("that's the one shown here", self.texts())
        self.assertFalse(dpg.get_item_configuration(USE_TAG)["show"])
        self.controller.in_use = 0
        self.assertTrue(self.look())
        self.assertFalse(self.shell.hid_busy)
        self.finish()
        self.shell._drain_hid_job_completions()
        self.shell.refresh_shell()
        self.assertEqual((self.shell.edited_profile, self.shell.profile_in_use), (3, 1))
        self.assertIn("controller is using Profile 1", self.texts())
        button = dpg.get_item_configuration(USE_TAG)
        self.assertEqual((button["show"], button["label"]), (True, "Use Profile 3"))
        self.assertTrue(self.look())

    def test_while_it_is_not_asked_it_is_not_known(self) -> None:
        # The pages say it at the top, and the bundle has it too.
        top = lambda: frame.profile_names(self.shell)[2]
        bundle = lambda: self.shell._bundle_device_identity()["active_slot"]
        for why in ("another window is in front", "the sticks are recorded"):
            with self.subTest(why=why):
                self.shell.current_screen = "sticks"
                self.assertEqual((top(), bundle()), ("Profile 3 (in use)", 3))
                if why == "the sticks are recorded":
                    self.shell.current_screen = "stick_check"
                else:
                    self.in_front.return_value = False
                self.assertFalse(self.look())
                self.assertFalse(self.look())
                self.assertEqual((top(), bundle()), ("Profile 3", None))
                # It's asked at once when it can be.
                self.shell.current_screen = "diagnostics"
                self.in_front.return_value = True
                self.shell._look_at_the_profile_in_use(self.now)
                self.assertEqual(len(self.jobs), 1)
                self.finish()
                self.shell._drain_hid_job_completions()
                self.shell._look_at_the_profile_in_use(self.now + 0.1)  # Too soon.
                self.assertEqual(self.jobs, [])

    def test_it_is_asked_again_after_no_answer_then_too(self) -> None:
        self.in_front.return_value = False
        self.look()
        # It wasn't asked, so the page doesn't say that it didn't answer.
        self.assertIn("while this window is in front", self.texts())
        self.assertNotIn("didn't say which one", self.texts())
        self.in_front.return_value = True
        self.controller.silent_about_itself = 1
        self.assertTrue(self.look())
        self.finish()
        self.shell._drain_hid_job_completions()
        self.assertIn("didn't say which one", self.texts())
        self.assertFalse(self.look())
        self.assertTrue(self.look(after=QUIET_LOOK_AFTER_A_MISS_S))

    def test_another_connection_is_not_asked_before_it_is_read(self) -> None:
        self.in_front.return_value = False
        self.look()
        self.in_front.return_value = True
        self.shell._controller_presence_generation += 1
        self.assertFalse(self.look())

    def test_after_no_answer_it_is_asked_less_often_until_there_is_one(self) -> None:
        self.controller.silent_about_itself = 2
        self.assertTrue(self.look())
        self.finish()
        self.shell._drain_hid_job_completions()
        # It may have switched, and the page doesn't go on saying it uses the old one.
        self.assertIsNone(self.shell.profile_in_use)
        self.assertIn("didn't say which one", self.texts())
        self.controller.in_use = 0  # START + D-Pad
        for _ in range(2):
            self.assertFalse(self.look())
            self.assertTrue(self.look(after=QUIET_LOOK_AFTER_A_MISS_S))
            self.assertIsNone(self.shell.profile_in_use)
            self.finish()
            self.shell._drain_hid_job_completions()
        self.assertEqual(self.shell.profile_in_use, 1)
        self.assertTrue(self.look())

    def test_picking_another_one_meanwhile_does_not_end_it(self) -> None:
        self.controller.silent_about_itself = 99
        self.look()
        self.finish()
        self.shell._drain_hid_job_completions()
        self.shell._hid_executor = None
        self.assertTrue(self.shell.edit_controller_profile(1))
        self.shell._tick_settings_service_tasks(0.0)
        self.assertEqual(self.shown_step(), 10)
        self.assertIsNone(self.shell.profile_in_use)
        self.shell._hid_executor = lambda job, deliver: self.jobs.append((job, deliver))
        self.assertTrue(self.look(after=QUIET_LOOK_AFTER_A_MISS_S))

    def test_one_that_never_said_it_is_not_asked(self) -> None:
        self.shell._hid_executor = None
        self.shell._controller_presence_generation += 1
        self.shell._look_again_for = None
        self.shell.device_service.forget_active_profile()
        self.controller.silent_about_itself = 99
        self.read()
        self.shell._hid_executor = lambda job, deliver: self.jobs.append((job, deliver))
        self.assertFalse(self.look(after=QUIET_LOOK_AFTER_A_MISS_S))

    def test_after_a_switch_from_here_it_is_noticed_again(self) -> None:
        self.controller.silent_about_itself = 1
        self.look()
        self.finish()
        self.shell._drain_hid_job_completions()
        self.shell._hid_executor = None
        self.shell.use_controller_profile(2)
        self.assertEqual(self.shell.profile_in_use, 2)
        self.shell._hid_executor = lambda job, deliver: self.jobs.append((job, deliver))
        self.assertTrue(self.look())

    def test_reading_back_a_restore_does_not_end_it(self) -> None:
        presence = (self.shell._controller_presence_key(), self.shell._controller_presence_generation)
        for snapshot in (_full_snapshot(), empty_snapshot()):
            self.shell._publish_restore_readback(snapshot, *presence)
            self.assertEqual(self.shell.profile_in_use, 3)
            self.assertTrue(self.look())
            self.finish()
            self.shell._drain_hid_job_completions()

    def test_a_read_without_an_answer_about_it_does_not_keep_the_old_one(self) -> None:
        self.shell._hid_executor = None
        self.controller.in_use = 0  # START + D-Pad
        for how in ("settings", "nothing", "error"):
            with self.subTest(how=how):
                self.assertIsNotNone(self.shell.profile_in_use)
                self.controller.silent_about_itself = 99
                answer = {
                    "settings": nullcontext(),
                    "nothing": patch.object(
                        self.settings_service, "get_all_settings", return_value=empty_snapshot()
                    ),
                    "error": patch.object(
                        self.settings_service, "get_all_settings", side_effect=TimeoutError
                    ),
                }[how]
                with answer:
                    self.read()
                self.assertIsNone(self.shell.profile_in_use)
                self.controller.silent_about_itself = 0
                self.read()
                self.assertEqual(self.shell.profile_in_use, 1)

    def test_the_zd_app_can_say_it_when_the_controller_does_not(self) -> None:
        self.shell._hid_executor = None
        self.controller.silent_about_itself = 99
        summary = OfficialAppSummary(active_onboard_profile=2)
        self.shell.device_service.official_app_summary_service.read_summary.return_value = summary
        self.read()
        self.assertIsNone(self.shell.profile_in_use)
        state = self.shell.device_service.state
        self.assertEqual(
            (state.active_onboard_profile, state.summary_sources["active_profile"]),
            (2, "official_app_ui"),
        )
        # It doesn't count as the one in use, which is what the page is about.
        self.assertNotIn("Profile 2 (in use)", frame.profile_names(self.shell))
        self.assertIn("didn't say which one", self.texts())
        self.assertTrue(dpg.get_item_configuration(USE_TAG)["show"])

    def test_the_details_of_an_apply_name_the_profile(self) -> None:
        failure = ApplyFailure(
            setting_label="step_size", error="no", is_transient=False, retry_fn=None
        )
        for failed in ([], [failure]):
            result = ApplyResult(failed=failed, readback_verification=object())
            self.shell._last_apply_result = result
            with patch.object(self.shell, "_render_profile_apply_readback_details"):
                self.shell._show_apply_failure_modal(result)
            self.assertIn("Profile 3", self.texts("apply_failure_modal"))
            dpg.delete_item("apply_failure_modal")

    def test_restore_stays_off_until_everything_is_ticked(self) -> None:
        window = dpg.add_window()
        self.addCleanup(dpg.delete_item, window)
        button = dpg.add_button(
            tag=restore_points.TAG_CONFIRM_RESTORE_BUTTON, parent=window, enabled=False
        )
        for ticked in (False, True):
            with patch.object(restore_points, "is_confirmed", return_value=ticked):
                self.shell._set_hid_flow_buttons_enabled(False)
                self.assertFalse(dpg.get_item_configuration(button)["enabled"])
                self.shell._set_hid_flow_buttons_enabled(True)
                self.assertEqual(dpg.get_item_configuration(button)["enabled"], ticked)

    def test_it_is_not_known_while_something_takes_long(self) -> None:
        # Reading everything, for example. It can be switched meanwhile.
        self.shell._hid_job_in_flight = True
        self.assertFalse(self.look())
        self.assertIsNone(self.shell.profile_in_use)
        self.shell._hid_job_in_flight = False
        self.assertTrue(self.look())
        self.finish()
        self.shell._drain_hid_job_completions()
        self.assertEqual(self.shell.profile_in_use, 3)
        # Nor once this app began to switch it.
        self.shell.use_controller_profile(2)
        self.assertEqual(len(self.jobs), 1)
        self.assertIsNone(self.shell.profile_in_use)
        self.finish()
        self.shell._drain_hid_job_completions()
        self.assertEqual(self.shell.profile_in_use, 2)

    def test_pages_wait_for_a_slow_one(self) -> None:
        self.look()
        self.assertFalse(self.shell.hid_busy)
        state = restore_points._ensure_state(self.shell)
        state.view, state.selected_rp_id = restore_points.VIEW_CONFIRM, "rp"
        with patch("zd_app.ui.app_shell.QUIET_LOOK_WAIT_S", 0.01):
            restore_points._prepare_restore(self.shell, MagicMock(), state)
        self.assertEqual((state.preparing, state.waiting_to_prepare), (False, True))
        self.assertTrue(self.shell.hid_busy)
        self.assertFalse(restore_points.can_prepare_now(self.shell))
        self.shell._quiet_look_is_slow = False
        with patch("zd_app.ui.app_shell.QUIET_LOOK_WAIT_S", 0.01):
            self.assertFalse(self.shell.edit_controller_profile(1))
        # Once it's known to be slow, nothing waits for it again.
        with patch.object(self.shell._quiet_look, "wait") as wait:
            self.shell._finish_quiet_look()
        wait.assert_not_called()
        with patch.object(self.shell, "_set_hid_flow_buttons_enabled") as buttons:
            self.finish()
            self.shell._drain_hid_job_completions()
        buttons.assert_called_once_with(True)
        self.assertFalse(self.shell.hid_busy)
        self.assertTrue(restore_points.can_prepare_now(self.shell))
        self.shell._last_presence_poll = time.time()
        with patch.object(self.shell, "_look_at_the_profile_in_use"):
            self.shell._tick()
        self.shell._request_presence_rebuild.assert_called_with(only="restore_points")
        self.look()
        self.assertFalse(self.shell.hid_busy)
        with patch.object(self.shell, "_set_hid_flow_buttons_enabled") as buttons:
            self.finish()
            self.shell._drain_hid_job_completions()
        buttons.assert_not_called()  # A quick one didn't change them either.

    def test_a_click_waits_for_it_instead_of_being_refused(self) -> None:
        self.look()
        threading.Timer(0.05, self.finish).start()
        self.assertTrue(self.shell.edit_controller_profile(1))
        self.assertEqual(self.shell.edited_profile, 1)
        self.assertFalse(self.shell._hid_job_in_flight)

    def test_an_answer_from_before_a_reconnect_is_not_used(self) -> None:
        self.controller.in_use = 0
        self.look()
        self.shell._controller_presence_generation += 1
        self.finish()
        self.shell._drain_hid_job_completions()
        self.assertEqual(self.shell.profile_in_use, 3)

    def test_a_slow_one_leaves_no_button_off(self) -> None:
        self.look()
        with patch("zd_app.ui.app_shell.QUIET_LOOK_WAIT_S", 0.01):
            self.assertFalse(self.shell.edit_controller_profile(1))
        enabled = lambda: dpg.get_item_configuration("profile_card_1")["enabled"]
        self.shell.refresh_shell()
        self.assertFalse(enabled())
        self.assertIn(i18n.t("apply.busy"), self.shell.note()[0])
        self.finish()
        self.shell._drain_hid_job_completions()
        self.assertTrue(enabled())

    def test_picking_and_using_from_the_page(self) -> None:
        card = "profile_card_2"
        with patch.object(self.shell, "edit_controller_profile") as edit:
            dpg.get_item_callback(card)(card, None, dpg.get_item_user_data(card))
        edit.assert_called_once_with(2)
        # The button does what it says, also if another profile was picked meanwhile.
        said = dpg.get_item_user_data(USE_TAG)
        self.shell.edit_controller_profile(1)
        with patch.object(self.shell, "use_controller_profile") as use:
            dpg.get_item_callback(USE_TAG)(USE_TAG, None, said)
        use.assert_called_once_with(3)
        self.shell.refresh_shell()
        self.assertEqual(dpg.get_item_user_data(USE_TAG), 1)


class SayingWhichProfileTests(_ProfilesInTheAppTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.read()

    def test_results_name_it_and_keep_naming_that_one(self) -> None:
        self.shell._record_settings_apply_result(True, "Sent.", no_restore_point=True)
        result = self.shell._last_result_text()
        self.assertTrue(result.startswith("Sent. (Profile 3)\n"), result)
        self.shell.edit_controller_profile(1)
        newest = render_log_message(self.shell.device_service.event_log[0])
        self.assertTrue(newest.startswith("Sent. (Profile 3)"), newest)

    def apply(self, **edits) -> None:
        for name, value in edits.items():
            self.shell.draft.put(name, value)
        self.shell.apply_changes()

    def test_so_does_what_says_nothing_was_sent_because_of_what_it_has(self) -> None:
        self.controller.steps[2] = 77  # By another app.
        self.apply(step_size=77)
        self.assertEqual(self.sent_writes(), [])
        said = "The controller already had those settings, so nothing was sent. (Profile 3)"
        self.assertEqual(self.shell._last_result_text(), said)
        self.show(1)
        self.assertEqual(self.shell._last_result_text(), said)
        kept = ApplyResult(total_attempted=0, kept_bindings=("A",))
        with patch.object(self.shell, "_apply_snapshot_to_controller", return_value=kept):
            self.apply(step_size=11)
        self.assertIn("(Profile 1)", self.shell._last_result_text())

    def test_so_does_what_says_which_buttons_it_left_alone(self) -> None:
        def unsent() -> ApplyResult:
            return ApplyResult(
                total_attempted=1, kept_bindings=("A",), failed=[
                    ApplyFailure("step_size", "no", True, problem="not_sent", controller_profile=3)
                ],
            )

        with patch.object(self.shell, "_apply_snapshot_to_controller", side_effect=[unsent()]):
            self.apply(step_size=5)
        said = self.shell._last_result_text()
        self.assertIn("Left as they are: A.", said)
        self.assertIn("(Profile 3)", said)
        self.shell._record_local_result(True, "Something else.")
        with patch.object(SettingsApplyCoordinator, "retry_failures", side_effect=[unsent()]):
            self.shell._retry_failed_settings(unsent().failed)
        said = self.shell._last_result_text()
        self.assertIn("Left as they are: A.", said)
        self.assertIn("(Profile 3)", said)

    def test_the_question_before_writing_names_it_and_is_only_about_that_one(self) -> None:
        self.shell._dpg_context_ready = True
        with patch.object(self.points, "capture", side_effect=OSError("disk full")):
            self.apply(step_size=31)
        self.assertIn(
            "goes into the controller's Profile 3.", self.texts(APPLY_NO_RESTORE_POINT_MODAL)
        )
        go_on = dpg.get_item_callback(APPLY_NO_RESTORE_POINT_CONTINUE_BUTTON)
        self.show(1)
        self.assertFalse(dpg.does_item_exist(APPLY_NO_RESTORE_POINT_MODAL))
        go_on()
        self.assertEqual(self.sent_writes(), [])
        self.assertEqual(self.controller.steps, [10, 20, 30, 40])

    def test_so_does_the_question_before_an_import(self) -> None:
        safe_import.open_apply_confirm(self.shell)
        self.assertIn("goes into the controller's Profile 3.", self.texts(safe_import.CONFIRM_MODAL))
        dpg.delete_item(safe_import.CONFIRM_MODAL)

    def test_a_retry_does_not_go_into_another_profile(self) -> None:
        coordinator = SettingsApplyCoordinator(self.settings_service)
        with patch.object(
            self.settings_service,
            "set_step_size_verified",
            return_value=SimpleNamespace(outcome=WriteOutcome.WRITE_FAILED, error_code=31),
        ):
            first = coordinator.apply_snapshot(empty_snapshot(step_size=77))
        self.assertEqual([f.controller_profile for f in first.failed], [3])
        self.shell.edit_controller_profile(2)
        again = coordinator.retry_failures(first.failed, originating_result=first)
        self.assertEqual(self.sent_writes(), [])
        self.assertEqual(again.attempted_labels, ())
        self.assertEqual([f.problem for f in again.failed], ["not_sent"])
        self.assertIn("Profile 3", again.failed[0].error)
        self.assertEqual(again.total_attempted, 1)
        # However often that's tried.
        again = coordinator.retry_failures(again.failed, originating_result=again)
        self.assertEqual(self.sent_writes(), [])
        self.assertEqual([f.problem for f in again.failed], ["not_sent"])
        # Back there, it still can.
        self.shell.edit_controller_profile(3)
        last = coordinator.retry_failures(again.failed, originating_result=again)
        self.assertEqual((last.succeeded, last.failed), (1, []))
        self.assertEqual(self.controller.steps, [10, 20, 77, 40])

    def test_what_was_not_sent_belongs_to_the_profile_it_was_for(self) -> None:
        coordinator = SettingsApplyCoordinator(self.settings_service)

        def pick_another(_seconds: float) -> None:
            self.settings_service.select_profile(1)

        with patch.object(settings_apply_coordinator.time, "sleep", pick_another):
            first = coordinator.apply_snapshot(empty_snapshot(step_size=77))
        self.assertEqual(
            [(f.problem, f.controller_profile) for f in first.failed], [("not_sent", 3)]
        )
        coordinator.retry_failures(first.failed, originating_result=first)
        self.assertEqual(self.sent_writes(), [])
        self.assertEqual(self.controller.steps, [10, 20, 30, 40])

    def test_a_profile_picked_while_it_starts_is_the_one_it_is_for(self) -> None:
        # Also then, the profile it says and the one it can write are the same.
        bind = settings_apply_coordinator.bind_operation_admission
        picks = [1]

        def pick_first(service):
            if picks:
                service.select_profile(picks.pop())
            return bind(service)

        with patch.object(settings_apply_coordinator, "bind_operation_admission", pick_first):
            is_current, _run, profile = settings_apply_coordinator._bind_operation_to_profile(
                self.settings_service
            )
        self.assertEqual((is_current(), profile), (True, 2))

    def test_a_restore_keeps_its_result_and_says_which_profile(self) -> None:
        state = restore_points.RestorePointsScreenState(
            view=restore_points.VIEW_RESULT, result=object()
        )
        self.shell.restore_points_screen_state = state
        self.shell.edit_controller_profile(1)
        self.assertEqual(state.view, restore_points.VIEW_RESULT)
        # It's the same connection still.
        self.assertFalse(state.result_is_from_before)

    def test_picking_another_ends_a_restore_that_was_not_started(self) -> None:
        state = restore_points.RestorePointsScreenState(view=restore_points.VIEW_CONFIRM)
        self.shell.restore_points_screen_state = state
        self.shell.edit_controller_profile(1)
        self.assertEqual(state.view, restore_points.VIEW_DETAIL)
        self.assertIn("looking at Profile 1 now", state.status_text)

    def test_a_retry_still_counts_what_belongs_elsewhere(self) -> None:
        def failure(label: str, profile: int) -> ApplyFailure:
            return ApplyFailure(label, "no", True, lambda: None, controller_profile=profile)

        with patch.object(settings_apply_coordinator, "_bindings_to_keep", return_value=("A",)):
            result = SettingsApplyCoordinator(self.settings_service).retry_failures(
                [failure("binding_A", 3), failure("step_size", 2)]
            )
        self.assertEqual(result.kept_bindings, ("A",))
        self.assertEqual((result.total_attempted, len(result.failed)), (1, 1))

    def test_a_note_added_later_keeps_the_profile(self) -> None:
        message = _with_log_note_keys(
            in_profile("Sent.", 2), "apply.result.no_restore_point_note"
        )
        self.assertTrue(render_log_message(message).startswith("Sent. (Profile 2)\n"))

    def test_a_restore_names_it_in_the_footer_too(self) -> None:
        for sent, named in ((True, True), (False, False)):
            with self.subTest(sent=sent), patch.object(
                self.shell, "_update_apply_status"
            ) as update:
                restore_points._record_restore_footer_result(self.shell, None, sent=sent)
                text = render_log_message(update.call_args.args[0])
                self.assertEqual("(Profile 3)" in text, named, text)

    def test_an_import_names_it_if_anything_was_sent(self) -> None:
        for write, kept, named in (
            ("sent", (), True), ("not_performed", (), False), ("not_performed", ("A",), True)
        ):
            with self.subTest(write, kept=kept):
                self.shell._safe_import_result = ImportResult(
                    ok=True,
                    generated_name="Race",
                    audit=ImportAudit(controller_write=write, kept_bindings=kept),
                )
                safe_import.open_result(self.shell)
                texts = [
                    str(dpg.get_value(item))
                    for item in dpg.get_item_children(safe_import.RESULT_MODAL, 1)
                ]
                dpg.delete_item(safe_import.RESULT_MODAL)
                self.assertEqual(any("(Profile 3)" in text for text in texts), named, texts)


class UnsentEditsTests(_ProfilesInTheAppTestCase):
    """What wasn't applied yet stays with its profile, and only ever goes to that one."""

    def setUp(self) -> None:
        super().setUp()
        self.read()

    def edit(self, step: int) -> None:
        self.shell.draft.put("step_size", step)

    def step(self) -> tuple[int, bool]:
        """What the page shows, and whether that's an edit."""

        draft = self.shell.draft
        self.assertIsNotNone(draft, self.shell.last_snapshot_status)
        return draft.get("step_size"), bool(draft.changes())

    def unplug(self) -> None:
        self.shell.device_service.state.connection_state = "no_device"
        self.shell.device_service.state.stable_identifier = "unknown"
        self.shell._handle_presence_change()

    def plug_in(self, unit: str = "ABC123") -> None:
        state = self.shell.device_service.state
        state.connection_state = "connected"
        state.stable_identifier = f"USB\\VID_413D&PID_2104\\{unit}"
        self.shell._handle_presence_change()

    def read_it(self) -> None:
        self.shell._tick_settings_service_tasks(0.0)

    def test_going_back_and_forth_keeps_them_apart(self) -> None:
        self.edit(31)
        self.show(1)
        self.assertEqual(self.step(), (10, False))
        self.edit(11)
        self.show(2)
        self.assertEqual(self.step(), (20, False))
        self.assertEqual(
            self.shell.note()[0],
            "These are the settings read from Profile 2.\n"
            "Also not applied yet: changes to Profile 1, Profile 3.",
        )
        for number, step in ((3, 31), (1, 11), (3, 31)):
            self.show(number)
            self.assertEqual(self.step(), (step, True))
        self.assertEqual(
            self.shell.note()[0],
            "1 change to Profile 3 isn't applied yet.\n"
            "Also not applied yet: changes to Profile 1.",
        )
        self.assertEqual(self.sent_writes(), [])
        self.assertEqual(self.controller.steps, [10, 20, 30, 40])

    def test_the_page_shows_those_of_its_profile(self) -> None:
        self.open_page("sticks")
        pick = dpg.get_item_callback(frame.PROFILE_TAG)

        def slider() -> int:
            """The one for the step size."""

            return next(
                item for item in dpg.get_all_items()
                if dpg.get_item_type(item) == "mvAppItemType::mvSliderInt"
                and dpg.get_item_configuration(item)["min_value"] == 1
            )

        dpg.get_item_callback(slider())(0, 31)
        pick(0, "Profile 1")
        self.assertIn("Reading Profile 1", self.texts())
        self.read_it()
        self.assertEqual(dpg.get_value(slider()), 10)
        pick(0, "Profile 3 (in use)")
        self.read_it()
        self.assertEqual(dpg.get_value(slider()), 31)
        self.assertEqual(self.sent_writes(), [])

    def test_apply_sends_only_those_of_the_profile_shown(self) -> None:
        self.edit(31)
        self.show(1)
        self.edit(11)
        self.shell.apply_changes()
        self.assertEqual(self.controller.steps, [11, 20, 30, 40])
        self.assertEqual({payload[6] for payload in self.sent_writes()}, {0})
        self.assertEqual(self.step(), (11, False))
        self.show(3)
        self.assertEqual(self.step(), (31, True))
        self.shell.apply_changes()
        self.assertEqual(self.controller.steps, [11, 20, 31, 40])
        self.assertEqual(self.step(), (31, False))

    def test_nothing_is_sent_before_the_profile_was_read(self) -> None:
        self.show(1)
        self.edit(11)
        self.show(3)
        self.shell.edit_controller_profile(1)
        # It was read earlier. The page waits for the new read all the same.
        with patch.object(self.settings_service, "get_all_settings", side_effect=TimeoutError):
            self.read_it()
        self.assertIsNone(self.shell.draft)
        self.shell.apply_changes()
        self.assertEqual(self.sent_writes(), [])
        self.assertEqual(
            self.shell.note()[0].splitlines()[-1], "Also not applied yet: changes to Profile 1."
        )
        self.read()
        self.assertEqual(self.step(), (11, True))

    def test_discarding_leaves_the_other_profiles_alone(self) -> None:
        self.edit(31)
        self.show(1)
        self.edit(11)
        self.shell.discard_changes()
        self.assertEqual(self.step(), (10, False))
        self.show(3)
        self.assertEqual(self.step(), (31, True))

    def test_they_go_on_top_of_what_it_has_by_then(self) -> None:
        a_is = ButtonMapping.controller_button
        self.edit(31)
        self.shell.draft.put("button_bindings", a_is(ControllerButtonTarget.LB), ButtonSlot.A)
        self.show(1)
        self.controller.steps[2] = 31  # Another app did the same,
        self.controller.buttons[2] = 0x0F  # and made A do something else.
        self.show(3)
        draft = self.shell.draft
        self.assertEqual([change.field for change in draft.changes()], ["button_bindings"])
        self.assertEqual(
            draft.was("button_bindings", ButtonSlot.A), a_is(ControllerButtonTarget.A)
        )
        self.assertEqual(
            draft.get("button_bindings", ButtonSlot.A), a_is(ControllerButtonTarget.LB)
        )

    def test_the_same_controller_gets_them_back(self) -> None:
        self.edit(31)
        self.show(1)
        self.edit(11)
        self.unplug()
        self.assertIsNone(self.shell.draft)
        self.assertIsNone(self.shell.glance(3))
        self.shell.apply_changes()
        self.assertEqual(
            self.shell.note(), ("Also not applied yet: changes to Profile 1, Profile 3.", True)
        )
        self.plug_in()
        self.assertIsNone(self.shell.draft)  # Nothing is editable before it's read again.
        self.read_it()
        self.assertEqual(self.shell.edited_profile, 3)  # The one it uses.
        self.assertEqual(self.step(), (31, True))
        self.show(1)
        self.assertEqual(self.step(), (11, True))
        self.assertEqual(self.sent_writes(), [])

    def test_so_it_does_after_a_reconnect_only_the_connection_noticed(self) -> None:
        self.edit(31)
        self.settings_service._identity_change_latched = True
        self.shell._note_a_lost_connection()
        self.assertIsNone(self.shell.draft)
        self.shell.apply_changes()
        self.assertEqual(self.sent_writes(), [])
        self.shell.read_current_connection()
        self.assertEqual(self.step(), (31, True))

    def test_another_controller_gets_none_of_them(self) -> None:
        self.edit(31)
        self.show(1)
        self.edit(11)
        for swap in ("unplugged between", "at once"):
            with self.subTest(swap):
                if swap == "unplugged between":
                    self.unplug()
                self.plug_in("XYZ789" if swap == "unplugged between" else "XYZ790")
                self.shell.apply_changes()
                with patch.object(
                    self.settings_service, "get_all_settings", side_effect=TimeoutError
                ):
                    self.read_it()
                self.shell.apply_changes()  # Also not if it can't be read.
                self.read()
                self.assertEqual(self.step(), (30, False))
                for number, step in ((1, 10), (2, 20), (4, 40)):
                    self.show(number)
                    self.assertEqual(self.step(), (step, False))
                self.assertNotIn("not applied", self.shell.note()[0])
                self.edit(41)
        self.assertEqual(self.sent_writes(), [])


class SavedProfilesTests(_ProfilesInTheAppTestCase):
    """A profile saved on this PC goes onto the page of one of the controller's."""

    def setUp(self) -> None:
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = self.shell.wrapper_profile_store = WrapperProfileStore(folder.name)
        self.shell.rebuild_current_screen = MagicMock()
        self.read()

    def save(self, name: str = "Race", **settings) -> None:
        self.store.save(WrapperProfile(name=name, snapshot=empty_snapshot(**settings)))

    def steps(self) -> tuple[int, int]:
        """What the controller had, and what the page shows."""

        draft = self.shell.draft
        return draft.was("step_size"), draft.get("step_size")

    def test_loading_sends_nothing_until_apply(self) -> None:
        self.save(step_size=77)
        self.shell.load_saved_profile("Race")
        self.assertEqual(self.steps(), (30, 77))
        self.assertEqual(self.sent_writes(), [])
        self.assertEqual(
            self.shell._last_result_text(),
            "Loaded 'Race' into Profile 3 here. Apply sends it to the controller.",
        )
        self.shell.apply_changes()
        self.assertEqual(self.controller.steps, [10, 20, 77, 40])

    def test_it_stays_with_the_profile_it_was_loaded_into(self) -> None:
        self.shell.draft.put("step_size", 31)
        self.show(1)
        self.save(step_size=77)
        self.shell.load_saved_profile("Race")
        self.show(3)
        self.assertEqual(self.steps(), (30, 31))
        self.show(1)
        self.assertEqual(self.steps(), (10, 77))
        self.shell.apply_changes()
        self.assertEqual(self.controller.steps, [77, 20, 30, 40])

    def test_only_what_is_different_is_sent(self) -> None:
        a_is = ButtonMapping.controller_button
        self.save(
            step_size=30,
            button_bindings={ButtonSlot.A: a_is(ControllerButtonTarget.LB)},
        )
        self.shell.load_saved_profile("Race")
        self.assertEqual(
            self.shell.draft.to_send(),
            empty_snapshot(button_bindings={ButtonSlot.A: a_is(ControllerButtonTarget.LB)}),
        )

    def test_another_one_takes_the_place_of_what_was_loaded_before(self) -> None:
        self.save(step_size=77)
        self.save("Aim", vibration=_full_snapshot().vibration)
        self.shell.load_saved_profile("Race")
        self.shell.load_saved_profile("Aim")
        self.assertEqual([c.field for c in self.shell.draft.changes()], ["vibration"])
        self.assertEqual(self.steps(), (30, 30))

    def test_one_that_cannot_be_opened_changes_nothing(self) -> None:
        self.shell.draft.put("step_size", 31)
        self.shell.load_saved_profile("Gone")
        self.assertEqual(self.steps(), (30, 31))
        self.assertIn("Couldn't open that profile", self.shell._last_result_text())

    def test_what_the_controller_did_not_tell_is_left_out_and_named(self) -> None:
        # Or there would be nothing to put back later.
        self.save(step_size=77, vibration=_full_snapshot().vibration)
        with patch.object(
            self.settings_service, "get_all_settings", return_value=empty_snapshot(step_size=30)
        ):
            self.read()
        self.shell.load_saved_profile("Race")
        self.assertEqual(self.shell.draft.to_send(), empty_snapshot(step_size=77))
        said = self.shell._last_result_text()
        self.assertIn("Left out, because LegendCTL can't set them here right now", said)
        self.assertIn("ibration", said)

    def test_there_has_to_be_something_to_load_it_into(self) -> None:
        self.save(step_size=77)
        self.shell.edit_controller_profile(1)
        self.shell.load_saved_profile("Race")  # Profile 1 wasn't read yet.
        self.shell._tick_settings_service_tasks(0.0)
        self.assertEqual(self.steps(), (10, 10))

    def test_saving_keeps_what_the_page_shows_and_says_which_profile(self) -> None:
        self.shell.draft.put("step_size", 31)
        self.shell.save_draft_as("Race")
        self.assertEqual(self.store.load("Race").snapshot.step_size, 31)
        self.assertEqual(self.steps(), (30, 31))
        self.assertEqual(self.sent_writes(), [])
        self.show(1)
        self.assertIn("Saved Profile 3 as 'Race'.", self.shell._last_result_text())

    def test_saving_says_if_an_extra_button_is_not_in_it(self) -> None:
        # Everything else was read, so nothing else would tell.
        binding = ButtonMapping.controller_button(ControllerButtonTarget.A)
        light = next(iter(_full_snapshot().lighting_zones.values()))
        full = replace(
            _full_snapshot(), step_size=30,
            button_bindings=dict.fromkeys(ButtonSlot, binding),
            lighting_zones=dict.fromkeys(LightingZone, light),
            back_paddle_bindings=dict.fromkeys(MacroSlot, BackPaddleBinding(None)),
        )
        held = {k: v for k, v in full.back_paddle_bindings.items() if k is not MacroSlot.M1}
        for snapshot, left_out in (
            (full, False), (replace(full, back_paddle_bindings=held), True)
        ):
            with self.subTest(left_out=left_out):
                with patch.object(
                    self.settings_service, "get_all_settings", return_value=snapshot
                ):
                    self.read()
                self.shell.save_draft_as(f"Race {left_out}")
                said = self.shell._last_result_text()
                self.assertIn(f"Saved Profile 3 as 'Race {left_out}'.", said)
                self.assertEqual("M1" in said, left_out, said)

    def test_replacing_one_asks_and_names_the_profile(self) -> None:
        self.shell._dpg_context_ready = True
        self.save(step_size=77)
        with patch.object(
            self.settings_service, "get_all_settings", return_value=empty_snapshot(step_size=30)
        ):
            self.read()
        self.shell.save_draft_as("race")
        self.assertEqual(self.store.load("Race").snapshot.step_size, 77)
        asked = self.texts(REPLACE_PROFILE_MODAL)
        self.assertIn("'Race' is already saved on this PC", asked)
        self.assertIn("what Profile 3 shows", asked)
        self.assertIn("because they weren't read", asked)  # They would be lost.
        dpg.get_item_callback(f"{REPLACE_PROFILE_MODAL}_yes")()
        self.assertEqual(self.store.load("Race").snapshot.step_size, 30)

    def test_a_late_yes_does_not_save_another_profile_in_its_place(self) -> None:
        self.shell._dpg_context_ready = True
        self.save(step_size=77)
        self.shell.save_draft_as("Race")
        yes = dpg.get_item_callback(f"{REPLACE_PROFILE_MODAL}_yes")
        self.show(1)
        self.assertFalse(dpg.does_item_exist(REPLACE_PROFILE_MODAL))
        yes()
        self.assertEqual(self.store.load("Race").snapshot.step_size, 77)


class RestorePointsOfAProfileTests(_ProfilesInTheAppTestCase):
    def capture(self):
        return self.points.capture(trigger=RestorePointTrigger(type="manual", source_label="test", reason="test"))

    def test_the_first_copy_of_each_profile_is_kept_with_what_the_controller_said(self) -> None:
        # Left from an earlier connection, which may have been another controller.
        self.shell.device_service.state.firmware_version = "1.18"
        self.read()
        self.shell.edit_controller_profile(1)
        self.read()
        self.read()
        points, _skipped = self.points.list_with_skipped()
        self.assertEqual(
            sorted((p.controller_profile, p.snapshot.step_size) for p in points),
            [(1, 10), (3, 30)],
        )
        self.assertEqual({p.device_identity.firmware_version for p in points}, {"1.24"})
        self.assertEqual({p.trigger.type for p in points}, {"first_readable_connect"})

    def test_two_profiles_that_are_the_same_each_get_one(self) -> None:
        self.controller.steps = [30] * 4
        self.controller.buttons = [0x0F] * 4
        self.controller.suffixes = [(1, 1)] * 4
        self.read()
        self.shell.edit_controller_profile(1)
        self.read()
        points, _skipped = self.points.list_with_skipped()
        self.assertEqual(sorted(p.controller_profile for p in points), [1, 3])

    def test_a_firmware_from_before_is_not_taken_for_this_controllers(self) -> None:
        self.shell.device_service.state.firmware_version = "1.18"
        self.controller.silent_about_itself = 99
        self.read()
        (point,) = self.points.list_with_skipped()[0]
        self.assertIsNone(point.device_identity.firmware_version)

    def test_one_goes_back_into_the_profile_it_is_from(self) -> None:
        self.read()
        point = self.capture()
        self.assertEqual((point.controller_profile, point.snapshot.step_size), (3, 30))
        self.shell.edit_controller_profile(1)
        self.read()
        with self.assertRaises(ValueError):
            self.points.prepare_restore(point.id)

        state = restore_points.RestorePointsScreenState()
        self.shell.restore_points_screen_state = state
        with patch.object(self.shell, "rebuild_current_screen"):
            restore_points._on_open_confirm(self.shell, point.id)
        self.assertEqual(self.shell.edited_profile, 3)
        self.assertEqual(state.view, restore_points.VIEW_CONFIRM)
        self.assertEqual(
            state.presence_generation, self.shell._controller_presence_generation
        )
        self.points.prepare_restore(point.id)
        self.assertEqual(self.sent_writes(), [])


if __name__ == "__main__":
    unittest.main()
