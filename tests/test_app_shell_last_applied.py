"""Apply-pipeline tests for the Last-Applied record (Device-vs-Profile Phase 2).

Pins the recording contract end to end through the real shell pipeline (sync
mode — ``hid_executor=None`` runs each job inline):

- the named-profile apply writes a record (right name / include_device /
  failed-label list / as-applied snapshot / fresh UTC timestamp);
- Safe Import's Save + Apply writes a record under the saved profile name;
- a storage failure NEVER affects the apply result (best-effort contract);
- a successful retry removes exactly the recovered labels from the stored
  record and leaves everything else (timestamp included) alone;
- per-field writes and shells without a store wired never record.

Harness shape follows tests/test_app_shell_hid_busy_guard.py (whose
``_RecordingService`` / ``_capture_widget_state`` are imported — same
precedent as that file importing the restore-points screen helpers).
Timestamp assertions are now-relative (time-rot rule).
"""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from tests.r2_shell_test_helpers import empty_snapshot
from tests.test_app_shell_hid_busy_guard import (
    _OK_OUTCOME,
    _RecordingService,
    _capture_widget_state,
)
from zd_app.models import AppSettings, DeviceState, WrapperProfile
from zd_app.services.settings_apply_coordinator import ApplyFailure, ApplyResult
from zd_app.services.settings_service import (
    ButtonSlot,
    ButtonMapping,
    ControllerButtonTarget,
    PollingRate,
    SensitivityAnchor,
    SettingsService,
    TriggerVibrationMode,
    VibrationSettings,
)
from zd_app.storage.last_applied_store import (
    LastAppliedRecord,
    LastAppliedStore,
    utc_now_iso_z,
)
from zd_app.ui.app_shell import AppShell
from zd_app.ui.screens import safe_import as safe_import_screen


_UNIT_A = r"USB\VID_413D&PID_2104\UNIT-A"
_UNIT_B = r"USB\VID_413D&PID_2104\UNIT-B"


def _make_shell(settings_service=None, *, last_applied_store=None) -> AppShell:
    """Sync-mode shell (mirrors the busy-guard helper + the Phase-2 store)."""

    settings_store = MagicMock()
    settings_store.load.return_value = AppSettings()
    device_service = MagicMock()
    device_service.state = DeviceState(
        connection_state="connected",
        device_class="zd_ultimate_legend",
        stable_identifier=_UNIT_A,
    )
    device_service.recent_events.return_value = []
    device_service.summary_source_summary.return_value = "Not verified"
    device_service.last_read_duration_ms = None
    device_service.last_write_duration_ms = None
    profile_service = MagicMock()
    profile_service.pending_changes_count.return_value = 0
    wrapper_profile_store = MagicMock()
    wrapper_profile_store.list_profiles.return_value = []
    restore_point_service = MagicMock()
    restore_point_service.capture.return_value = SimpleNamespace(
        id="rp_last_applied_test",
        title="Last applied test restore point",
    )
    shell = AppShell(
        device_service=device_service,
        profile_service=profile_service,
        diagnostics_service=MagicMock(),
        settings_store=settings_store,
        settings_service=settings_service,
        wrapper_profile_store=wrapper_profile_store,
        restore_point_service=restore_point_service,
        last_applied_store=last_applied_store,
    )
    # The injected service keeps automatic captures deterministic and in-memory.
    shell.refresh_shell = lambda: None
    shell.rebuild_current_screen = lambda: None
    return shell


class _FailingVibrationService(_RecordingService):
    """Every setter ACKs except vibration, which reports write_failed."""

    def set_vibration(self, settings):
        self.write_calls["set_vibration"] += 1
        return SimpleNamespace(
            outcome=SimpleNamespace(name="WRITE_FAILED", value="write_failed"),
            error_code=None,
        )


