"""What reports say about the last read and the last write."""

from __future__ import annotations

import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import dearpygui.dearpygui as dpg

from tests.r2_shell_test_helpers import empty_snapshot, make_shell
from tests.test_apply_changes import Controller, start
from zd_app import i18n
from zd_app.models import WrapperProfile
from zd_app.services.compatibility_report import build_compatibility_report
from zd_app.services import device_service
from zd_app.services.device_service import DeviceService
from zd_app.services.import_classifier import RiskCategory
from zd_app.services.official_app_summary_service import OfficialAppSummary
from zd_app.services.settings_apply_coordinator import ApplyFailure, ApplyResult
from zd_app.services.settings_service import (
    BackPaddleBinding,
    ControllerButtonTarget,
    MacroSlot,
    PollingRate,
    SensitivityAnchor,
    SetPollingRateOutcome,
    TriggerVibrationMode,
    VibrationSettings,
)
from zd_app.storage.restore_point_models import (
    RestoreFieldOutcome,
    RestoreResult,
    RestoreResultLabel,
)
from zd_app.storage.wrapper_profile_store import WrapperProfileError
from zd_app.ui import app_shell
from zd_app.ui.pages import frame
from zd_app.ui.screens import restore_points, safe_import
from zd_app.ui.safe_import_model import ImportAudit

_WEAK, _STRONG = (VibrationSettings(n, n, n, n, TriggerVibrationMode.NATIVE) for n in (11, 85))

_REFUSED = next(
    outcome for outcome in SetPollingRateOutcome
    if not app_shell._settings_outcome_is_success(outcome) and outcome not in app_shell.NEVER_SENT
)