class _ExplodingStore:
    """A store whose save always raises — the best-effort contract's foil."""

    def __init__(self) -> None:
        self.save_attempts = 0

    def save_for_controller(self, record, stable_identifier) -> None:
        self.save_attempts += 1
        raise OSError("disk full")

    def load_for_controller(self, stable_identifier):
        return None


def _assert_fresh_utc(testcase: unittest.TestCase, stamp: str) -> None:
    parsed = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=timezone.utc
    )
    age = datetime.now(timezone.utc) - parsed
    testcase.assertGreaterEqual(age, timedelta(seconds=-5))
    testcase.assertLess(age, timedelta(minutes=2))


_APPLY_SNAPSHOT = empty_snapshot(
    polling_rate=PollingRate.HZ_8000,
    step_size=146,
    vibration=VibrationSettings(10, 20, 30, 40, TriggerVibrationMode.NATIVE),
)


class NamedApplyRecordingTests(unittest.TestCase):
    def _apply(self, shell, name="race day", include_device=True) -> None:
        with patch("zd_app.ui.app_shell.time.sleep"):
            _capture_widget_state(
                lambda: shell._apply_wrapper_profile_snapshot(
                    name, _APPLY_SNAPSHOT, include_device=include_device
                )
            )

    def test_apply_writes_record_with_name_and_snapshot(self) -> None:
        with TemporaryDirectory() as tmp:
            store = LastAppliedStore(base_dir=tmp)
            shell = _make_shell(
                _RecordingService(empty_snapshot()), last_applied_store=store
            )
            self._apply(shell)
            record = store.load()
        self.assertIsNotNone(record)
        self.assertEqual(record.profile_name, "race day")
        self.assertTrue(record.include_device)
        self.assertEqual(record.failed_fields, ())
        # The record holds exactly what the coordinator received, codec
        # round-tripped losslessly.
        self.assertEqual(record.snapshot, _APPLY_SNAPSHOT)
        _assert_fresh_utc(self, record.applied_at)
        # The apply itself succeeded as usual.
        recorded = shell.device_service.record_apply_result.call_args
        self.assertIs(recorded.args[0], True)

    def test_apply_records_include_device_false(self) -> None:
        with TemporaryDirectory() as tmp:
            store = LastAppliedStore(base_dir=tmp)
            shell = _make_shell(
                _RecordingService(empty_snapshot()), last_applied_store=store
            )
            self._apply(shell, include_device=False)
            record = store.load()
        self.assertFalse(record.include_device)

    def test_apply_records_failed_setting_labels(self) -> None:
        with TemporaryDirectory() as tmp:
            store = LastAppliedStore(base_dir=tmp)
            shell = _make_shell(
                _FailingVibrationService(empty_snapshot()), last_applied_store=store
            )
            self._apply(shell)
            record = store.load()
        self.assertEqual(record.failed_fields, ("vibration",))
        # The partial-failure banner still fired exactly as before.
        recorded = shell.device_service.record_apply_result.call_args
        self.assertIs(recorded.args[0], False)

    def test_disconnect_marks_every_unwritten_field_failed_end_to_end(self) -> None:
        path_a = (
            r"\\?\hid#vid_413d&pid_2104&mi_02#7&a"
            r"#{4d1e55b2-f16f-11cf-88cb-001111000030}"
        )
        write_events: list[int] = []

        def write_file(handle: int, _payload: bytes) -> tuple[bool, int, int]:
            write_events.append(handle)
            return False, 1167, 0

        service = SettingsService(
            enumerate_paths=lambda: [path_a],
            open_write_handle=lambda _path: (0xA001, 0),
            write_file=write_file,
            close_handle=lambda _handle: True,
            sleep=lambda _seconds: None,
        )
        service._polling_rate_suffix = b"\x02\x02"  # Already read.
        with TemporaryDirectory() as tmp:
            store = LastAppliedStore(base_dir=tmp)
            shell = _make_shell(service, last_applied_store=store)
            self._apply(shell)

            result = shell._last_apply_result
            self.assertIsNotNone(result)
            failed_labels = [failure.setting_label for failure in result.failed]
            self.assertEqual(
                failed_labels,
                ["polling", "vibration", "step_size"],
            )
            self.assertEqual(write_events, [0xA001])
            self.assertTrue(
                all(failure.retry_fn is not None for failure in result.failed)
            )
            self.assertTrue(
                all(
                    "not written" in failure.error.lower()
                    for failure in result.failed[1:]
                )
            )

            verification = result.readback_verification
            self.assertIsNotNone(verification)
            self.assertEqual(verification.wrote_succeeded, 0)
            self.assertEqual(verification.write_failed, 3)
            self.assertEqual(verification.could_not_verify, 0)
            self.assertTrue(
                all(not field.write_succeeded for field in verification.fields)
            )

            record = store.load_for_controller(_UNIT_A)
            self.assertIsNotNone(record)
            self.assertEqual(record.failed_fields, tuple(failed_labels))

            # Retry owns the complete failure set, but the service is still
            # identity-latched. It must retain every failure without another
            # write or independently admitting a replacement controller.
            with patch("zd_app.ui.app_shell.time.sleep"):
                _capture_widget_state(
                    lambda: shell._retry_failed_settings(
                        list(result.failed),
                        originating_result=result,
                    )
                )
            retry_result = shell._last_apply_result
            self.assertEqual(
                [failure.setting_label for failure in retry_result.failed],
                failed_labels,
            )
            self.assertEqual(write_events, [0xA001])

    def test_retried_skipped_fallback_strips_unsent_8point_rider(self) -> None:
        path_a = (
            r"\\?\hid#vid_413d&pid_2104&mi_02#7&a"
            r"#{4d1e55b2-f16f-11cf-88cb-001111000030}"
        )
        handles = iter((0xA001, 0xA002))
        write_events: list[int] = []

        def write_file(handle: int, payload: bytes) -> tuple[bool, int, int]:
            write_events.append(handle)
            if len(write_events) == 1:
                return False, 1167, 0
            return True, 0, len(payload)

        service = SettingsService(
            enumerate_paths=lambda: [path_a],
            open_write_handle=lambda _path: (next(handles), 0),
            write_file=write_file,
            close_handle=lambda _handle: True,
            sleep=lambda _seconds: None,
        )
        service._polling_rate_suffix = b"\x02\x02"  # Already read.
        service.supports_8point_sensitivity = lambda: False  # type: ignore[method-assign]
        left_3point = (
            SensitivityAnchor(0, 0),
            SensitivityAnchor(50, 40),
            SensitivityAnchor(100, 100),
        )
        left_8point = tuple(SensitivityAnchor(i * 10, i * 10) for i in range(8))
        snapshot = empty_snapshot(
            polling_rate=PollingRate.HZ_1000,
            sensitivity_left=left_3point,
            sensitivity_left_8point=left_8point,
        )

        with TemporaryDirectory() as tmp:
            store = LastAppliedStore(base_dir=tmp)
            shell = _make_shell(service, last_applied_store=store)
            shell.refresh_from_controller = MagicMock()
            with patch("zd_app.ui.app_shell.time.sleep"):
                _capture_widget_state(
                    lambda: shell._apply_wrapper_profile_snapshot(
                        "fallback retry",
                        snapshot,
                    )
                )

            apply_result = shell._last_apply_result
            self.assertEqual(
                [failure.setting_label for failure in apply_result.failed],
                ["polling", "sens_left"],
            )
            self.assertEqual(apply_result.sensitivity_downgrades, ())
            before_retry = store.load_for_controller(_UNIT_A)
            self.assertEqual(before_retry.failed_fields, ("polling", "sens_left"))
            self.assertEqual(before_retry.snapshot.sensitivity_left_8point, left_8point)

            # stop() is the SettingsService contract's explicit latch reset.
            service.stop()
            self.assertEqual(service.start().value, "ok")
            service._polling_rate_suffix = b"\x02\x02"  # Read again.
            with patch("zd_app.ui.app_shell.time.sleep"):
                _capture_widget_state(
                    lambda: shell._retry_failed_settings(
                        list(apply_result.failed),
                        originating_result=apply_result,
                    )
                )

            retry_result = shell._last_apply_result
            after_retry = store.load_for_controller(_UNIT_A)

        self.assertEqual(retry_result.failed, [])
        self.assertEqual(retry_result.sensitivity_downgrades, ("sens_left",))
        self.assertEqual(after_retry.failed_fields, ())
        self.assertIsNone(after_retry.snapshot.sensitivity_left_8point)
        self.assertEqual(after_retry.snapshot.sensitivity_left, left_3point)
        self.assertEqual(write_events, [0xA001, 0xA002, 0xA002])

    def test_downgraded_apply_records_the_sent_3point_curve_after_round_trip(self) -> None:
        left_3point = (
            SensitivityAnchor(0, 0),
            SensitivityAnchor(50, 40),
            SensitivityAnchor(100, 100),
        )
        right_3point = (
            SensitivityAnchor(0, 0),
            SensitivityAnchor(50, 60),
            SensitivityAnchor(100, 100),
        )
        left_8point = tuple(SensitivityAnchor(i * 10, i * 10) for i in range(8))
        snapshot = empty_snapshot(
            sensitivity_left=left_3point,
            sensitivity_right=right_3point,
            sensitivity_left_8point=left_8point,
        )
        with TemporaryDirectory() as tmp:
            store = LastAppliedStore(base_dir=tmp)
            service = _RecordingService(empty_snapshot())
            service.supports_8point_sensitivity = lambda: False
            shell = _make_shell(service, last_applied_store=store)
            with patch("zd_app.ui.app_shell.time.sleep"):
                _capture_widget_state(
                    lambda: shell._apply_wrapper_profile_snapshot(
                        "downgraded", snapshot
                    )
                )
            record = store.load()

        self.assertIsNotNone(record)
        assert record is not None
        self.assertIsNone(record.snapshot.sensitivity_left_8point)
        self.assertEqual(record.snapshot.sensitivity_left, left_3point)
        self.assertEqual(record.snapshot.sensitivity_right, right_3point)
        self.assertIsNone(record.snapshot.sensitivity_right_8point)

    def test_record_strips_only_the_downgraded_stick_rider(self) -> None:
        left_8point = tuple(SensitivityAnchor(i * 10, i * 10) for i in range(8))
        right_8point = tuple(SensitivityAnchor(i * 10, 100 - i * 10) for i in range(8))
        snapshot = empty_snapshot(
            sensitivity_left_8point=left_8point,
            sensitivity_right_8point=right_8point,
        )
        with TemporaryDirectory() as tmp:
            store = LastAppliedStore(base_dir=tmp)
            shell = _make_shell(
                _RecordingService(empty_snapshot()), last_applied_store=store
            )
            shell._record_last_applied_safe(
                "mixed",
                snapshot,
                ApplyResult(total_attempted=2, sensitivity_downgrades=("sens_left",)),
                include_device=False,
            )
            record = store.load()

        self.assertIsNotNone(record)
        assert record is not None
        self.assertIsNone(record.snapshot.sensitivity_left_8point)
        self.assertEqual(record.snapshot.sensitivity_right_8point, right_8point)

    def test_storage_failure_never_breaks_the_apply(self) -> None:
        store = _ExplodingStore()
        shell = _make_shell(
            _RecordingService(empty_snapshot()), last_applied_store=store
        )
        with self.assertLogs("zd_app.ui.app_shell", level="ERROR") as logs:
            self._apply(shell)
        self.assertEqual(store.save_attempts, 1)
        self.assertTrue(any("Last-applied" in line for line in logs.output))
        # The apply result reported success exactly as without the store.
        recorded = shell.device_service.record_apply_result.call_args
        self.assertIs(recorded.args[0], True)

    def test_no_store_wired_applies_clean_and_records_nothing(self) -> None:
        shell = _make_shell(_RecordingService(empty_snapshot()))
        self._apply(shell)  # must not raise
        recorded = shell.device_service.record_apply_result.call_args
        self.assertIs(recorded.args[0], True)

    def test_no_service_sentinel_records_nothing(self) -> None:
        # No settings service → the coordinator attempts nothing and returns
        # its sentinel failure. There was no apply, so nothing may be
        # recorded (a record would overclaim what reached the device).
        with TemporaryDirectory() as tmp:
            store = LastAppliedStore(base_dir=tmp)
            shell = _make_shell(None, last_applied_store=store)
            self._apply(shell)
            self.assertIsNone(store.load())

    def test_apply_that_sent_nothing_keeps_the_earlier_record(self) -> None:
        with TemporaryDirectory() as tmp:
            store = LastAppliedStore(base_dir=tmp)
            shell = _make_shell(
                _RecordingService(empty_snapshot()), last_applied_store=store
            )
            for name, attempted in (("sent", 1), ("nothing selected", 0)):
                shell._record_last_applied_safe(
                    name,
                    _APPLY_SNAPSHOT,
                    ApplyResult(total_attempted=attempted),
                    include_device=True,
                    controller_stable_identifier=_UNIT_A,
                )
            self.assertEqual(store.load_for_controller(_UNIT_A).profile_name, "sent")

    def test_unknown_controller_identity_abstains_without_recording(self) -> None:
        with TemporaryDirectory() as tmp:
            store = LastAppliedStore(base_dir=tmp)
            shell = _make_shell(
                _RecordingService(empty_snapshot()), last_applied_store=store
            )
            shell.device_service.state.stable_identifier = "unknown"
            self._apply(shell)
            self.assertIsNone(store.load())

    def test_explicit_origin_identity_binds_record_even_if_live_state_moves(self) -> None:
        with TemporaryDirectory() as tmp:
            store = LastAppliedStore(base_dir=tmp)
            shell = _make_shell(
                _RecordingService(empty_snapshot()), last_applied_store=store
            )
            shell.device_service.state.stable_identifier = _UNIT_B

            shell._record_last_applied_safe(
                "origin-a",
                _APPLY_SNAPSHOT,
                ApplyResult(total_attempted=1),
                include_device=True,
                controller_stable_identifier=_UNIT_A,
            )

            self.assertIsNotNone(store.load_for_controller(_UNIT_A))
            self.assertIsNone(store.load_for_controller(_UNIT_B))

    def test_per_field_write_does_not_record(self) -> None:
        # Manual per-field writes are deliberately outside the record's claim.
        # (apply_polling_rate writes immediately — no slider throttle.)
        from zd_app.ui.app_shell import POLLING_RATE_BY_LABEL

        polling_label = next(iter(POLLING_RATE_BY_LABEL))
        with TemporaryDirectory() as tmp:
            store = LastAppliedStore(base_dir=tmp)
            service = _RecordingService(empty_snapshot())
            shell = _make_shell(service, last_applied_store=store)
            shell._polling_rate_hydrated = True  # past the stale-combo guard
            _capture_widget_state(lambda: shell.apply_polling_rate(polling_label))
            self.assertEqual(service.write_calls["set_polling_rate"], 1)
            self.assertIsNone(store.load())


class SafeImportRecordingTests(unittest.TestCase):
    def test_save_apply_records_under_saved_name(self) -> None:
        with TemporaryDirectory() as tmp:
            store = LastAppliedStore(base_dir=tmp)
            shell = _make_shell(
                _RecordingService(empty_snapshot()), last_applied_store=store
            )
            shell._safe_import_result = SimpleNamespace(
                profile=WrapperProfile("Import", empty_snapshot(step_size=99)),
                generated_name="Imported Profile",
                audit=SimpleNamespace(),
                categories={},
            )
            shell._safe_import_selected = set()
            failure = SimpleNamespace(setting_label="deadzones", error="write failed")
            shell._apply_snapshot_to_controller = MagicMock(
                return_value=SimpleNamespace(failed=[failure], total_attempted=1)
            )
            with patch(
                "zd_app.ui.app_shell.dpg.get_value",
                side_effect={
                    safe_import_screen.NAME_INPUT: "Imported Profile"
                }.__getitem__,
            ), patch("zd_app.ui.app_shell.safe_import.open_result"), patch(
                "zd_app.ui.app_shell.time.sleep"
            ), patch(
                "zd_app.ui.app_shell.dpg.delete_item"
            ):
                _capture_widget_state(
                    lambda: shell.safe_import_apply(apply_to_controller=True)
                )
            record = store.load()
        self.assertIsNotNone(record)
        self.assertEqual(record.profile_name, "Imported Profile")
        self.assertEqual(record.failed_fields, ("deadzones",))
        # filtered_snapshot() with an empty category selection carries no
        # device-global fields → include_device derives to False.
        self.assertFalse(record.include_device)
        _assert_fresh_utc(self, record.applied_at)

    def test_store_only_save_records_nothing(self) -> None:
        with TemporaryDirectory() as tmp:
            store = LastAppliedStore(base_dir=tmp)
            shell = _make_shell(
                _RecordingService(empty_snapshot()), last_applied_store=store
            )
            shell._safe_import_result = SimpleNamespace(
                profile=WrapperProfile("Import", empty_snapshot()),
                generated_name="Imported Profile",
                audit=SimpleNamespace(),
                categories={},
            )
            shell._safe_import_selected = set()
            shell._apply_snapshot_to_controller = MagicMock()
            with patch(
                "zd_app.ui.app_shell.dpg.get_value",
                side_effect={
                    safe_import_screen.NAME_INPUT: "Imported Profile"
                }.__getitem__,
            ), patch("zd_app.ui.app_shell.safe_import.open_result"), patch(
                "zd_app.ui.app_shell.dpg.delete_item"
            ):
                _capture_widget_state(
                    lambda: shell.safe_import_apply(apply_to_controller=False)
                )
            self.assertIsNone(store.load())
        shell._apply_snapshot_to_controller.assert_not_called()