class ReportedResultTests(unittest.TestCase):
    def setUp(self) -> None:
        i18n.set_locale("en")
        dpg.create_context()
        self.addCleanup(dpg.destroy_context)
        self.controller = Controller(start())
        self.shell = shell = make_shell(settings_service=self.controller)
        shell.device_service = self.device = DeviceService()
        self._connect("zd-unit-a")
        shell.last_controller_snapshot = self.controller.held
        self.jobs: list = []
        shell._hid_executor = lambda job, deliver: self.jobs.append((job, deliver))
        shell._fold_official_summary = MagicMock()
        quiet = patch.object(app_shell.time, "sleep")
        quiet.start()
        self.addCleanup(quiet.stop)

    def _start(self, *, keeps=True, outcome=SetPollingRateOutcome.OK) -> None:
        """The weak vibration again, and how the controller takes the next write."""

        self.controller.held = replace(self.controller.held, vibration=_WEAK)
        self.shell.last_controller_snapshot = self.controller.held
        self.controller.keeps_writes, self.controller.outcome = keeps, outcome

    def _connect(self, unit: str | None, kind: str = "zd_ultimate_legend") -> None:
        state = self.device.state
        state.connection_state = "connected" if unit else "no_device"
        state.device_class = kind if unit else "none"
        state.stable_identifier = unit or "unknown"
        self.shell._observe_controller_presence()

    def _run_jobs(self, before_the_result=lambda: None) -> None:
        while self.jobs:
            job, deliver = self.jobs.pop(0)
            try:
                result = job()
            except Exception as exc:
                result = exc
            before_the_result()
            deliver(result)
            self.shell._drain_hid_job_completions()

    def _report(self) -> tuple[str, str, str]:
        report = build_compatibility_report(
            device_state=self.device.state, last_apply_result=self.device.last_apply_result
        )
        read, write = (item.state for item in report.checklist[:2])
        return read, write, report.overall_result

    def _overall(self, key: str) -> str:
        return i18n.t(f"compat_report.overall.{key}")

    # ------------------------------------------------------------------

    def _send(self, **changed) -> None:
        self.shell._send_changes(
            empty_snapshot(**changed),
            self.shell._controller_presence_key(),
            self.shell._controller_presence_generation,
        )

    def _send_vibration(self) -> None:
        self._send(vibration=_STRONG)

    def test_a_late_result_is_not_the_next_controllers(self) -> None:
        for now, kind, said in (
            ("zd-unit-b", "zd_ultimate_legend", "not_tried"),
            ("xinput-slot-0", "generic_xinput", "not_tried"),
            (None, "none", "unknown"),
        ):
            with self.subTest(now):
                self._connect("zd-unit-a")
                self._start()
                self._send_vibration()
                self._run_jobs(lambda: self._connect(now, kind))
                self.assertEqual(self._report()[1], said)
                # It's still told.
                self.assertIn(i18n.t("apply.device_changed_after_write"), self.shell._last_result_text())
                # And it stays away from one that's plugged in later.
                self._connect("zd-unit-c")
                self.assertEqual(self._report()[1], "not_tried")

    def test_it_worked_only_if_it_was_read_back(self) -> None:
        for keeps, outcome, write, overall in (
            (True, SetPollingRateOutcome.OK, "write_ok", "worked"),
            (False, SetPollingRateOutcome.OK, "sent_not_verified", "unconfirmed"),
            (True, _REFUSED, "failed", "mixed"),
        ):
            with self.subTest(write):
                self._start(keeps=keeps, outcome=outcome)
                self._send_vibration()
                self._run_jobs()
                # The read that came after it doesn't change that.
                self.assertEqual(self._report(), ("read_ok", write, self._overall(overall)))

    def test_the_bar_says_ok_only_if_it_was_read_back(self) -> None:
        with dpg.window():
            dpg.add_text(tag="connection_dot")
            dpg.add_text(tag="connection_text")
            frame.build_bar(self.shell)
        self.shell._dpg_context_ready = True
        boom = MagicMock(side_effect=RuntimeError("boom"))
        ok, partial, neither = "OK: ", "Partial: ", ""
        for why, how, send, starts, status in (
            ("kept", {}, None, ok, "ready"),
            ("refused", {"outcome": _REFUSED}, None, partial, "apply_failed"),
            ("not kept", {"keeps": False}, None, neither, "apply_unclear"),
            ("went wrong", {}, boom, partial, "apply_unclear"),
        ):
            with self.subTest(why), patch.object(
                self.controller, "set_vibration", send or self.controller.set_vibration
            ):
                self._start(**how)
                self._send_vibration()
                self._run_jobs()
                said = dpg.get_value(frame.NOTE_TAG)
                self.assertEqual(said, self.shell._last_result_text())
                self.assertEqual(
                    dpg.get_value("connection_text"), i18n.t(f"status.state.{status}")
                )
                self.assertEqual(
                    next((p for p in (ok, partial, "Failed: ") if said.startswith(p)), neither),
                    starts, said,
                )

    def test_what_was_refused_here_says_nothing_about_the_last_write(self) -> None:
        self._send_vibration()
        self._run_jobs()
        before = (self._report(), replace(self.device.state))
        shell, store = self.shell, self.shell.wrapper_profile_store
        shell._dpg_context_ready = True

        def load_a_broken_one() -> None:
            store.load.side_effect = WrapperProfileError("broken")
            shell.load_saved_profile("Mine")

        def apply_while_busy() -> None:
            shell.draft.put("vibration", _WEAK)
            shell._hid_job_in_flight = True
            shell.apply_changes()
            shell._hid_job_in_flight = False

        def save_without_settings() -> None:
            shell._profiles_read.clear()
            shell.save_draft_as("Mine")

        for refused, said in (
            (load_a_broken_one, i18n.t("bar.load_failed", reason="broken")),
            (apply_while_busy, i18n.t("apply.busy")),
            (save_without_settings, i18n.t("apply.profile.save.no_snapshot")),
        ):
            with self.subTest(refused.__name__):
                refused()
                self.assertIn(said, shell.note()[0])
                self.assertEqual(self.jobs, [])
                self.assertEqual((self._report(), self.device.state), before)
        self.assertEqual(before[0][1], "write_ok")
        # There are more of those. A result that's a plain False is always one.
        source = Path(app_shell.__file__).read_text(encoding="utf-8")
        self.assertNotIn("_record_settings_apply_result(False", source)

    def test_a_saved_profile_is_not_a_write_to_the_controller(self) -> None:
        shell = self.shell
        shell.refresh_from_controller()
        self._run_jobs()
        shell.wrapper_profile_store.find.return_value = None
        shell.rebuild_current_screen = MagicMock()
        for save_or_delete in (
            lambda: shell.save_draft_as("Mine"), lambda: shell._delete_wrapper_profile_confirmed("Mine"),
        ):
            save_or_delete()
            self.assertIsNone(self.device.state.last_apply_time)
            self.assertIsNone(self.device.last_apply_result)
            self.assertEqual(self._report()[1], "not_tried")
            self.assertIn("Mine", shell._last_result_text())

    def test_a_result_is_not_shown_for_another_controller(self) -> None:
        about, said = self.shell._record_settings_apply_result, self.shell._last_result_text
        self.shell._dpg_context_ready = True
        for way in (("zd-unit-b",), (None, "zd-unit-b"), (None, "zd-unit-a")):
            for text, ok in (("fine", True), ("failed", False), ("nothing", None)):
                with self.subTest(way=way, text=text):
                    self._connect("zd-unit-a")
                    about(ok, text)
                    shown = text if ok is None else f"{text} (Profile 1)"
                    self.assertEqual(said(), shown)
                    for unit in way:
                        self._connect(unit)
                    kept = ok is not True and way[-1] == "zd-unit-a"
                    self.assertEqual(said(), shown if kept else "")
                    self.assertEqual(self.shell._apply_status_message is None, not kept)
                    # The compatibility report goes by this one.
                    if way[-1] != "zd-unit-a":
                        self.assertIsNone(self.device.state.last_write_result)
        # One about a controller that left is still true.
        self._connect(None)
        about(False, "may have been written")
        self._connect("zd-unit-b")
        self.assertEqual(said(), "may have been written (Profile 1)")

    def test_a_restore_that_stopped_says_whether_anything_went_out(self) -> None:
        self._send_vibration()
        self._run_jobs()
        for sent, left, said in (
            (False, False, "write_ok"), (True, False, "unknown"),
            (False, True, "write_ok"), (True, True, "unknown"),
        ):
            with self.subTest(sent=sent, left=left):
                self._connect("zd-unit-a")
                self.device.record_apply_result(True, "fine")
                self.controller.setting_writes_begun = 1.0
                state = restore_points.RestorePointsScreenState(view=restore_points.VIEW_IN_PROGRESS)
                state.selected_rp_id = "rp"
                state.prepared_restore = MagicMock(restore_point_id="rp")
                self.shell.restore_points_screen_state = state

                def restore(*_args, **_kwargs):
                    if sent:
                        self.controller.setting_writes_begun = 2.0
                    raise RuntimeError("boom")

                self.shell.restore_point_service = MagicMock(restore=restore)
                with patch.object(
                    restore_points, "_identity_acknowledgement_is_current", return_value=True
                ), patch.object(
                    restore_points, "_prepared_session_matches_cached", return_value=True
                ), patch.object(self.shell, "rebuild_current_screen"), patch.object(
                    restore_points.logger, "error"
                ):
                    restore_points._execute_restore(self.shell)
                    self.assertEqual(len(self.jobs), 1)
                    self._run_jobs(lambda: left and self._connect(None))
                self.assertEqual(self._report()[1], said)

    def test_an_import_says_sent_only_if_something_surely_was(self) -> None:
        def result(*problems, worked=0):
            return ApplyResult(
                total_attempted=len(problems) + worked, succeeded=worked,
                attempted_labels=("x",) * (worked + sum(p != "not_sent" for p in problems)),
                failed=[ApplyFailure("x", "", True, problem=p) for p in problems],
            )

        for went, said in (
            (result(), "not_performed"), (result("not_sent"), "not_performed"),
            (result("unknown"), "unknown"), (result("unknown", "not_sent"), "unknown"),
            (result("unknown", "failed"), "sent"), (result("unknown", worked=1), "sent"),
        ):
            with self.subTest(went.failed, worked=went.succeeded):
                self.assertEqual(app_shell._import_write_state(went), said)
        self.assertEqual(
            safe_import._write_status_text(ImportAudit(controller_write="unknown")),
            i18n.t("status.state.apply_unclear"),
        )

    def test_a_curve_that_was_left_out_is_told_and_is_not_a_failure(self) -> None:
        curve = tuple(SensitivityAnchor(n * 10, n * 10) for n in range(8))
        self.controller.supports_8point_sensitivity = lambda: False
        for also, wrote in (({}, "not_tried"), ({"vibration": _STRONG}, "write_ok")):
            with self.subTest(also=also):
                self._send(sensitivity_left_8point=curve, **also)
                self._run_jobs()
                self.assertEqual(self._report()[1], wrote)
                self.assertIn(
                    i18n.t("apply.result.sens_curve_left_out"), self.shell._last_result_text()
                )
                found = self.shell._last_apply_result.readback_verification
                self.assertEqual(
                    [field.field_name for field in found.fields] if found else [], list(also)
                )

    def test_an_extra_button_is_told_like_any_other_setting(self) -> None:
        nothing, a = (BackPaddleBinding(t) for t in (None, ControllerButtonTarget.A))
        boom = MagicMock(side_effect=RuntimeError("boom"))
        for how, send, write, overall in (
            ({}, None, "write_ok", "worked"),
            ({"keeps": False}, None, "sent_not_verified", "unconfirmed"),
            ({"outcome": _REFUSED}, None, "failed", "mixed"),
            ({}, boom, "unknown", "unknown"),
        ):
            with self.subTest(write), patch.object(
                self.controller, "set_back_paddle_binding",
                send or self.controller.set_back_paddle_binding,
            ):
                self._start(**how)
                self.controller.held = replace(
                    self.controller.held, back_paddle_bindings={MacroSlot.M1: nothing}
                )
                self._send(back_paddle_bindings={MacroSlot.M1: a})
                self._run_jobs()
                self.assertEqual(self._report(), ("read_ok", write, self._overall(overall)))

    def test_it_does_not_say_sent_if_sending_went_wrong(self) -> None:
        self.controller.set_vibration = MagicMock(side_effect=RuntimeError("boom"))
        self._send_vibration()
        self._run_jobs()
        self.assertEqual(self._report()[1:], ("unknown", self._overall("unknown")))
        self.assertIn(i18n.t("apply.result.some_unknown", n=1), self.shell._last_result_text())

    def test_what_counts_most_when_more_went_wrong(self) -> None:
        def result(*problems, mismatched=0):
            labels = [f"button_{n}" for n in range(1, len(problems) + 1)]
            return ApplyResult(
                total_attempted=len(labels), attempted_labels=tuple(labels),
                failed=[ApplyFailure(label, "", True, problem=p) for label, p in zip(labels, problems)],
                readback_verification=SimpleNamespace(
                    mismatched=mismatched, could_not_verify=0, verified_matched=0,
                    write_failed=problems.count("failed"), not_sent=0,
                    write_unknown=problems.count("unknown"),
                ),
            )

        for went, known in (
            (result("unknown"), None),
            (result("unknown", "failed"), True),
            (result("failed", "not_sent"), True),
            (result("unknown", mismatched=1), False),
            (result("unknown", "not_sent"), None),
            (result("not_sent", "not_sent"), False),
        ):
            with self.subTest(went.failed):
                self.assertIs(app_shell._known_how_it_went(went), known)
                # An import tells it the same way.
                self.shell._last_apply_result = went
                self.shell._safe_import_result = SimpleNamespace(audit=ImportAudit())
                with patch.object(self.shell, "rebuild_current_screen"), patch.object(
                    self.shell, "_open_profile_apply_readback_details_modal"
                ):
                    self.shell._commit_safe_import_apply_result("Mine", apply_to_controller=True)
                self.assertEqual(self._report()[1], {
                    None: "unknown", True: "failed", False: "sent_not_verified"
                }[known])

    def test_what_a_profile_never_sent_is_not_a_failed_write(self) -> None:
        self.controller.set_polling_rate = lambda _rate: SimpleNamespace(
            outcome=SetPollingRateOutcome.NOT_SENT, error_code=None
        )
        self.shell._record_wear_event = MagicMock()
        self._send(vibration=_STRONG, polling_rate=PollingRate.HZ_1000)
        self._run_jobs()
        said = self.shell._last_result_text()
        self.assertIn(i18n.t("apply.changes.partial", m=1, n=1, k=0), said)
        self.assertIn(i18n.t("apply.result.some_not_sent", n=1), said)
        details = self.shell._record_wear_event.call_args.kwargs["details"]
        self.assertEqual(
            {name: details[name] for name in details if name.endswith(("count", "attempted", "succeeded"))},
            {"succeeded": 1, "total_attempted": 1, "failed_count": 0, "unknown_count": 0,
             "not_sent_count": 1},
        )
        found = self.shell._last_apply_result.readback_verification
        self.assertEqual((found.wrote_succeeded, found.write_failed, found.not_sent), (1, 0, 1))
        self.assertFalse(app_shell._all_read_back(self.shell._last_apply_result))
        self.assertNotIn(i18n.t("apply.result.readback_all_verified"), said)

    def test_a_restore_that_went_wrong_while_sending(self) -> None:
        def field(name, problem):
            return RestoreFieldOutcome(name, problem is None, None, None, write_problem=problem)

        for problem, mismatched, failed, write in (
            ("unknown", 0, 0, "unknown"),
            ("unknown", 1, 0, "sent_not_verified"),
            ("unknown", 0, 1, "failed"),
            ("not_sent", 0, 0, "sent_not_verified"),
            ("partly_sent", 0, 0, "sent_not_verified"),
        ):
            with self.subTest(problem, mismatched=mismatched, failed=failed):
                restore_points._record_restore_footer_result(
                    self.shell,
                    RestoreResult(
                        RestoreResultLabel.PARTIALLY_RESTORED, 2, 1, failed, 0, 1, mismatched,
                        (field("vibration", None), field("back_paddle_bindings", problem)),
                        None, "now", write_unknown=int(problem == "unknown"),
                    ),
                )
                self.assertEqual(self._report()[1], write)

    def test_a_restore_that_could_not_read_back(self) -> None:
        self.device.record_settings_read(True)
        self.shell._publish_restore_readback(
            None, self.shell._controller_presence_key(), self.shell._controller_presence_generation
        )
        self.assertEqual(self._report()[0], "failed")

    # ------------------------------------------------------------------

    def _plug_in(self, *zd_units: str, gamepad: bool = False):
        """What Windows lists from now on, for the real DeviceService."""

        entries = [{"instance_id": unit} for unit in zd_units]
        for target, name, value in (
            (self.device, "_find_zd_entries", entries),
            (device_service, "get_connected_controllers", [0] if gamepad else []),
            (device_service, "describe_battery_level", "Full"),
            (self.device, "_schedule_model_fingerprint_collection", None),
        ):
            patcher = patch.object(target, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_late_controller_is_not_read_as_the_gamepad_before_it(self) -> None:
        shell = self.shell
        shell.rebuild_current_screen = MagicMock()
        shell.last_controller_snapshot = None
        shell._handle_presence_change()
        self._plug_in(gamepad=True)
        self.device.refresh_state()
        shell._handle_presence_change()
        self.assertEqual(shell._controller_presence_key()[2], "xinput-slot-0")
        # The watchdog can be told before the poll. First it isn't one, then it is.
        for units, identity in (((), None), (("zd-unit-b",), "zd-unit-b")):
            with self.subTest(units=units):
                shell.attach_settings_service(self.controller)
                self._plug_in(*units, gamepad=True)
                shell._tick_settings_service_tasks(1.0)
                self.assertEqual(len(self.jobs), len(units))
                shell._handle_presence_change()  # The next poll finds nothing new.
                self.assertFalse(shell._needs_hydration)
                self._run_jobs()
                self.assertEqual(shell.last_snapshot_identity, identity)
                self.assertEqual(self._report()[0], "read_ok" if units else "not_tried")

    def test_a_gamepad_is_never_read_as_one(self) -> None:
        self._connect("xinput-slot-0", "generic_xinput")
        self.controller.get_all_settings = MagicMock(side_effect=AssertionError("read"))
        self.shell.refresh_from_controller()
        self._run_jobs()
        self.controller.get_all_settings.assert_not_called()
        self.assertEqual(self._report()[0], "failed")
        self.assertIsNone(self.shell.last_controller_snapshot)

    def test_what_zds_app_showed_with_nothing_connected_is_not_kept(self) -> None:
        summary = OfficialAppSummary("Full", "1.13", 3, "5 min")
        for before, after in (
            (None, "zd-unit-b"), (None, "pad"), ("zd-unit-b", "zd-unit-b"),
        ):
            with self.subTest(before=before, after=after):
                self.device = self.shell.device_service = DeviceService()
                if before:
                    self._plug_in(before)
                    self.device.refresh_state()
                self._plug_in()
                self.device.refresh_state()
                self.device._apply_official_app_summary(summary)
                state = self.device.state
                self.assertEqual((state.firmware_version, state.active_onboard_profile), ("1.13", 3))
                # It stays for as long as nothing is connected.
                self.device.refresh_state()
                self.assertEqual(state.firmware_version, "1.13")
                self._plug_in(*([after] if after != "pad" else []), gamepad=True)
                self.device.refresh_state()
                self.assertEqual(state.connection_state, "connected")
                self.assertEqual((state.firmware_version, state.active_onboard_profile), ("Unknown", 1))
                self.assertIsNone(state.last_read_time)
                self.assertEqual(state.summary_sources["firmware"], "unknown")
                # And what it shows from then on is kept again.
                self.device._apply_official_app_summary(summary)
                self.device.refresh_state()
                self.assertEqual(state.firmware_version, "1.13")

    def test_a_retry_tells_only_what_is_still_unclear(self) -> None:
        unclear = i18n.t("apply.result.write_unverified")
        nothing = i18n.t("apply.result.nothing_sent", n=1)
        self.controller.set_vibration = lambda _v: SimpleNamespace(outcome=_REFUSED, error_code=None)
        set_step_size = self.controller.set_step_size
        self.controller.set_step_size_verified = lambda value: SimpleNamespace(
            **vars(set_step_size(value)), verify_inconclusive=True
        )
        for keeps, left in ((True, ()), (False, ("step_size",))):
            with self.subTest(keeps=keeps):
                self._start(keeps=keeps)
                self.controller.held = replace(self.controller.held, step_size=1)
                self._send(vibration=_STRONG, step_size=90)
                self._run_jobs()
                last = self.shell._last_apply_result
                # What the last read confirmed isn't unclear any more.
                self.assertEqual(last.unverified_writes, left)
                self.controller.set_vibration = lambda _v: SimpleNamespace(
                    outcome=SetPollingRateOutcome.NOT_SENT, error_code=None
                )
                last.sensitivity_downgrades = ("sens_left",)
                self.shell._retry_failed_settings(list(last.failed), originating_result=last)
                self._run_jobs()
                said = self.shell._last_result_text()
                self.assertIn(nothing, said)
                # It sent nothing, so it can't have written something unclear.
                self.assertNotIn(unclear, said)
                downgraded = i18n.t("apply.result.sens_8point_downgraded")
                self.assertNotIn(downgraded, said)
                # Nor does it say so about what it didn't send again.
                sent = SimpleNamespace(outcome=SetPollingRateOutcome.OK, error_code=None)
                self.controller.set_vibration = lambda _v: sent
                self.shell._retry_failed_settings(list(last.failed), originating_result=last)
                self._run_jobs()
                said = self.shell._last_result_text()
                self.assertIn(i18n.t("apply.retry.success", n=1), said)
                self.assertNotIn(unclear, said)
                self.assertNotIn(downgraded, said)
                last.sensitivity_downgrades += ("vibration",)
                last.unverified_writes += ("vibration",)
                self.shell._retry_failed_settings(list(last.failed), originating_result=last)
                self._run_jobs()
                said = self.shell._last_result_text()
                self.assertIn(downgraded, said)
                # Reading everything back says more than that it's unclear.
                self.assertNotIn(unclear, said)
                self.assertIn(
                    i18n.t("apply.result.readback_mismatch", n=1 if keeps else 2), said
                )
                self.controller.set_vibration = lambda _v: SimpleNamespace(
                    outcome=_REFUSED, error_code=None
                )

    def test_a_retry_is_not_called_confirmed(self) -> None:
        # Nothing reads it back.
        failure = ApplyFailure("vibration", "no", True, retry_fn=MagicMock())
        self.shell._apply_coordinator = SimpleNamespace(
            retry_failures=lambda *_a, **_k: ApplyResult(1, 1, ("vibration",), ("vibration",))
        )
        self.shell._retry_failed_settings([failure])
        self._run_jobs()
        self.assertEqual(self._report()[1], "sent_not_verified")

    def test_a_safe_import_worked_only_if_it_was_all_read_back(self) -> None:
        shell = self.shell
        for keeps, outcome, said, told in (
            (True, SetPollingRateOutcome.OK, "write_ok", "Saved profile: "),
            (False, SetPollingRateOutcome.OK, "sent_not_verified", "read-back differs on: vibration"),
            (None, SetPollingRateOutcome.OK, "sent_not_verified", "could not be confirmed"),
            (True, _REFUSED, "failed", "1 failed"),
        ):
            with self.subTest(said):
                self._start(keeps=keeps is not False, outcome=outcome)
                shell.restore_point_service.read_current_state_with_provenance.side_effect = (
                    lambda: (self.controller.held if keeps is not None else empty_snapshot(), {}, {})
                )
                shell._safe_import_result = SimpleNamespace(
                    profile=WrapperProfile("Import", empty_snapshot(vibration=_STRONG)),
                    generated_name="Imported", audit=ImportAudit(),
                    categories={RiskCategory.COSMETIC: []},
                )
                shell._safe_import_selected = {RiskCategory.COSMETIC}
                with patch.object(shell, "_defer_modal_swap"), patch.object(
                    shell, "rebuild_current_screen"
                ), patch.object(app_shell, "safe_import"), patch.object(
                    app_shell.dpg, "does_item_exist", return_value=False
                ):
                    shell.safe_import_apply(apply_to_controller=True)
                    self._run_jobs()
                self.assertEqual(self.controller.sent[-1], ("vibration", _STRONG))
                self.assertEqual(self._report()[1], said)
                text = shell._last_result_text()
                self.assertIn(told, text)
                self.assertIn("Saved profile: ", text)
                self.assertFalse("differs" in text and "could not be confirmed" in text)

    def test_an_import_that_read_nothing_back_says_nothing_about_reading(self) -> None:
        shell = self.shell
        for outcome, answers, said, hydrates in (
            (_REFUSED, True, "read_ok", True),  # Not everything was sent, so it didn't look.
            (SetPollingRateOutcome.OK, False, "failed", False),
            (SetPollingRateOutcome.OK, True, "read_ok", False),
        ):
            with self.subTest(outcome=outcome, answers=answers):
                self._start(outcome=outcome)
                self.device.record_settings_read(True)
                shell._needs_hydration = False
                read = shell.restore_point_service.read_current_state_with_provenance
                read.reset_mock()
                read.side_effect = (
                    (lambda: (self.controller.held, {}, {})) if answers else OSError("no answer")
                )
                shell._safe_import_result = SimpleNamespace(
                    profile=WrapperProfile("Import", empty_snapshot(vibration=_STRONG)),
                    generated_name="Imported", audit=ImportAudit(),
                    categories={RiskCategory.COSMETIC: []},
                )
                shell._safe_import_selected = {RiskCategory.COSMETIC}
                with patch.object(shell, "_defer_modal_swap"), patch.object(
                    shell, "rebuild_current_screen"
                ), patch.object(app_shell, "safe_import"), patch.object(
                    app_shell.dpg, "does_item_exist", return_value=False
                ):
                    shell.safe_import_apply(apply_to_controller=True)
                    self._run_jobs()
                self.assertEqual(read.called, not hydrates)
                self.assertEqual(self._report()[0], said)
                # What was there before the import is not offered either way.
                held = self.controller.held if answers and not hydrates else None
                self.assertEqual(shell.last_controller_snapshot, held)
                self.assertEqual(shell._needs_hydration, hydrates)

    def test_a_read_counts_once_it_read_the_settings(self) -> None:
        self.assertEqual(self._report()[0], "not_tried")
        key, generation = self.shell._controller_presence_key(), self.shell._controller_presence_generation
        for outcome, said in (
            (app_shell._RefreshReadResult(self.controller.held, None, 0, key, generation), "read_ok"),
            (app_shell._RefreshReadFailure(TimeoutError("no answer"), key, generation), "failed"),
            (app_shell._RefreshReadResult(empty_snapshot(), None, 0, key, generation), "failed"),
            (app_shell._RefreshReadResult(self.controller.held, None, 0, key, generation), "read_ok"),
        ):
            with self.subTest(said):
                self.shell._refresh_read_on_done(outcome)
                self.assertEqual(self._report()[0], said)
                if said == "failed":
                    self.assertEqual(self._report()[2], self._overall("mixed"))
        self.device._clear_retained_read_state_for_identity_change()
        self.assertEqual(self._report()[0], "not_tried")


if __name__ == "__main__":
    unittest.main()