class RetryRecordUpdateTests(unittest.TestCase):
    def _seed(self, store: LastAppliedStore, failed=("vibration", "deadzones")):
        seeded = LastAppliedRecord(
            profile_name="race day",
            applied_at=utc_now_iso_z(),
            include_device=True,
            failed_fields=tuple(failed),
            snapshot=_APPLY_SNAPSHOT,
        )
        store.save_for_controller(seeded, _UNIT_A)
        return seeded

    @staticmethod
    def _failures():
        ok = SimpleNamespace(outcome=_OK_OUTCOME, error_code=None)
        bad = SimpleNamespace(
            outcome=SimpleNamespace(name="WRITE_FAILED", value="write_failed"),
            error_code=None,
        )
        return [
            ApplyFailure(
                setting_label="vibration",
                error="write failed",
                is_transient=True,
                retry_fn=lambda: ok,
            ),
            ApplyFailure(
                setting_label="deadzones",
                error="write failed",
                is_transient=True,
                retry_fn=lambda: bad,
            ),
        ]

    def test_retry_removes_only_recovered_labels(self) -> None:
        with TemporaryDirectory() as tmp:
            store = LastAppliedStore(base_dir=tmp)
            seeded = self._seed(store)
            shell = _make_shell(
                _RecordingService(empty_snapshot()), last_applied_store=store
            )
            with patch("zd_app.ui.app_shell.time.sleep"):
                _capture_widget_state(
                    lambda: shell._retry_failed_settings(self._failures())
                )
            record = store.load()
        # vibration recovered → removed; deadzones still failing → kept.
        self.assertEqual(record.failed_fields, ("deadzones",))
        # The retry amends the SAME apply: name / timestamp / snapshot stay.
        self.assertEqual(record.profile_name, seeded.profile_name)
        self.assertEqual(record.applied_at, seeded.applied_at)
        self.assertEqual(record.snapshot, seeded.snapshot)

    def test_fully_recovered_retry_clears_failed_fields(self) -> None:
        ok = SimpleNamespace(outcome=_OK_OUTCOME, error_code=None)
        failures = [
            ApplyFailure(
                setting_label="vibration",
                error="write failed",
                is_transient=True,
                retry_fn=lambda: ok,
            )
        ]
        with TemporaryDirectory() as tmp:
            store = LastAppliedStore(base_dir=tmp)
            self._seed(store, failed=("vibration",))
            shell = _make_shell(
                _RecordingService(empty_snapshot()), last_applied_store=store
            )
            with patch("zd_app.ui.app_shell.time.sleep"):
                _capture_widget_state(lambda: shell._retry_failed_settings(failures))
            record = store.load()
        self.assertEqual(record.failed_fields, ())

    def test_button_left_alone_on_retry_leaves_the_recorded_profile(self) -> None:
        bindings = {
            slot: ButtonMapping.controller_button(ControllerButtonTarget.X)
            for slot in (ButtonSlot.A, ButtonSlot.B)
        }
        failure = ApplyFailure(
            setting_label="binding_A",
            error="write failed",
            is_transient=True,
            retry_fn=lambda: None,
        )
        with TemporaryDirectory() as tmp:
            store = LastAppliedStore(base_dir=tmp)
            store.save_for_controller(
                LastAppliedRecord(
                    profile_name="race day",
                    applied_at=utc_now_iso_z(),
                    include_device=True,
                    failed_fields=("binding_A",),
                    snapshot=empty_snapshot(button_bindings=bindings),
                ),
                _UNIT_A,
            )
            shell = _make_shell(
                _RecordingService(empty_snapshot()), last_applied_store=store
            )
            shell._update_last_applied_after_retry_safe(
                [failure],
                ApplyResult(kept_bindings=("A",)),
                controller_stable_identifier=_UNIT_A,
            )
            record = store.load()
        self.assertEqual(record.failed_fields, ())
        self.assertEqual(record.kept_bindings, ("A",))
        self.assertEqual(set(record.snapshot.button_bindings), {ButtonSlot.B})

    def test_retry_without_record_is_a_quiet_no_op(self) -> None:
        with TemporaryDirectory() as tmp:
            store = LastAppliedStore(base_dir=tmp)
            shell = _make_shell(
                _RecordingService(empty_snapshot()), last_applied_store=store
            )
            with patch("zd_app.ui.app_shell.time.sleep"):
                _capture_widget_state(
                    lambda: shell._retry_failed_settings(self._failures())
                )
            self.assertIsNone(store.load())  # nothing invented

    def test_retry_storage_failure_never_breaks_the_retry(self) -> None:
        class _ExplodingLoadStore(_ExplodingStore):
            def load_for_controller(self, stable_identifier):
                raise OSError("unreadable")

        store = _ExplodingLoadStore()
        shell = _make_shell(
            _RecordingService(empty_snapshot()), last_applied_store=store
        )
        with self.assertLogs("zd_app.ui.app_shell", level="ERROR") as logs:
            with patch("zd_app.ui.app_shell.time.sleep"):
                _capture_widget_state(
                    lambda: shell._retry_failed_settings(self._failures())
                )
        self.assertTrue(any("retry update failed" in line for line in logs.output))
        # The retry outcome still landed (partial: deadzones failed again).
        recorded = shell.device_service.record_apply_result.call_args
        self.assertIs(recorded.args[0], False)


if __name__ == "__main__":  # pragma: no cover - manual driver
    unittest.main()
