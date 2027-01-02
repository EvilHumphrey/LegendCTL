"""Tests for SettingsApplyCoordinator.

Coordinator was extracted from zd_app/ui/app_shell.py. These tests prove the
seam: aggregation, retry-bookkeeping, callback ordering, and DPG-freedom.
"""

from __future__ import annotations

import sys
import threading
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

from zd_app.services.settings_apply_coordinator import (
    ApplyFailure,
    ApplyResult,
    SettingsApplyCoordinator,
    _bindings_to_keep,
    outcome_is_success,
    snapshot_as_sent,
    snapshot_that_went_out,
)
from zd_app.services.write_verification import attempted_fields_as_sent
from zd_app.services.settings_service import (
    AxisInversion,
    BackPaddleBinding,
    ButtonMapping,
    ButtonSlot,
    ControllerButtonTarget,
    ControllerSnapshot,
    LIGHTING_VERIFY_SETTLE_S,
    LightingMode,
    LightingSettings,
    LightingZone,
    MacroSlot,
    PaddleStep,
    PollingRate,
    RgbColor,
    SensitivityAnchor,
    SetLightingOutcome,
    SetLightingResult,
    SetPollingRateOutcome,
    SetPollingRateResult,
    SetStepSizeOutcome,
    SetStepSizeResult,
    STEP_SIZE_VERIFY_SETTLE_S,
    SettingsService,
    StickDeadzones,
    TriggerMode,
    TriggerSettings,
    TriggerVibrationMode,
    VibrationSettings,
    WRITE_QUIET_S,
)


def _polling_result(outcome: SetPollingRateOutcome, error_code: int | None = None) -> SetPollingRateResult:
    return SetPollingRateResult(
        outcome=outcome,
        rate=PollingRate.HZ_1000,
        error_code=error_code,
        bytes_written=65,
        payload_hex="00",
        elapsed_ms=1,
    )


def _empty_snapshot(**overrides) -> ControllerSnapshot:
    base = dict(
        polling_rate=None,
        vibration=None,
        deadzones=None,
        axis_inversion_left=None,
        axis_inversion_right=None,
        sensitivity_left=None,
        sensitivity_right=None,
        trigger_left=None,
        trigger_right=None,
        button_bindings={},
        lighting_zones={},
    )
    base.update(overrides)
    return ControllerSnapshot(**base)


def _polling_only_snapshot() -> ControllerSnapshot:
    return _empty_snapshot(polling_rate=PollingRate.HZ_1000)


class CoordinatorAggregationTests(unittest.TestCase):
    def test_apply_snapshot_aggregates_per_setting_outcomes(self) -> None:
        settings_service = mock.Mock()
        settings_service.set_polling_rate.return_value = _polling_result(SetPollingRateOutcome.OK_WITH_RETRY)
        settings_service.set_button_binding.return_value = _polling_result(SetPollingRateOutcome.OK)

        coordinator = SettingsApplyCoordinator(settings_service)
        snapshot = _empty_snapshot(
            polling_rate=PollingRate.HZ_1000,
            button_bindings={ButtonSlot.A: ButtonMapping(), ButtonSlot.B: ButtonMapping()},
        )

        result = coordinator.apply_snapshot(snapshot)

        self.assertEqual(result.total_attempted, 3)  # polling + 2 button bindings
        self.assertEqual(result.succeeded, 3)
        self.assertEqual(result.retry_recoveries, 1)  # the polling write used retry
        self.assertEqual(result.failed, [])
        self.assertEqual(
            result.attempted_labels,
            ("polling", "binding_A", "binding_B"),
        )
        self.assertEqual(result.succeeded_labels, result.attempted_labels)

    def test_apply_failure_carries_transient_flag(self) -> None:
        settings_service = mock.Mock()
        settings_service.set_polling_rate.return_value = _polling_result(
            SetPollingRateOutcome.WRITE_FAILED, error_code=1167
        )

        coordinator = SettingsApplyCoordinator(settings_service)
        result = coordinator.apply_snapshot(_polling_only_snapshot())

        self.assertEqual(result.total_attempted, 1)
        self.assertEqual(result.succeeded, 0)
        self.assertEqual(len(result.failed), 1)
        failure = result.failed[0]
        self.assertEqual(failure.setting_label, "polling")
        self.assertTrue(failure.is_transient, "WRITE_FAILED outcome should be flagged transient")
        self.assertEqual(result.attempted_labels, ("polling",))
        self.assertEqual(result.succeeded_labels, ())

    def test_apply_failure_open_failed_is_not_transient(self) -> None:
        """Sanity: only WRITE_FAILED is transient; other failure outcomes are not."""
        settings_service = mock.Mock()
        settings_service.set_polling_rate.return_value = _polling_result(
            SetPollingRateOutcome.OPEN_FAILED
        )

        coordinator = SettingsApplyCoordinator(settings_service)
        result = coordinator.apply_snapshot(_polling_only_snapshot())

        self.assertEqual(len(result.failed), 1)
        self.assertFalse(result.failed[0].is_transient)

    def test_disconnect_aborts_remaining_fields_without_opening_replacement(self) -> None:
        path_a = (
            r"\\?\hid#vid_413d&pid_2104&mi_02#7&a"
            r"#{4d1e55b2-f16f-11cf-88cb-001111000030}"
        )
        path_b = (
            r"\\?\hid#vid_413d&pid_2104&mi_02#7&b"
            r"#{4d1e55b2-f16f-11cf-88cb-001111000030}"
        )
        handle_a = 0xA001
        handle_b = 0xB001
        paths = [path_a]
        events: list[tuple] = []

        def enumerate_paths() -> list[str]:
            events.append(("enumerate_paths", tuple(paths)))
            return list(paths)

        def open_write_handle(path: str) -> tuple[int | None, int]:
            events.append(("open_write_handle", path))
            return (handle_a if path == path_a else handle_b), 0

        def write_file(handle: int, payload: bytes) -> tuple[bool, int, int]:
            events.append(("write_file", handle, payload))
            if handle == handle_a:
                paths[:] = [path_b]
                return False, 1167, 0
            return True, 0, len(payload)

        service = SettingsService(
            enumerate_paths=enumerate_paths,
            open_write_handle=open_write_handle,
            write_file=write_file,
            close_handle=lambda handle: events.append(("close_handle", handle)) or True,
            sleep=lambda _seconds: None,
        )
        service._polling_rate_suffix = b"\x02\x02"  # Already read.
        coordinator = SettingsApplyCoordinator(
            service,
            field_trailer_delay_s=0.0,
            step_size_trailer_delay_s=0.0,
        )

        result = coordinator.apply_snapshot(
            _empty_snapshot(
                polling_rate=PollingRate.HZ_1000,
                vibration=_vibration_delta(),
            )
        )

        self.assertEqual(result.total_attempted, 2)
        self.assertEqual(
            [failure.setting_label for failure in result.failed],
            ["polling", "vibration"],
        )
        self.assertIn("not written", result.failed[1].error.lower())
        self.assertIsNotNone(result.failed[1].retry_fn)
        self.assertNotIn(("open_write_handle", path_b), events)
        self.assertEqual(
            [event[1] for event in events if event[0] == "write_file"],
            [handle_a],
        )

    def test_capability_probe_transition_does_not_admit_replacement(self) -> None:
        path_a = (
            r"\\?\hid#vid_413d&pid_2104&mi_02#7&a"
            r"#{4d1e55b2-f16f-11cf-88cb-001111000030}"
        )
        path_b = (
            r"\\?\hid#vid_413d&pid_2104&mi_02#7&b"
            r"#{4d1e55b2-f16f-11cf-88cb-001111000030}"
        )
        paths = [path_a]
        events: list[tuple] = []
        service = SettingsService(
            enumerate_paths=lambda: list(paths),
            open_write_handle=lambda path: (0xA001 if path == path_a else 0xB001, 0),
            write_file=lambda handle, payload: events.append(
                ("write_file", handle, payload)
            )
            or (True, 0, len(payload)),
            close_handle=lambda _handle: True,
        )
        self.assertEqual(service.start(), SetPollingRateOutcome.OK)

        def probe_a_then_replace_with_b() -> bool:
            service.stop()
            paths[:] = [path_b]
            self.assertEqual(service.start(), SetPollingRateOutcome.OK)
            return True

        service.supports_8point_sensitivity = probe_a_then_replace_with_b  # type: ignore[method-assign]
        curve_3 = (
            SensitivityAnchor(0, 0),
            SensitivityAnchor(50, 50),
            SensitivityAnchor(100, 100),
        )
        curve_8 = tuple(SensitivityAnchor(i * 10, i * 10) for i in range(8))
        result = SettingsApplyCoordinator(
            service,
            field_trailer_delay_s=0.0,
        ).apply_snapshot(
            _empty_snapshot(
                sensitivity_left=curve_3,
                sensitivity_left_8point=curve_8,
            )
        )

        self.assertEqual(result.succeeded, 0)
        self.assertEqual([failure.setting_label for failure in result.failed], ["sens_left"])
        self.assertEqual(events, [])

    def test_first_setter_gap_cannot_independently_admit_replacement(self) -> None:
        path_a = (
            r"\\?\hid#vid_413d&pid_2104&mi_02#7&a"
            r"#{4d1e55b2-f16f-11cf-88cb-001111000030}"
        )
        path_b = (
            r"\\?\hid#vid_413d&pid_2104&mi_02#7&b"
            r"#{4d1e55b2-f16f-11cf-88cb-001111000030}"
        )
        paths = [path_a]
        events: list[tuple] = []
        service = SettingsService(
            enumerate_paths=lambda: list(paths),
            open_write_handle=lambda path: (0xA001 if path == path_a else 0xB001, 0),
            write_file=lambda handle, payload: events.append(
                ("write_file", handle, payload)
            )
            or (True, 0, len(payload)),
            close_handle=lambda _handle: True,
        )
        self.assertEqual(service.start(), SetPollingRateOutcome.OK)
        original_set = service.set_polling_rate

        def transition_in_precheck_to_setter_gap(rate):
            service.stop()
            paths[:] = [path_b]
            # The operation token is already bound around this callback, so
            # even start() cannot independently admit B on this thread.
            self.assertEqual(service.start(), SetPollingRateOutcome.DEVICE_NOT_FOUND)
            return original_set(rate)

        service.set_polling_rate = transition_in_precheck_to_setter_gap  # type: ignore[method-assign]
        result = SettingsApplyCoordinator(service).apply_snapshot(
            _polling_only_snapshot()
        )

        self.assertEqual(result.succeeded, 0)
        self.assertEqual([failure.setting_label for failure in result.failed], ["polling"])
        self.assertEqual(events, [])

    def test_mid_burst_disconnect_skips_every_later_setter(self) -> None:
        settings_service = mock.Mock()
        settings_service.set_polling_rate.return_value = _polling_result(
            SetPollingRateOutcome.OK
        )
        settings_service.set_vibration.return_value = _polling_result(
            SetPollingRateOutcome.WRITE_FAILED,
            error_code=1167,
        )
        coordinator = SettingsApplyCoordinator(
            settings_service,
            field_trailer_delay_s=0.0,
            step_size_trailer_delay_s=0.0,
        )
        snapshot = _empty_snapshot(
            polling_rate=PollingRate.HZ_1000,
            vibration=_vibration_delta(),
            deadzones=StickDeadzones(1, 2, 3, 4),
            step_size=73,
        )

        result = coordinator.apply_snapshot(snapshot)

        self.assertEqual(result.total_attempted, 4)
        self.assertEqual(
            [failure.setting_label for failure in result.failed],
            ["vibration", "deadzones", "step_size"],
        )
        self.assertTrue(
            all(failure.retry_fn is not None for failure in result.failed)
        )
        settings_service.set_polling_rate.assert_called_once()
        settings_service.set_vibration.assert_called_once()
        settings_service.set_all_deadzones.assert_not_called()
        settings_service.set_step_size_verified.assert_not_called()


class CoordinatorProblemTests(unittest.TestCase):
    """How far a setting that didn't succeed got."""

    def test_each_way_a_write_can_go_wrong(self) -> None:
        for outcome, problem in (
            (SetPollingRateOutcome.WRITE_FAILED, "failed"),
            (SetPollingRateOutcome.NOT_SENT, "not_sent"),
            (SetPollingRateOutcome.DEVICE_NOT_FOUND, "not_sent"),
            (RuntimeError("boom"), "unknown"),
        ):
            for part_went_out in (False, True):
                with self.subTest(outcome, part_went_out=part_went_out):
                    service = mock.Mock(setting_writes_begun=1)

                    def send(_rate):
                        if part_went_out:
                            service.setting_writes_begun += 1
                        if isinstance(outcome, Exception):
                            raise outcome
                        return _polling_result(outcome)

                    service.set_polling_rate = send
                    coordinator = SettingsApplyCoordinator(service)
                    applied = coordinator.apply_snapshot(_polling_only_snapshot())
                    retried = coordinator.retry_failures(applied.failed)
                    expected = "failed" if part_went_out and problem == "not_sent" else problem
                    for result in (applied, retried):
                        self.assertEqual([f.problem for f in result.failed], [expected])
                        self.assertEqual(result.sent, int(expected != "not_sent"))
                        self.assertEqual(result.nothing_sent, expected == "not_sent")

    def test_nothing_is_sent_to_a_controller_that_left(self) -> None:
        class Gone(mock.Mock):
            def admit_write_operation(self):
                return None

            def session_admission_is_current(self, _admission):
                return False

        service = Gone()
        result = SettingsApplyCoordinator(service).apply_snapshot(
            _empty_snapshot(polling_rate=PollingRate.HZ_1000, vibration=_vibration_delta())
        )
        service.set_polling_rate.assert_not_called()
        self.assertEqual([f.problem for f in result.failed], ["not_sent"] * 2)
        self.assertTrue(result.nothing_sent)

    def test_the_rest_after_a_disconnect_was_not_sent(self) -> None:
        service = mock.Mock(setting_writes_begun=1)
        service.set_polling_rate.return_value = _polling_result(
            SetPollingRateOutcome.WRITE_FAILED, error_code=1167
        )
        result = SettingsApplyCoordinator(service).apply_snapshot(
            _empty_snapshot(polling_rate=PollingRate.HZ_1000, vibration=_vibration_delta())
        )
        self.assertEqual(
            {f.setting_label: f.problem for f in result.failed},
            {"polling": "failed", "vibration": "not_sent"},
        )
        self.assertEqual((result.sent, result.total_attempted), (1, 2))


class CoordinatorQuietTimeTests(unittest.TestCase):
    def test_default_quiet_time_outlasts_the_controller_store_window(self) -> None:
        # Bench runs lost writes with gaps up to 0.12 s. Keep a real margin.
        self.assertGreaterEqual(WRITE_QUIET_S, 0.2)
        self.assertEqual(STEP_SIZE_VERIFY_SETTLE_S, WRITE_QUIET_S)
        self.assertEqual(LIGHTING_VERIFY_SETTLE_S, WRITE_QUIET_S)

    def test_every_write_after_the_first_waits(self) -> None:
        events: list[object] = []
        service = mock.Mock()
        for name in (
            "set_polling_rate",
            "set_back_paddle_binding",
            "set_vibration",
            "set_button_binding",
            "set_zone_lighting_verified",
            "set_step_size_verified",
        ):
            getattr(service, name).side_effect = lambda *_args, name=name: (
                events.append(name) or _polling_result(SetPollingRateOutcome.OK)
            )

        with mock.patch(
            "zd_app.services.settings_apply_coordinator.time.sleep", events.append
        ):
            result = SettingsApplyCoordinator(service).apply_snapshot(
                _empty_snapshot(
                    polling_rate=PollingRate.HZ_1000,
                    back_paddle_bindings={
                        MacroSlot.M1: BackPaddleBinding(target=None),
                        MacroSlot.M2: BackPaddleBinding(target=None),
                    },
                    vibration=_vibration_delta(),
                    button_bindings={
                        ButtonSlot.A: ButtonMapping(),
                        ButtonSlot.B: ButtonMapping(),
                    },
                    lighting_zones={LightingZone.HOME: mock.Mock()},
                    step_size=73,
                )
            )

        self.assertEqual(result.failed, [])
        self.assertEqual(len(events), 15)
        self.assertEqual(events[1::2], [WRITE_QUIET_S] * 7)
        self.assertNotIn(WRITE_QUIET_S, events[0::2])


class CoordinatorBackPaddleTests(unittest.TestCase):
    def test_legacy_snapshot_without_back_paddle_skips_those_writes(self) -> None:
        """Profiles missing back_paddle_bindings must NOT generate paddle writes."""
        settings_service = mock.Mock()
        settings_service.set_polling_rate.return_value = _polling_result(SetPollingRateOutcome.OK)

        coordinator = SettingsApplyCoordinator(settings_service)
        snapshot = _empty_snapshot(polling_rate=PollingRate.HZ_1000)
        # back_paddle_bindings intentionally not passed (legacy profile shape)

        result = coordinator.apply_snapshot(snapshot)

        self.assertEqual(result.total_attempted, 1)
        settings_service.set_back_paddle_binding.assert_not_called()

    def test_all_of_a_back_paddle_is_sent(self) -> None:
        service = mock.Mock()
        service.set_back_paddle_binding.return_value = _polling_result(SetPollingRateOutcome.OK)
        macro = BackPaddleBinding.from_steps((PaddleStep(0x0F, 300, 600),), loop=True)
        slow = BackPaddleBinding(ControllerButtonTarget.B, press_ms=25, gap_ms=300)
        bindings = {MacroSlot.M1: macro, MacroSlot.RK: slow}

        result = SettingsApplyCoordinator(service, field_trailer_delay_s=0).apply_snapshot(
            _empty_snapshot(back_paddle_bindings=bindings)
        )

        self.assertEqual(
            [call.args for call in service.set_back_paddle_binding.call_args_list],
            list(bindings.items()),
        )
        self.assertEqual(result.succeeded_labels, ("back_paddle_M1", "back_paddle_RK"))


class CoordinatorCallbacksTests(unittest.TestCase):
    def test_callbacks_fire_in_order(self) -> None:
        events: list[str] = []

        settings_service = mock.Mock()

        def _record_polling_call(*args, **kwargs):
            events.append("write")
            return _polling_result(SetPollingRateOutcome.OK)

        settings_service.set_polling_rate.side_effect = _record_polling_call

        coordinator = SettingsApplyCoordinator(
            settings_service,
            on_apply_started=lambda: events.append("started"),
            on_apply_finished=lambda r: events.append("finished"),
        )

        coordinator.apply_snapshot(_polling_only_snapshot())

        self.assertEqual(events, ["started", "write", "finished"])

    def test_callbacks_fire_even_when_settings_service_is_none(self) -> None:
        events: list[str] = []
        coordinator = SettingsApplyCoordinator(
            None,
            on_apply_started=lambda: events.append("started"),
            on_apply_finished=lambda r: events.append("finished"),
        )

        result = coordinator.apply_snapshot(_polling_only_snapshot())

        self.assertEqual(events, ["started", "finished"])
        self.assertEqual(result.total_attempted, 0)
        self.assertEqual(len(result.failed), 1)


class CoordinatorKeptBindingsTests(unittest.TestCase):
    """An Apply never writes over a button this app couldn't put back."""

    def _apply(self, live: dict, *slots: ButtonSlot):
        service = mock.Mock()
        service.get_button_binding.side_effect = lambda slot: live.get(slot)
        service.set_button_binding.return_value = _polling_result(SetPollingRateOutcome.OK)
        service.set_polling_rate.return_value = _polling_result(SetPollingRateOutcome.OK)
        plain = ButtonMapping.controller_button(ControllerButtonTarget.A)
        snapshot = _empty_snapshot(
            polling_rate=PollingRate.HZ_1000, button_bindings={slot: plain for slot in slots}
        )
        result = SettingsApplyCoordinator(
            service, step_size_trailer_delay_s=0, field_trailer_delay_s=0
        ).apply_snapshot(snapshot)
        written = [call.args[0] for call in service.set_button_binding.call_args_list]
        return service, snapshot, result, written

    def test_combo_keyboard_key_and_macro_are_left_alone(self) -> None:
        service, snapshot, result, written = self._apply(
            {
                ButtonSlot.A: ButtonMapping(0x01, 0x16, 0x11),  # Two buttons at once.
                ButtonSlot.B: ButtonMapping(0x02, 0x00, 0x04),  # A keyboard key.
                ButtonSlot.X: ButtonMapping(0x03, 0x00, 0x01),  # A macro.
                ButtonSlot.Y: ButtonMapping.controller_button(ControllerButtonTarget.B),
            },
            ButtonSlot.A, ButtonSlot.B, ButtonSlot.X, ButtonSlot.Y,
        )
        self.assertEqual(written, [ButtonSlot.Y])
        self.assertEqual(result.kept_bindings, ("A", "B", "X"))
        self.assertEqual(result.total_attempted, 2)  # Polling rate and Y.
        self.assertEqual(result.failed, [])
        self.assertEqual(set(snapshot_as_sent(snapshot, result).button_bindings), {ButtonSlot.Y})
        # It looks before it changes anything.
        names = [call[0] for call in service.method_calls]
        self.assertLess(
            max(i for i, n in enumerate(names) if n == "get_button_binding"),
            min(i for i, n in enumerate(names) if n.startswith("set_")),
        )

    def test_what_is_there_already_is_not_left_alone_and_what_was_asked_about_is_replaced(self) -> None:
        key, other = ButtonMapping(0x02, 0x00, 0x04), ButtonMapping(0x02, 0xE0, 0x06)
        plain = ButtonMapping.controller_button(ControllerButtonTarget.A)
        service = mock.Mock()
        service.get_button_binding.side_effect = {ButtonSlot.A: key, ButtonSlot.B: key, ButtonSlot.X: key}.get
        service.last_seen_button_binding.return_value = None
        service.set_button_binding.return_value = _polling_result(SetPollingRateOutcome.OK)
        seen = []
        result = SettingsApplyCoordinator(
            service, step_size_trailer_delay_s=0, field_trailer_delay_s=0
        ).apply_snapshot(
            _empty_snapshot(
                button_bindings={ButtonSlot.A: key, ButtonSlot.B: other, ButtonSlot.X: plain}
            ),
            lambda slot, mapping: seen.append((slot, mapping)),
            replacing={"X": key},
        )
        self.assertEqual(result.kept_bindings, ("B",))
        self.assertEqual(
            [call.args for call in service.set_button_binding.call_args_list],
            [(ButtonSlot.A, key), (ButtonSlot.X, plain)],
        )
        self.assertEqual(seen, [(slot, key) for slot in (ButtonSlot.A, ButtonSlot.B, ButtonSlot.X)])

    def test_a_slot_that_cannot_be_read_is_written_as_before(self) -> None:
        _service, _snapshot, result, written = self._apply(
            {ButtonSlot.B: ButtonMapping(0x03, 0x00, 0x01)}, ButtonSlot.A, ButtonSlot.B
        )
        self.assertEqual(written, [ButtonSlot.A])
        self.assertEqual(result.kept_bindings, ("B",))

    def test_it_stops_asking_a_controller_that_is_not_answering(self) -> None:
        service, _snapshot, result, written = self._apply({}, *ButtonSlot)
        self.assertEqual(service.get_button_binding.call_count, 2)
        self.assertEqual(len(written), len(ButtonSlot))
        self.assertEqual(result.kept_bindings, ())

    def test_no_bindings_means_no_reads(self) -> None:
        service, _snapshot, _result, _written = self._apply({})
        service.get_button_binding.assert_not_called()

    def test_a_button_that_cannot_be_read_goes_by_what_was_last_seen(self) -> None:
        service = mock.Mock()
        live = {ButtonSlot.B: ButtonMapping.controller_button(ControllerButtonTarget.B)}
        service.get_button_binding.side_effect = lambda slot: live.get(slot)
        service.set_button_binding.return_value = _polling_result(SetPollingRateOutcome.OK)
        plain = ButtonMapping.controller_button(ControllerButtonTarget.A)
        macro = ButtonMapping(0x03, 0x00, 0x01)
        service.last_seen_button_binding.side_effect = {
            ButtonSlot.A: macro,
            ButtonSlot.B: ButtonMapping(0x02, 0x00, 0x04),
            ButtonSlot.X: plain,
            ButtonSlot.LB: macro,
        }.get
        # X, Y and LB: two unread in a row end the check before it gets to LB.
        slots = (ButtonSlot.A, ButtonSlot.B, ButtonSlot.X, ButtonSlot.Y, ButtonSlot.LB)
        result = SettingsApplyCoordinator(
            service, step_size_trailer_delay_s=0, field_trailer_delay_s=0
        ).apply_snapshot(
            _empty_snapshot(button_bindings={slot: plain for slot in slots}),
        )
        self.assertEqual(result.kept_bindings, ("A", "LB"))
        written = [call.args[0] for call in service.set_button_binding.call_args_list]
        self.assertEqual(written, [ButtonSlot.B, ButtonSlot.X, ButtonSlot.Y])

    def test_one_plain_answer_does_not_undo_what_cannot_be_put_back(self) -> None:
        plain = ButtonMapping.controller_button(ControllerButtonTarget.A)
        for seen in (ButtonMapping(0x03, 0x00, 0x01), ButtonMapping(0x01, 0x00, 0x04)):
            for agreed, kept in (({}, ("A",)), ({"A": seen}, ())):
                with self.subTest(seen=seen, agreed=agreed):
                    service = mock.Mock()
                    service.last_seen_button_binding.return_value = seen
                    service.get_button_binding.return_value = ButtonMapping.controller_button(
                        ControllerButtonTarget.X
                    )
                    self.assertEqual(
                        _bindings_to_keep(service, {ButtonSlot.A: plain}, agreed=agreed), kept
                    )

    def test_the_check_runs_out_of_time(self) -> None:
        service = mock.Mock()
        service.get_button_binding.return_value = ButtonMapping.controller_button(
            ControllerButtonTarget.A
        )
        with mock.patch(
            "zd_app.services.settings_apply_coordinator.time.monotonic",
            side_effect=[0.0, 1.0, 2.9, 3.1],
        ):
            _bindings_to_keep(service, dict.fromkeys(ButtonSlot), agreed={})
        self.assertEqual(service.get_button_binding.call_count, 2)

    def test_retry_goes_by_the_last_read_when_it_cannot_read_a_button(self) -> None:
        service = mock.Mock()
        service.get_button_binding.return_value = None
        service.last_seen_button_binding.return_value = None
        service.set_button_binding.return_value = _polling_result(
            SetPollingRateOutcome.WRITE_FAILED
        )
        plain = ButtonMapping.controller_button(ControllerButtonTarget.A)
        coordinator = SettingsApplyCoordinator(
            service, step_size_trailer_delay_s=0, field_trailer_delay_s=0
        )
        first = coordinator.apply_snapshot(
            _empty_snapshot(button_bindings={ButtonSlot.A: plain})
        )
        # The read after that Apply found a macro.
        service.last_seen_button_binding.return_value = ButtonMapping(0x03, 0x00, 0x01)
        service.set_button_binding.reset_mock()
        retry = coordinator.retry_failures(first.failed, originating_result=first)
        service.set_button_binding.assert_not_called()
        self.assertEqual((retry.total_attempted, retry.kept_bindings), (0, ("A",)))

    def test_retry_looks_again_before_writing_a_button(self) -> None:
        service = mock.Mock()
        service.get_button_binding.return_value = None
        service.set_button_binding.return_value = _polling_result(
            SetPollingRateOutcome.WRITE_FAILED
        )
        plain = ButtonMapping.controller_button(ControllerButtonTarget.A)
        coordinator = SettingsApplyCoordinator(
            service, step_size_trailer_delay_s=0, field_trailer_delay_s=0
        )
        first = coordinator.apply_snapshot(
            _empty_snapshot(button_bindings={ButtonSlot.A: plain, ButtonSlot.B: plain})
        )
        self.assertEqual(len(first.failed), 2)
        # A has a macro now, or had one that couldn't be read before.
        live = {ButtonSlot.A: ButtonMapping(0x03, 0x00, 0x01), ButtonSlot.B: plain}
        service.get_button_binding.side_effect = live.get
        service.get_button_binding.return_value = mock.DEFAULT
        service.set_button_binding.reset_mock()
        service.set_button_binding.return_value = _polling_result(SetPollingRateOutcome.OK)
        retry = coordinator.retry_failures(first.failed, originating_result=first)
        service.set_button_binding.assert_called_once_with(ButtonSlot.B, plain)
        self.assertEqual(retry.kept_bindings, ("A",))
        self.assertEqual((retry.total_attempted, retry.succeeded), (1, 1))
        self.assertEqual(retry.failed, [])
        self.assertEqual(retry.succeeded_labels, ("binding_B",))

    def test_those_the_user_agreed_to_lose_are_written_also_by_a_retry(self) -> None:
        service = mock.Mock()
        service.get_button_binding.return_value = ButtonMapping(0x02, 0x00, 0x04)
        service.set_button_binding.return_value = _polling_result(
            SetPollingRateOutcome.WRITE_FAILED
        )
        plain = ButtonMapping.controller_button(ControllerButtonTarget.A)
        coordinator = SettingsApplyCoordinator(
            service, step_size_trailer_delay_s=0, field_trailer_delay_s=0
        )
        first = coordinator.apply_snapshot(
            _empty_snapshot(button_bindings={ButtonSlot.A: plain, ButtonSlot.B: plain}),
            replacing={"A": ButtonMapping(0x02, 0x00, 0x04)},
        )
        service.set_button_binding.assert_called_once_with(ButtonSlot.A, plain)
        self.assertEqual(first.kept_bindings, ("B",))
        service.set_button_binding.return_value = _polling_result(SetPollingRateOutcome.OK)
        retry = coordinator.retry_failures(first.failed, originating_result=first)
        self.assertEqual((retry.succeeded_labels, retry.kept_bindings), (("binding_A",), ("B",)))

    def test_agreeing_to_lose_one_thing_is_not_agreeing_to_lose_another(self) -> None:
        key, macro = ButtonMapping(0x02, 0x00, 0x04), ButtonMapping(0x03, 0x00, 0x01)
        plain = ButtonMapping.controller_button(ControllerButtonTarget.A)
        snapshot = _empty_snapshot(button_bindings={ButtonSlot.A: plain})
        for earlier in (False, True):  # Whether it was only seen, and can't be read now.
            with self.subTest(earlier=earlier):
                service = mock.Mock()
                service.get_button_binding.return_value = None if earlier else macro
                service.last_seen_button_binding.return_value = macro if earlier else None
                result = SettingsApplyCoordinator(
                    service, step_size_trailer_delay_s=0, field_trailer_delay_s=0
                ).apply_snapshot(snapshot, replacing={"A": key})
                service.set_button_binding.assert_not_called()
                self.assertEqual(result.kept_bindings, ("A",))

    def test_a_retry_replaces_only_what_the_user_agreed_to_lose(self) -> None:
        key, macro = ButtonMapping(0x02, 0x00, 0x04), ButtonMapping(0x03, 0x00, 0x01)
        plain = ButtonMapping.controller_button(ControllerButtonTarget.A)
        service = mock.Mock()
        service.get_button_binding.return_value = key
        service.last_seen_button_binding.return_value = None
        service.set_button_binding.return_value = _polling_result(
            SetPollingRateOutcome.WRITE_FAILED
        )
        coordinator = SettingsApplyCoordinator(
            service, step_size_trailer_delay_s=0, field_trailer_delay_s=0
        )
        first = coordinator.apply_snapshot(
            _empty_snapshot(button_bindings={ButtonSlot.A: plain}), replacing={"A": key}
        )
        again = coordinator.retry_failures(first.failed, originating_result=first)
        self.assertEqual(service.set_button_binding.call_count, 2)
        service.get_button_binding.return_value = macro
        last = coordinator.retry_failures(again.failed, originating_result=again)
        self.assertEqual(service.set_button_binding.call_count, 2)
        self.assertEqual((last.total_attempted, last.kept_bindings), (0, ("A",)))

    def test_a_retry_replaces_the_macro_that_was_agreed_to_and_no_other(self) -> None:
        old = tuple(PaddleStep(key, 30, 60) for key in (0x0F, 0x10, 0x11))
        new = tuple(PaddleStep(key, 50, 90) for key in (0x12, 0x13, 0x14))
        held = BackPaddleBinding.from_steps(old)
        for now, kept in (
            (held, ()),
            (BackPaddleBinding.from_steps(new), ()),
            (BackPaddleBinding.from_steps(new[:1]), ()),  # One plain button.
            (None, ()),
            # Its own first steps too: another app can have put those there.
            (BackPaddleBinding.from_steps(new[:2]), ("M1",)),
            (BackPaddleBinding.from_steps(new[:1], click=True), ("M1",)),
            (BackPaddleBinding.from_steps(old, loop=True), ("M1",)),
            (BackPaddleBinding.from_steps(new, loop=True), ("M1",)),
            (BackPaddleBinding.from_steps(old[::-1]), ("M1",)),
        ):
            with self.subTest(now=now):
                service = mock.Mock()
                service.last_seen_back_paddle_binding.return_value = None
                service.get_back_paddle_binding.return_value = held
                service.set_back_paddle_binding.return_value = _polling_result(
                    SetPollingRateOutcome.WRITE_FAILED
                )
                coordinator = SettingsApplyCoordinator(
                    service, step_size_trailer_delay_s=0, field_trailer_delay_s=0
                )
                first = coordinator.apply_snapshot(
                    _empty_snapshot(
                        back_paddle_bindings={MacroSlot.M1: BackPaddleBinding.from_steps(new)}
                    ),
                    replacing={"M1": held},
                )
                self.assertEqual(len(first.failed), 1)
                service.get_back_paddle_binding.return_value = now
                for origin in (first, None):  # Without it, nothing is known to be agreed to.
                    service.set_back_paddle_binding.reset_mock()
                    retry = coordinator.retry_failures(first.failed, originating_result=origin)
                    left = ("M1",) if origin is None and now and now.macro else kept
                    self.assertEqual(retry.kept_bindings, left)
                    self.assertEqual(service.set_back_paddle_binding.called, not left)

    def test_a_macro_is_only_replaced_if_the_user_agreed(self) -> None:
        step = PaddleStep(0x0F, 30, 60)
        macro = BackPaddleBinding.from_steps((step, PaddleStep(0x10, 30, 60)))
        plain = BackPaddleBinding(ControllerButtonTarget.B)
        service = mock.Mock()
        service.set_back_paddle_binding.return_value = _polling_result(SetPollingRateOutcome.OK)
        coordinator = SettingsApplyCoordinator(
            service, step_size_trailer_delay_s=0, field_trailer_delay_s=0
        )
        for held, wanted, replacing, kept in (
            (macro, plain, {}, True),
            (macro, plain, {"M1": macro}, False),
            (macro, plain, {"M1": BackPaddleBinding.from_steps((step,), loop=True)}, True),
            (macro, macro, {}, False),
            (plain, macro, {}, False),
            (None, plain, {}, False),  # It didn't say.
        ):
            with self.subTest(held=held, wanted=wanted, replacing=replacing):
                service.get_back_paddle_binding.return_value = held
                service.set_back_paddle_binding.reset_mock()
                snapshot = _empty_snapshot(back_paddle_bindings={MacroSlot.M1: wanted})
                result = coordinator.apply_snapshot(snapshot, replacing=replacing)
                self.assertEqual(result.kept_bindings, ("M1",) if kept else ())
                self.assertEqual(service.set_back_paddle_binding.called, not kept)
                as_sent = snapshot_as_sent(snapshot, result).back_paddle_bindings
                self.assertEqual(as_sent, {} if kept else {MacroSlot.M1: wanted})

    def test_an_extra_button_that_cannot_be_read_goes_by_what_it_was(self) -> None:
        macro = BackPaddleBinding.from_steps((PaddleStep(0x0F, 30, 60), PaddleStep(0x10, 30, 60)))
        plain = BackPaddleBinding(ControllerButtonTarget.B)
        known = {MacroSlot.M1: plain, MacroSlot.M4: macro}
        service = mock.Mock()
        service.get_back_paddle_binding.return_value = None
        service.last_seen_back_paddle_binding.side_effect = known.get
        service.set_back_paddle_binding.return_value = _polling_result(SetPollingRateOutcome.OK)
        coordinator = SettingsApplyCoordinator(
            service, step_size_trailer_delay_s=0, field_trailer_delay_s=0
        )
        slots = (MacroSlot.M1, MacroSlot.M2, MacroSlot.M3, MacroSlot.M4)
        looked = []
        result = coordinator.apply_snapshot(
            _empty_snapshot(back_paddle_bindings=dict.fromkeys(slots, plain)),
            on_binding_read=lambda slot, held: looked.append((slot, held)),
        )
        # It stops asking after two without an answer. M4 comes after those.
        self.assertEqual(service.get_back_paddle_binding.call_count, 2)
        self.assertEqual(result.kept_bindings, ("M4",))
        self.assertEqual(dict(looked), known)

    def test_retry_still_says_which_were_left_alone(self) -> None:
        retry = SettingsApplyCoordinator(mock.Mock()).retry_failures(
            [], originating_result=ApplyResult(kept_bindings=("A",))
        )
        self.assertEqual(retry.kept_bindings, ("A",))


class CoordinatorRetryTests(unittest.TestCase):
    def test_retry_failures_uses_retry_fn(self) -> None:
        coordinator = SettingsApplyCoordinator(mock.Mock())
        retry_fn = mock.Mock(return_value=_polling_result(SetPollingRateOutcome.OK))
        on_success = mock.Mock()

        failures = [
            ApplyFailure(
                setting_label="polling",
                error="transient",
                is_transient=True,
                retry_fn=retry_fn,
                on_success=on_success,
            )
        ]

        retry_result = coordinator.retry_failures(failures)

        retry_fn.assert_called_once()
        on_success.assert_called_once()
        self.assertEqual(retry_result.total_attempted, 1)
        self.assertEqual(retry_result.succeeded, 1)
        self.assertEqual(retry_result.failed, [])
        self.assertEqual(retry_result.attempted_labels, ("polling",))
        self.assertEqual(retry_result.succeeded_labels, ("polling",))

    def test_retry_failures_empty_returns_empty_result(self) -> None:
        coordinator = SettingsApplyCoordinator(mock.Mock())
        retry_result = coordinator.retry_failures([])
        self.assertEqual(retry_result.total_attempted, 0)
        self.assertEqual(retry_result.failed, [])

    def test_retry_burst_transition_never_invokes_later_callback_on_b(self) -> None:
        path_a = (
            r"\\?\hid#vid_413d&pid_2104&mi_02#7&a"
            r"#{4d1e55b2-f16f-11cf-88cb-001111000030}"
        )
        path_b = (
            r"\\?\hid#vid_413d&pid_2104&mi_02#7&b"
            r"#{4d1e55b2-f16f-11cf-88cb-001111000030}"
        )
        paths = [path_a]
        events: list[tuple] = []
        service = SettingsService(
            enumerate_paths=lambda: list(paths),
            open_write_handle=lambda path: (0xA001 if path == path_a else 0xB001, 0),
            write_file=lambda handle, payload: events.append(
                ("write_file", handle, payload)
            )
            or (True, 0, len(payload)),
            close_handle=lambda _handle: True,
        )
        self.assertEqual(service.start(), SetPollingRateOutcome.OK)
        service._polling_rate_suffix = b"\x02\x02"  # Already read.

        def retry_a_then_replace_with_b():
            result = service.set_polling_rate(PollingRate.HZ_1000)
            transition_failures: list[BaseException] = []

            def replace_on_lifecycle_thread() -> None:
                try:
                    service.stop()
                    paths[:] = [path_b]
                    self.assertEqual(service.start(), SetPollingRateOutcome.OK)
                except BaseException as exc:
                    transition_failures.append(exc)

            transition = threading.Thread(target=replace_on_lifecycle_thread)
            transition.start()
            transition.join(timeout=1.0)
            self.assertFalse(transition.is_alive())
            if transition_failures:
                raise transition_failures[0]
            return result

        b_retry = mock.Mock(return_value=_polling_result(SetPollingRateOutcome.OK))
        result = SettingsApplyCoordinator(service).retry_failures(
            [
                ApplyFailure("polling", "transient", True, retry_a_then_replace_with_b),
                ApplyFailure("vibration", "transient", True, b_retry),
            ]
        )

        self.assertEqual(result.succeeded, 1)
        self.assertEqual([failure.setting_label for failure in result.failed], ["vibration"])
        b_retry.assert_not_called()
        self.assertEqual([event[1] for event in events], [0xA001])

    def test_first_retry_gap_cannot_independently_admit_replacement(self) -> None:
        path_a = (
            r"\\?\hid#vid_413d&pid_2104&mi_02#7&a"
            r"#{4d1e55b2-f16f-11cf-88cb-001111000030}"
        )
        path_b = (
            r"\\?\hid#vid_413d&pid_2104&mi_02#7&b"
            r"#{4d1e55b2-f16f-11cf-88cb-001111000030}"
        )
        paths = [path_a]
        events: list[tuple] = []
        service = SettingsService(
            enumerate_paths=lambda: list(paths),
            open_write_handle=lambda path: (0xA001 if path == path_a else 0xB001, 0),
            write_file=lambda handle, payload: events.append(
                ("write_file", handle, payload)
            )
            or (True, 0, len(payload)),
            close_handle=lambda _handle: True,
        )
        self.assertEqual(service.start(), SetPollingRateOutcome.OK)

        def transition_then_retry():
            service.stop()
            paths[:] = [path_b]
            self.assertEqual(service.start(), SetPollingRateOutcome.DEVICE_NOT_FOUND)
            return service.set_polling_rate(PollingRate.HZ_1000)

        result = SettingsApplyCoordinator(service).retry_failures(
            [ApplyFailure("polling", "transient", True, transition_then_retry)]
        )

        self.assertEqual(result.succeeded, 0)
        self.assertEqual([failure.setting_label for failure in result.failed], ["polling"])
        self.assertEqual(events, [])

    def test_retry_merges_originating_disclosure_context(self) -> None:
        coordinator = SettingsApplyCoordinator(mock.Mock())
        retry_result = coordinator.retry_failures(
            [
                ApplyFailure(
                    setting_label="vibration",
                    error="transient",
                    is_transient=True,
                    retry_fn=mock.Mock(
                        return_value=SimpleNamespace(
                            outcome=SetPollingRateOutcome.OK,
                            sensitivity_downgrades=("sens_right",),
                        )
                    ),
                )
            ],
            originating_result=ApplyResult(
                sensitivity_downgrades=("sens_left",),
                no_restore_point=True,
            ),
        )

        self.assertEqual(
            retry_result.sensitivity_downgrades,
            ("sens_left", "sens_right"),
        )
        self.assertTrue(retry_result.no_restore_point)

    def test_retry_records_inconclusive_verified_setter_and_preserves_origin_context(self) -> None:
        coordinator = SettingsApplyCoordinator(mock.Mock())
        retry_result = coordinator.retry_failures(
            [
                ApplyFailure(
                    setting_label="step_size",
                    error="transient",
                    is_transient=True,
                    retry_fn=mock.Mock(
                        return_value=_step_size_result(verify_inconclusive=True)
                    ),
                )
            ],
            originating_result=ApplyResult(
                unverified_writes=("lighting_RIGHT_LIGHT",),
            ),
        )

        self.assertEqual(retry_result.succeeded, 1)
        self.assertEqual(
            retry_result.unverified_writes,
            ("lighting_RIGHT_LIGHT", "step_size"),
        )


class CoordinatorExceptionPathTests(unittest.TestCase):
    """Cover the setter-exception and listener-exception branches of the apply pipeline.

    The contract: a setter exception becomes an ApplyFailure with the exception
    text and a retry_fn pointing at the original write. A listener exception
    is logged at WARNING level and swallowed so the rest of the snapshot keeps
    applying. The reasoning is in the coordinator's _safe_invoke comment.
    """

    def test_on_apply_started_callback_raise_is_swallowed(self) -> None:
        """Completes the _safe_invoke coverage at apply_snapshot's start hook."""
        settings_service = mock.Mock()
        settings_service.set_polling_rate.return_value = _polling_result(SetPollingRateOutcome.OK)
        raising_started = mock.Mock(side_effect=RuntimeError("started boom"))

        coordinator = SettingsApplyCoordinator(
            settings_service,
            on_apply_started=raising_started,
        )

        with self.assertLogs("zd_app.services.settings_apply_coordinator", level="WARNING") as captured:
            result = coordinator.apply_snapshot(_polling_only_snapshot())

        raising_started.assert_called_once()
        self.assertEqual(result.succeeded, 1)
        settings_service.set_polling_rate.assert_called_once()
        self.assertTrue(any("on_apply_started" in msg and "started boom" in msg for msg in captured.output))

    def test_on_apply_finished_raise_in_no_service_branch_is_swallowed(self) -> None:
        """Covers the settings_service=None early-return _safe_invoke site."""
        raising_finished = mock.Mock(side_effect=RuntimeError("no-service boom"))
        coordinator = SettingsApplyCoordinator(
            settings_service=None,
            on_apply_finished=raising_finished,
        )

        with self.assertLogs("zd_app.services.settings_apply_coordinator", level="WARNING") as captured:
            result = coordinator.apply_snapshot(_polling_only_snapshot())

        raising_finished.assert_called_once()
        self.assertEqual(result.total_attempted, 0)
        self.assertEqual(len(result.failed), 1)
        self.assertEqual(result.failed[0].setting_label, "settings_service")
        self.assertEqual(result.failed[0].error, "apply.failure.error.not_available")
        self.assertTrue(any("on_apply_finished" in msg and "no-service boom" in msg for msg in captured.output))

    def test_apply_snapshot_handles_setter_exception(self) -> None:
        settings_service = mock.Mock()
        settings_service.set_polling_rate.side_effect = RuntimeError("HID write failed")

        coordinator = SettingsApplyCoordinator(settings_service)
        result = coordinator.apply_snapshot(_polling_only_snapshot())

        self.assertEqual(result.total_attempted, 1)
        self.assertEqual(result.succeeded, 0)
        self.assertEqual(len(result.failed), 1)
        failure = result.failed[0]
        self.assertEqual(failure.setting_label, "polling")
        self.assertIn("HID write failed", failure.error)
        self.assertFalse(failure.is_transient)
        self.assertIsNotNone(failure.retry_fn)

    def test_on_apply_finished_callback_raise_is_swallowed(self) -> None:
        settings_service = mock.Mock()
        settings_service.set_polling_rate.return_value = _polling_result(SetPollingRateOutcome.OK)
        raising_finished = mock.Mock(side_effect=RuntimeError("listener boom"))

        coordinator = SettingsApplyCoordinator(
            settings_service,
            on_apply_finished=raising_finished,
        )

        with self.assertLogs("zd_app.services.settings_apply_coordinator", level="WARNING") as captured:
            result = coordinator.apply_snapshot(_polling_only_snapshot())

        raising_finished.assert_called_once()
        self.assertEqual(result.succeeded, 1)
        self.assertTrue(any("on_apply_finished" in msg and "listener boom" in msg for msg in captured.output))

    def test_retry_failures_handles_on_success_raise(self) -> None:
        coordinator = SettingsApplyCoordinator(mock.Mock())
        retry_results = [
            _polling_result(SetPollingRateOutcome.OK),
            _polling_result(SetPollingRateOutcome.OK),
        ]
        retry_fn_a = mock.Mock(return_value=retry_results[0])
        retry_fn_b = mock.Mock(return_value=retry_results[1])
        raising_on_success = mock.Mock(side_effect=RuntimeError("on_success boom"))
        ok_on_success = mock.Mock()

        failures = [
            ApplyFailure(
                setting_label="polling",
                error="transient",
                is_transient=True,
                retry_fn=retry_fn_a,
                on_success=raising_on_success,
            ),
            ApplyFailure(
                setting_label="vibration",
                error="transient",
                is_transient=True,
                retry_fn=retry_fn_b,
                on_success=ok_on_success,
            ),
        ]

        with self.assertLogs("zd_app.services.settings_apply_coordinator", level="WARNING"):
            retry_result = coordinator.retry_failures(failures)

        retry_fn_a.assert_called_once()
        retry_fn_b.assert_called_once()
        raising_on_success.assert_called_once()
        ok_on_success.assert_called_once()
        self.assertEqual(retry_result.total_attempted, 2)
        self.assertEqual(retry_result.succeeded, 2)
        self.assertEqual(retry_result.failed, [])


class NoOutcomeWiringTests(unittest.TestCase):
    """A write_fn returning no outcome is a failure.

    ``outcome_is_success(None)`` used to return True, so a miswired write_fn
    (returning None, or an object without an ``outcome`` attribute) was
    silently counted as a SUCCESS in apply results. Production setters always
    return a Set*Result with a real outcome enum; the None tolerance only
    masked wiring bugs.
    """

    def test_none_outcome_is_not_success(self) -> None:
        self.assertIs(outcome_is_success(None), False)

    def test_write_fn_returning_object_without_outcome_lands_in_failed(self) -> None:
        settings_service = mock.Mock()
        settings_service.set_polling_rate.return_value = object()  # no .outcome

        coordinator = SettingsApplyCoordinator(settings_service)
        result = coordinator.apply_snapshot(_polling_only_snapshot())

        self.assertEqual(result.total_attempted, 1)
        self.assertEqual(result.succeeded, 0)
        self.assertEqual(len(result.failed), 1)
        failure = result.failed[0]
        self.assertEqual(failure.setting_label, "polling")
        self.assertEqual(failure.error, "write returned no outcome")
        self.assertFalse(failure.is_transient)
        self.assertIsNotNone(failure.retry_fn)

    def test_retry_fn_returning_none_lands_in_failed(self) -> None:
        coordinator = SettingsApplyCoordinator(mock.Mock())
        failures = [
            ApplyFailure(
                setting_label="polling",
                error="transient",
                is_transient=True,
                retry_fn=mock.Mock(return_value=None),
            )
        ]

        retry_result = coordinator.retry_failures(failures)

        self.assertEqual(retry_result.total_attempted, 1)
        self.assertEqual(retry_result.succeeded, 0)
        self.assertEqual(len(retry_result.failed), 1)
        self.assertEqual(retry_result.failed[0].error, "write returned no outcome")


class CoordinatorDpgFreeTests(unittest.TestCase):
    def test_coordinator_module_does_not_import_dpg(self) -> None:
        """Coordinator must stay DPG-free so it can be unit-tested without a DPG context."""
        # Other tests go on with the modules they have.
        modules = mock.patch.dict(sys.modules)
        modules.start()
        self.addCleanup(modules.stop)
        self.addCleanup(
            setattr,
            sys.modules["zd_app.services"],
            "settings_apply_coordinator",
            sys.modules["zd_app.services.settings_apply_coordinator"],
        )
        # Re-import in a clean subprocess-equivalent: drop dearpygui from sys.modules first,
        # then verify importing the coordinator does not pull it back in.
        for name in [n for n in list(sys.modules) if "dearpygui" in n]:
            sys.modules.pop(name, None)
        for name in [n for n in list(sys.modules) if n == "zd_app.services.settings_apply_coordinator"]:
            sys.modules.pop(name, None)

        import zd_app.services.settings_apply_coordinator  # noqa: F401

        for name in sys.modules:
            self.assertFalse(
                name.startswith("dearpygui"),
                f"importing the coordinator pulled in {name}; should be DPG-free",
            )


def _step_size_result(
    outcome: SetStepSizeOutcome = SetStepSizeOutcome.OK,
    value: int = 131,
    *,
    verify_inconclusive: bool = False,
) -> SetStepSizeResult:
    return SetStepSizeResult(
        outcome=outcome,
        value=value,
        error_code=None,
        bytes_written=65,
        payload_hex="00",
        elapsed_ms=1,
        verify_inconclusive=verify_inconclusive,
    )


def _real_service_with_raising_readback() -> SettingsService:
    """A real SettingsService whose every HID read-back RAISES a TimeoutError.

    Drives the REAL set_step_size_verified through the coordinator so the test
    exercises the exception-safe read-back path (the crash fix) end-to-end, not
    a mock. Writes succeed; only reads raise -- the on-hardware failure mode.
    """
    handle = 0x1234

    def _read_file(_handle: int, _length: int, timeout_ms: int) -> bytes:
        raise TimeoutError(f"HID read timed out after {timeout_ms}ms")

    clock = {"t": 0.0}

    def _clock() -> float:
        clock["t"] += 0.001
        return clock["t"]

    return SettingsService(
        enumerate_paths=lambda: ["fake-hid-path"],
        open_write_handle=lambda _p: (handle, 0),
        open_read_write_handle=lambda _p: (handle, 0),
        write_file=lambda _h, payload: (True, 0, len(payload)),
        read_file=_read_file,
        close_handle=lambda _h: True,
        clock=_clock,
        sleep=lambda _s: None,
    )


class CoordinatorStepSizeTrailerTests(unittest.TestCase):
    """The step_size write is deferred to AFTER the rest of the burst.

    Background: hardware testing showed that a step_size (cat 0x0d) write sent
    straight after other settings is not always kept.
    """

    def test_step_size_writes_after_all_other_settings(self) -> None:
        """When the snapshot has multiple fields, step_size must be the LAST setter call."""
        settings_service = mock.Mock()
        settings_service.set_polling_rate.return_value = _polling_result(SetPollingRateOutcome.OK)
        settings_service.set_all_deadzones.return_value = _polling_result(SetPollingRateOutcome.OK)
        settings_service.set_button_binding.return_value = _polling_result(SetPollingRateOutcome.OK)
        settings_service.set_step_size_verified.return_value = _step_size_result()

        coordinator = SettingsApplyCoordinator(
            settings_service,
            step_size_trailer_delay_s=0.0,  # no real sleep in tests
        )
        snapshot = _empty_snapshot(
            polling_rate=PollingRate.HZ_1000,
            deadzones=StickDeadzones(left_center=0, right_center=0, left_outer=0, right_outer=0),
            button_bindings={ButtonSlot.A: ButtonMapping()},
            step_size=131,
        )

        result = coordinator.apply_snapshot(snapshot)

        # All four writes happened.
        self.assertEqual(result.total_attempted, 4)
        self.assertEqual(result.succeeded, 4)
        # Call-order assertion: step_size is the LAST setter invoked. It now goes
        # through the verified setter (write + read-back) per the revert-to-1 fix.
        method_calls = [c[0] for c in settings_service.method_calls]
        self.assertEqual(method_calls[-1], "set_step_size_verified")
        # And the earlier writes precede it.
        self.assertIn("set_polling_rate", method_calls[:-1])
        self.assertIn("set_all_deadzones", method_calls[:-1])
        self.assertIn("set_button_binding", method_calls[:-1])

    def test_step_size_trailer_sleeps_before_write_when_delay_positive(self) -> None:
        """A positive trailer delay must invoke time.sleep before the step_size write."""
        settings_service = mock.Mock()
        settings_service.set_step_size_verified.return_value = _step_size_result()

        coordinator = SettingsApplyCoordinator(
            settings_service,
            step_size_trailer_delay_s=0.123,
        )
        snapshot = _empty_snapshot(step_size=131)

        with mock.patch("zd_app.services.settings_apply_coordinator.time.sleep") as sleep:
            result = coordinator.apply_snapshot(snapshot)

        self.assertEqual(result.total_attempted, 1)
        self.assertEqual(result.succeeded, 1)
        sleep.assert_called_once_with(0.123)
        settings_service.set_step_size_verified.assert_called_once_with(131)

    def test_step_size_trailer_skips_sleep_when_delay_zero(self) -> None:
        """A zero (or negative) trailer delay must NOT invoke time.sleep."""
        settings_service = mock.Mock()
        settings_service.set_step_size_verified.return_value = _step_size_result()

        coordinator = SettingsApplyCoordinator(
            settings_service,
            step_size_trailer_delay_s=0.0,
        )
        snapshot = _empty_snapshot(step_size=131)

        with mock.patch("zd_app.services.settings_apply_coordinator.time.sleep") as sleep:
            coordinator.apply_snapshot(snapshot)

        sleep.assert_not_called()
        settings_service.set_step_size_verified.assert_called_once_with(131)

    def test_step_size_trailer_skipped_when_snapshot_step_size_is_none(self) -> None:
        """No trailer write (and no sleep) when snapshot.step_size is None."""
        settings_service = mock.Mock()
        settings_service.set_polling_rate.return_value = _polling_result(SetPollingRateOutcome.OK)

        coordinator = SettingsApplyCoordinator(
            settings_service,
            step_size_trailer_delay_s=0.1,
        )
        snapshot = _empty_snapshot(polling_rate=PollingRate.HZ_1000)
        # step_size left as None.

        with mock.patch("zd_app.services.settings_apply_coordinator.time.sleep") as sleep:
            result = coordinator.apply_snapshot(snapshot)

        self.assertEqual(result.total_attempted, 1)
        sleep.assert_not_called()
        settings_service.set_step_size_verified.assert_not_called()

    def test_step_size_trailer_records_failure_into_apply_result(self) -> None:
        """A failing step_size trailer write must surface as an ApplyFailure."""
        settings_service = mock.Mock()
        settings_service.set_step_size_verified.return_value = _step_size_result(
            outcome=SetStepSizeOutcome.WRITE_FAILED,
            value=131,
        )

        coordinator = SettingsApplyCoordinator(
            settings_service,
            step_size_trailer_delay_s=0.0,
        )
        snapshot = _empty_snapshot(step_size=131)

        result = coordinator.apply_snapshot(snapshot)

        self.assertEqual(result.total_attempted, 1)
        self.assertEqual(result.succeeded, 0)
        self.assertEqual(len(result.failed), 1)
        failure = result.failed[0]
        self.assertEqual(failure.setting_label, "step_size")
        # WRITE_FAILED is transient per the existing convention.
        self.assertTrue(failure.is_transient)

    def test_step_size_trailer_default_delay_is_the_quiet_time(self) -> None:
        coordinator = SettingsApplyCoordinator(mock.Mock())
        self.assertAlmostEqual(coordinator._step_size_trailer_delay_s, WRITE_QUIET_S)

    def test_step_size_trailer_uses_verified_setter(self) -> None:
        """The apply trailer must drive step_size through set_step_size_verified.

        Revert-to-1 fix (2026-06-23): a plain set_step_size could be silently
        rejected by the firmware with nothing detecting it. The apply path must
        call the verify-and-retry setter and never the unverified one.
        """
        settings_service = mock.Mock()
        settings_service.set_step_size_verified.return_value = _step_size_result()

        coordinator = SettingsApplyCoordinator(
            settings_service,
            step_size_trailer_delay_s=0.0,
        )
        coordinator.apply_snapshot(_empty_snapshot(step_size=131))

        settings_service.set_step_size_verified.assert_called_once_with(131)
        settings_service.set_step_size.assert_not_called()

    def test_step_size_trailer_survives_readback_timeout_no_crash(self) -> None:
        """The verified trailer must survive a read-back that RAISES (no crash).

        Crash regression: the verify read-back can raise a
        TimeoutError on real hardware. Driven through the REAL verified setter
        (not a mock), the apply must complete without the exception escaping, and
        the step_size row must DEGRADE to success -- the write itself committed at
        the seam, only the read-back failed -- rather than a false failure. Proves
        fix 1 (exception-safe set_step_size_verified) composes with the trailer
        that fix 2 deliberately left on the verified setter.
        """
        service = _real_service_with_raising_readback()
        # Spy that still runs the REAL method, so we prove the trailer used it.
        service.set_step_size_verified = mock.Mock(wraps=service.set_step_size_verified)

        coordinator = SettingsApplyCoordinator(
            service,
            step_size_trailer_delay_s=0.0,  # no real sleep in tests
        )

        # Must NOT raise (the crash). On base, the read-back TimeoutError escapes
        # the verified setter; the coordinator's write-wrapper catches it and
        # records a FAILURE, so succeeded==0 there instead of the degraded 1.
        result = coordinator.apply_snapshot(_empty_snapshot(step_size=146))

        service.set_step_size_verified.assert_called_once_with(146)
        self.assertEqual(result.succeeded, 1)
        self.assertEqual(result.failed, [])

    def test_step_size_verify_failure_surfaces_as_apply_failure(self) -> None:
        """A VERIFY_FAILED step_size outcome must land as an ApplyFailure row.

        This is the "device silently reverted to 1" case: the write seam said OK
        but the read-back never matched, so the verified setter returns
        VERIFY_FAILED. The apply result must show it failed (not a false success)
        and it must NOT be flagged transient (it already exhausted its retries).
        """
        settings_service = mock.Mock()
        settings_service.set_step_size_verified.return_value = _step_size_result(
            outcome=SetStepSizeOutcome.VERIFY_FAILED,
            value=131,
        )

        coordinator = SettingsApplyCoordinator(
            settings_service,
            step_size_trailer_delay_s=0.0,
        )
        result = coordinator.apply_snapshot(_empty_snapshot(step_size=131))

        self.assertEqual(result.succeeded, 0)
        self.assertEqual(len(result.failed), 1)
        failure = result.failed[0]
        self.assertEqual(failure.setting_label, "step_size")
        self.assertFalse(
            failure.is_transient,
            "VERIFY_FAILED already retried internally -- not transient",
        )


# Helpers for building vulnerable-field deltas used by CoordinatorFieldTrailerTests.
def _vibration_delta() -> VibrationSettings:
    return VibrationSettings(
        left_grip_strength=1,
        right_grip_strength=1,
        left_trigger_motor_strength=1,
        right_trigger_motor_strength=1,
        mode=TriggerVibrationMode.NATIVE,
    )


def _deadzones_delta() -> StickDeadzones:
    return StickDeadzones(left_center=1, right_center=1, left_outer=1, right_outer=1)


def _sensitivity_delta() -> tuple[SensitivityAnchor, SensitivityAnchor, SensitivityAnchor]:
    return (
        SensitivityAnchor(x=25, y=25),
        SensitivityAnchor(x=50, y=51),
        SensitivityAnchor(x=75, y=75),
    )


def _trigger_delta() -> TriggerSettings:
    return TriggerSettings(range_min=1, range_max=80, mode=TriggerMode.LONG)


def _lighting_delta() -> LightingSettings:
    return LightingSettings(
        light_on=True,
        mode=LightingMode.ALWAYS_ON,
        brightness_byte=128,
        color=RgbColor(r=1, g=0, b=0),
    )


def _full_vulnerable_snapshot(**overrides) -> ControllerSnapshot:
    """Snapshot with all 10 vulnerable fields set to deltas (no polling/step_size).

    axis_inversion was reclassified into the vulnerable bucket on 2026-05-25
    after a read-offset bug that hid its writes was fixed. It needs the same
    quiet time as the other 8 fields.
    """
    base = dict(
        vibration=_vibration_delta(),
        deadzones=_deadzones_delta(),
        axis_inversion_left=AxisInversion(x_inverted=True, y_inverted=False),
        axis_inversion_right=AxisInversion(x_inverted=False, y_inverted=True),
        sensitivity_left=_sensitivity_delta(),
        sensitivity_right=_sensitivity_delta(),
        trigger_left=_trigger_delta(),
        trigger_right=_trigger_delta(),
        button_bindings={ButtonSlot.A: ButtonMapping(), ButtonSlot.B: ButtonMapping()},
        lighting_zones={LightingZone.HOME: _lighting_delta()},
    )
    base.update(overrides)
    return _empty_snapshot(**base)


# Names of the setter methods invoked for each vulnerable field (used for
# call-order assertions). Ordered to mirror apply_snapshot's trailer sequence.
_VULNERABLE_SETTER_NAMES = (
    "set_vibration",
    "set_all_deadzones",
    "set_left_stick_inversion",
    "set_right_stick_inversion",
    "set_left_stick_sensitivity_curve",
    "set_right_stick_sensitivity_curve",
    "set_left_trigger_settings",
    "set_right_trigger_settings",
    "set_button_binding",
    # Lighting goes through the verified setter (write + read-back) per the
    # RIGHT-zone silent-reject fix; the coordinator never calls the plain one.
    "set_zone_lighting_verified",
)


class CoordinatorFieldTrailerTests(unittest.TestCase):
    """The 8 vulnerable fields are deferred to per-field trailers.

    Background: hardware testing showed that settings sent back to back are not
    always kept. Each one is preceded by a ``field_trailer_delay_s`` sleep.
    polling_rate goes first, so it needs no wait. Paddles follow it and wait too.
    """

    def _coordinator_with_all_setters_ok(self, **kwargs) -> tuple[mock.Mock, SettingsApplyCoordinator]:
        settings_service = mock.Mock()
        # Mirror the setter return values the apply pipeline checks. We use
        # the polling-result shape for everything — _make_writer only reads
        # ``outcome`` from the result, so any setter outcome works as long as
        # ``outcome_is_success`` returns True.
        ok = _polling_result(SetPollingRateOutcome.OK)
        for name in (
            "set_polling_rate",
            "set_vibration",
            "set_all_deadzones",
            "set_left_stick_inversion",
            "set_right_stick_inversion",
            "set_left_stick_sensitivity_curve",
            "set_right_stick_sensitivity_curve",
            "set_left_trigger_settings",
            "set_right_trigger_settings",
            "set_button_binding",
            "set_zone_lighting_verified",
            "set_back_paddle_binding",
        ):
            getattr(settings_service, name).return_value = ok
        settings_service.set_step_size_verified.return_value = _step_size_result()
        coordinator = SettingsApplyCoordinator(
            settings_service,
            step_size_trailer_delay_s=kwargs.pop("step_size_trailer_delay_s", 0.0),
            field_trailer_delay_s=kwargs.pop("field_trailer_delay_s", 0.0),
            **kwargs,
        )
        return settings_service, coordinator

    def test_vulnerable_fields_write_after_polling_and_before_step_size(self) -> None:
        """polling_rate first; the 8 vulnerable setters between; step_size last."""
        settings_service, coordinator = self._coordinator_with_all_setters_ok()
        snapshot = _full_vulnerable_snapshot(
            polling_rate=PollingRate.HZ_1000,
            step_size=131,
        )

        coordinator.apply_snapshot(snapshot)

        # Writes only. The bindings are looked at before any of them.
        method_calls = [
            c[0] for c in settings_service.method_calls if c[0].startswith("set_")
        ]
        # polling first, step_size last (now via the verified setter)
        self.assertEqual(method_calls[0], "set_polling_rate")
        self.assertEqual(method_calls[-1], "set_step_size_verified")
        # Every vulnerable setter appears strictly between polling (index 0)
        # and step_size (index -1).
        for setter_name in _VULNERABLE_SETTER_NAMES:
            self.assertIn(setter_name, method_calls[1:-1])

    def test_per_field_trailer_sleeps_before_each_vulnerable_write(self) -> None:
        """A positive field_trailer_delay must drive one sleep per vulnerable write."""
        settings_service, coordinator = self._coordinator_with_all_setters_ok(
            field_trailer_delay_s=0.123,
            step_size_trailer_delay_s=0.0,
        )
        snapshot = _full_vulnerable_snapshot()

        with mock.patch("zd_app.services.settings_apply_coordinator.time.sleep") as sleep:
            coordinator.apply_snapshot(snapshot)

        # 8 scalar vulnerable fields (vibration, deadzones, axis_inv_l/r,
        # sens_l/r, trig_l/r) + 2 button slots + 1 lighting zone = 11 writes.
        self.assertEqual(sleep.call_count, 11)
        for call_args in sleep.call_args_list:
            self.assertAlmostEqual(call_args.args[0], 0.123)

    def test_trailer_skips_sleep_when_field_delay_zero(self) -> None:
        """A zero field_trailer_delay must NOT invoke time.sleep for vulnerable writes."""
        settings_service, coordinator = self._coordinator_with_all_setters_ok(
            field_trailer_delay_s=0.0,
            step_size_trailer_delay_s=0.0,
        )
        snapshot = _full_vulnerable_snapshot()

        with mock.patch("zd_app.services.settings_apply_coordinator.time.sleep") as sleep:
            coordinator.apply_snapshot(snapshot)

        sleep.assert_not_called()

    def test_no_trailer_sleep_when_no_vulnerable_fields_present(self) -> None:
        """polling-only snapshot triggers no field-trailer sleep (and no vulnerable writes)."""
        settings_service, coordinator = self._coordinator_with_all_setters_ok(
            field_trailer_delay_s=0.1,
            step_size_trailer_delay_s=0.1,
        )

        with mock.patch("zd_app.services.settings_apply_coordinator.time.sleep") as sleep:
            coordinator.apply_snapshot(_polling_only_snapshot())

        sleep.assert_not_called()
        for setter_name in _VULNERABLE_SETTER_NAMES:
            getattr(settings_service, setter_name).assert_not_called()

    def test_each_button_binding_slot_gets_its_own_trailer_sleep(self) -> None:
        """16-slot button-binding payloads must produce 16 sleeps, not 1."""
        settings_service, coordinator = self._coordinator_with_all_setters_ok(
            field_trailer_delay_s=0.1,
            step_size_trailer_delay_s=0.0,
        )
        button_bindings = {slot: ButtonMapping() for slot in ButtonSlot}
        snapshot = _empty_snapshot(button_bindings=button_bindings)

        with mock.patch("zd_app.services.settings_apply_coordinator.time.sleep") as sleep:
            coordinator.apply_snapshot(snapshot)

        self.assertEqual(sleep.call_count, len(button_bindings))
        self.assertEqual(settings_service.set_button_binding.call_count, len(button_bindings))

    def test_each_lighting_zone_gets_its_own_trailer_sleep(self) -> None:
        """Each lighting-zone entry must drive its own settle, mirroring button bindings."""
        settings_service, coordinator = self._coordinator_with_all_setters_ok(
            field_trailer_delay_s=0.1,
            step_size_trailer_delay_s=0.0,
        )
        lighting_zones = {zone: _lighting_delta() for zone in LightingZone}
        snapshot = _empty_snapshot(lighting_zones=lighting_zones)

        with mock.patch("zd_app.services.settings_apply_coordinator.time.sleep") as sleep:
            coordinator.apply_snapshot(snapshot)

        self.assertEqual(sleep.call_count, len(lighting_zones))
        self.assertEqual(
            settings_service.set_zone_lighting_verified.call_count, len(lighting_zones)
        )

    def test_lighting_uses_verified_setter(self) -> None:
        """The apply path must drive each lighting zone through set_zone_lighting_verified.

        RIGHT-zone silent-reject fix (2026-06-27): a plain set_zone_lighting could
        be silently rejected by the firmware on the last same-category zone write
        with nothing detecting it (hardware repro: profile LEFT/RIGHT off/FLOW left
        RIGHT_LIGHT stuck on/FADE after one apply). The apply path must call the
        verify-and-retry setter and never the unverified one.
        """
        settings_service, coordinator = self._coordinator_with_all_setters_ok(
            field_trailer_delay_s=0.0,
        )
        snapshot = _empty_snapshot(
            lighting_zones={zone: _lighting_delta() for zone in LightingZone}
        )

        coordinator.apply_snapshot(snapshot)

        self.assertEqual(
            settings_service.set_zone_lighting_verified.call_count, len(LightingZone)
        )
        settings_service.set_zone_lighting.assert_not_called()

    def test_verified_setter_inconclusive_writes_keep_success_counts_and_disclose_labels(self) -> None:
        settings_service, coordinator = self._coordinator_with_all_setters_ok(
            field_trailer_delay_s=0.0,
            step_size_trailer_delay_s=0.0,
        )
        settings_service.set_step_size_verified.return_value = _step_size_result(
            verify_inconclusive=True,
        )
        settings_service.set_zone_lighting_verified.return_value = SetLightingResult(
            outcome=SetLightingOutcome.OK,
            zone="right_light",
            settings=_lighting_delta(),
            error_code=None,
            bytes_written=65,
            payload_hex="00",
            elapsed_ms=1,
            verify_inconclusive=True,
        )

        result = coordinator.apply_snapshot(
            _empty_snapshot(
                lighting_zones={LightingZone.RIGHT_LIGHT: _lighting_delta()},
                step_size=131,
            )
        )

        self.assertEqual(result.total_attempted, 2)
        self.assertEqual(result.succeeded, 2)
        self.assertEqual(result.failed, [])
        self.assertEqual(
            result.unverified_writes,
            ("lighting_RIGHT_LIGHT", "step_size"),
        )

    def test_lighting_verify_failure_surfaces_as_apply_failure(self) -> None:
        """A VERIFY_FAILED lighting outcome must land as an ApplyFailure row.

        This is the "zone silently reverted" case: the write seam said OK but the
        read-back never matched, so set_zone_lighting_verified returns
        VERIFY_FAILED. The apply result must show it failed (not a false success),
        and it must NOT be flagged transient (it already exhausted its retries).
        """
        settings_service, coordinator = self._coordinator_with_all_setters_ok(
            field_trailer_delay_s=0.0,
        )
        settings_service.set_zone_lighting_verified.return_value = SetLightingResult(
            outcome=SetLightingOutcome.VERIFY_FAILED,
            zone="right_light",
            settings=_lighting_delta(),
            error_code=None,
            bytes_written=65,
            payload_hex="00",
            elapsed_ms=1,
        )
        snapshot = _empty_snapshot(
            lighting_zones={LightingZone.RIGHT_LIGHT: _lighting_delta()}
        )

        result = coordinator.apply_snapshot(snapshot)

        self.assertEqual(result.succeeded, 0)
        self.assertEqual(len(result.failed), 1)
        failure = result.failed[0]
        self.assertEqual(failure.setting_label, "lighting_RIGHT_LIGHT")
        self.assertFalse(
            failure.is_transient,
            "VERIFY_FAILED already retried internally -- not transient",
        )

    def test_field_trailer_default_delay_is_the_quiet_time(self) -> None:
        coordinator = SettingsApplyCoordinator(mock.Mock())
        self.assertAlmostEqual(coordinator._field_trailer_delay_s, WRITE_QUIET_S)

    def test_axis_inversion_writes_in_per_field_trailer(self) -> None:
        """axis_inversion was absorbed into the per-field trailer after the
        axis_inversion investigation fixed the get_axis_inversion read
        bug and showed axis_inv writes share the in-burst-cascade band.
        """
        settings_service, coordinator = self._coordinator_with_all_setters_ok(
            field_trailer_delay_s=0.1,
            step_size_trailer_delay_s=0.0,
        )
        snapshot = _empty_snapshot(
            polling_rate=PollingRate.HZ_1000,
            axis_inversion_left=AxisInversion(x_inverted=True, y_inverted=False),
            axis_inversion_right=AxisInversion(x_inverted=False, y_inverted=True),
        )

        with mock.patch("zd_app.services.settings_apply_coordinator.time.sleep") as sleep:
            coordinator.apply_snapshot(snapshot)

        # Two sleeps — one before each axis_inv trailer write.
        self.assertEqual(sleep.call_count, 2)
        for call_args in sleep.call_args_list:
            self.assertAlmostEqual(call_args.args[0], 0.1)
        # Order: polling first (main burst), then axis_inv trailers.
        method_calls = [c[0] for c in settings_service.method_calls]
        self.assertEqual(
            method_calls,
            [
                "set_polling_rate",
                "set_left_stick_inversion",
                "set_right_stick_inversion",
            ],
        )

    def test_back_paddle_bindings_wait_and_keep_their_position(self) -> None:
        """Paddles can't be read back, so a write sent too early would be lost unseen."""
        settings_service, coordinator = self._coordinator_with_all_setters_ok(
            field_trailer_delay_s=0.1,
            step_size_trailer_delay_s=0.0,
        )
        snapshot = _empty_snapshot(
            polling_rate=PollingRate.HZ_1000,
            back_paddle_bindings={
                MacroSlot.M1: BackPaddleBinding(target=None),
                MacroSlot.M2: BackPaddleBinding(target=None),
            },
            vibration=_vibration_delta(),
        )

        with mock.patch("zd_app.services.settings_apply_coordinator.time.sleep") as sleep:
            coordinator.apply_snapshot(snapshot)

        # One sleep before each paddle and one before vibration.
        self.assertEqual(sleep.call_args_list, [mock.call(0.1)] * 3)
        method_calls = [c[0] for c in settings_service.method_calls]
        # Both back_paddle writes occur before the vulnerable trailer.
        vibration_idx = method_calls.index("set_vibration")
        back_paddle_indices = [i for i, n in enumerate(method_calls) if n == "set_back_paddle_binding"]
        self.assertEqual(len(back_paddle_indices), 2)
        for idx in back_paddle_indices:
            self.assertLess(idx, vibration_idx)

    def test_include_device_false_path_main_burst_empty_trailer_fires(self) -> None:
        """Without polling rate and step size the trailer still fires."""
        # The vulnerable trailer must still fire for the remaining feel/cosmetic fields.
        settings_service, coordinator = self._coordinator_with_all_setters_ok(
            field_trailer_delay_s=0.1,
            step_size_trailer_delay_s=0.1,
        )
        snapshot = _full_vulnerable_snapshot(
            polling_rate=None,
            step_size=None,
        )

        with mock.patch("zd_app.services.settings_apply_coordinator.time.sleep") as sleep:
            coordinator.apply_snapshot(snapshot)

        settings_service.set_polling_rate.assert_not_called()
        settings_service.set_step_size.assert_not_called()
        # 8 scalars + 2 button slots + 1 lighting zone = 11 trailer sleeps, no step_size sleep.
        self.assertEqual(sleep.call_count, 11)
        for setter_name in _VULNERABLE_SETTER_NAMES:
            self.assertTrue(
                getattr(settings_service, setter_name).called,
                f"{setter_name} should fire in the trailer even with include_device=False",
            )

    def test_apply_only_vibration_writes_one_trailer_with_one_sleep(self) -> None:
        """Single-vulnerable-field snapshot → exactly one trailer sleep + one write."""
        settings_service, coordinator = self._coordinator_with_all_setters_ok(
            field_trailer_delay_s=0.05,
            step_size_trailer_delay_s=0.0,
        )
        snapshot = _empty_snapshot(vibration=_vibration_delta())

        with mock.patch("zd_app.services.settings_apply_coordinator.time.sleep") as sleep:
            result = coordinator.apply_snapshot(snapshot)

        sleep.assert_called_once_with(0.05)
        settings_service.set_vibration.assert_called_once()
        self.assertEqual(result.total_attempted, 1)
        self.assertEqual(result.succeeded, 1)

    def test_vulnerable_setter_exception_surfaces_as_apply_failure(self) -> None:
        """A failing vulnerable trailer write must surface through ApplyFailure like step_size does."""
        settings_service, coordinator = self._coordinator_with_all_setters_ok(
            field_trailer_delay_s=0.0,
        )
        settings_service.set_vibration.return_value = _polling_result(
            SetPollingRateOutcome.WRITE_FAILED, error_code=1167
        )
        snapshot = _empty_snapshot(
            polling_rate=PollingRate.HZ_1000,
            vibration=_vibration_delta(),
        )

        result = coordinator.apply_snapshot(snapshot)

        # polling succeeded, vibration failed.
        self.assertEqual(result.total_attempted, 2)
        self.assertEqual(result.succeeded, 1)
        self.assertEqual(len(result.failed), 1)
        failure = result.failed[0]
        self.assertEqual(failure.setting_label, "vibration")
        self.assertTrue(failure.is_transient)
        self.assertIsNotNone(failure.retry_fn)


class CoordinatorSensitivity8PointDispatchTests(unittest.TestCase):
    """The apply path writes 8-point (0x86) on a capable device and 3-point
    (0x06) otherwise, gated on the snapshot carrying an 8-point curve."""

    _LEFT_3 = (
        SensitivityAnchor(0, 0),
        SensitivityAnchor(50, 50),
        SensitivityAnchor(100, 100),
    )
    _RIGHT_3 = (
        SensitivityAnchor(0, 0),
        SensitivityAnchor(40, 45),
        SensitivityAnchor(100, 100),
    )
    _LEFT_8 = tuple(SensitivityAnchor(i * 10, i * 10) for i in range(8))
    _RIGHT_8 = tuple(SensitivityAnchor(i * 10, min(100, i * 14)) for i in range(8))

    def _service(self) -> mock.Mock:
        svc = mock.Mock()
        ok = _polling_result(SetPollingRateOutcome.OK)
        svc.set_left_stick_sensitivity_curve.return_value = ok
        svc.set_right_stick_sensitivity_curve.return_value = ok
        svc.set_left_stick_sensitivity_curve_8point.return_value = ok
        svc.set_right_stick_sensitivity_curve_8point.return_value = ok
        return svc

    def test_capable_device_writes_8point(self) -> None:
        svc = self._service()
        svc.supports_8point_sensitivity.return_value = True
        coordinator = SettingsApplyCoordinator(svc, field_trailer_delay_s=0.0)
        snapshot = _empty_snapshot(
            sensitivity_left=self._LEFT_3,
            sensitivity_right=self._RIGHT_3,
            sensitivity_left_8point=self._LEFT_8,
            sensitivity_right_8point=self._RIGHT_8,
        )

        result = coordinator.apply_snapshot(snapshot)

        svc.set_left_stick_sensitivity_curve_8point.assert_called_once_with(self._LEFT_8)
        svc.set_right_stick_sensitivity_curve_8point.assert_called_once_with(self._RIGHT_8)
        svc.set_left_stick_sensitivity_curve.assert_not_called()
        svc.set_right_stick_sensitivity_curve.assert_not_called()
        self.assertEqual(result.sensitivity_downgrades, ())

    def test_capability_verdict_fixed_at_start_not_reprobed_mid_apply(self) -> None:
        # A11: an earlier trailer write that disconnects invalidates the cached
        # 8-point capability; a lazy mid-pipeline re-probe on a flaky just-
        # reconnected device could flip the verdict and pick the wrong curve
        # branch. Model the flip: the probe reports capable BEFORE the deadzones
        # write and not-capable AFTER it. The apply must honor the verdict fixed
        # at the start of apply_snapshot (capable -> 8-point), not re-probe late.
        svc = self._service()
        svc.set_all_deadzones.return_value = _polling_result(SetPollingRateOutcome.OK)
        svc.supports_8point_sensitivity.side_effect = (
            lambda: not svc.set_all_deadzones.called
        )
        coordinator = SettingsApplyCoordinator(svc, field_trailer_delay_s=0.0)
        snapshot = _empty_snapshot(
            deadzones=StickDeadzones(
                left_center=0, right_center=0, left_outer=0, right_outer=0
            ),
            sensitivity_left=self._LEFT_3,
            sensitivity_right=self._RIGHT_3,
            sensitivity_left_8point=self._LEFT_8,
            sensitivity_right_8point=self._RIGHT_8,
        )

        coordinator.apply_snapshot(snapshot)

        svc.set_left_stick_sensitivity_curve_8point.assert_called_once_with(self._LEFT_8)
        svc.set_right_stick_sensitivity_curve_8point.assert_called_once_with(self._RIGHT_8)
        svc.set_left_stick_sensitivity_curve.assert_not_called()
        svc.set_right_stick_sensitivity_curve.assert_not_called()

    def test_non_capable_device_writes_3point(self) -> None:
        svc = self._service()
        svc.supports_8point_sensitivity.return_value = False
        coordinator = SettingsApplyCoordinator(svc, field_trailer_delay_s=0.0)
        snapshot = _empty_snapshot(
            sensitivity_left=self._LEFT_3,
            sensitivity_right=self._RIGHT_3,
            sensitivity_left_8point=self._LEFT_8,
            sensitivity_right_8point=self._RIGHT_8,
        )

        result = coordinator.apply_snapshot(snapshot)

        svc.set_left_stick_sensitivity_curve.assert_called_once_with(self._LEFT_3)
        svc.set_right_stick_sensitivity_curve.assert_called_once_with(self._RIGHT_3)
        svc.set_left_stick_sensitivity_curve_8point.assert_not_called()
        svc.set_right_stick_sensitivity_curve_8point.assert_not_called()
        self.assertEqual(result.sensitivity_downgrades, ("sens_left", "sens_right"))

    def test_skipped_3point_fallback_reports_downgrade_only_after_retry_success(self) -> None:
        svc = self._service()
        svc.supports_8point_sensitivity.return_value = False
        svc.set_polling_rate.return_value = _polling_result(
            SetPollingRateOutcome.WRITE_FAILED,
            error_code=1167,
        )
        coordinator = SettingsApplyCoordinator(svc, field_trailer_delay_s=0.0)
        snapshot = _empty_snapshot(
            polling_rate=PollingRate.HZ_1000,
            sensitivity_left=self._LEFT_3,
            sensitivity_left_8point=self._LEFT_8,
        )

        apply_result = coordinator.apply_snapshot(snapshot)

        self.assertEqual(
            [failure.setting_label for failure in apply_result.failed],
            ["polling", "sens_left"],
        )
        self.assertEqual(apply_result.sensitivity_downgrades, ())
        self.assertEqual(
            apply_result.failed[1].sensitivity_downgrades_on_success,
            ("sens_left",),
        )
        svc.set_polling_rate.return_value = _polling_result(SetPollingRateOutcome.OK)

        retry_result = coordinator.retry_failures(
            apply_result.failed,
            originating_result=apply_result,
        )

        self.assertEqual(retry_result.succeeded, 2)
        self.assertEqual(retry_result.failed, [])
        self.assertEqual(retry_result.sensitivity_downgrades, ("sens_left",))

    def test_a_curve_with_no_3point_one_is_left_out(self) -> None:
        svc = self._service()
        svc.supports_8point_sensitivity.return_value = False
        svc.set_polling_rate.return_value = _polling_result(SetPollingRateOutcome.WRITE_FAILED)
        coordinator = SettingsApplyCoordinator(svc, field_trailer_delay_s=0.0)
        snapshot = _empty_snapshot(
            polling_rate=PollingRate.HZ_1000,
            sensitivity_left=self._LEFT_3,
            sensitivity_left_8point=self._LEFT_8,
            sensitivity_right_8point=self._RIGHT_8,
        )
        result = coordinator.apply_snapshot(snapshot)
        again = coordinator.retry_failures(result.failed, originating_result=result)
        for went in (result, again):
            self.assertEqual(went.left_out_curves, ("sens_right",))
            self.assertNotIn("sens_right", went.attempted_labels)
        sent = snapshot_as_sent(snapshot, result)
        self.assertIsNone(sent.sensitivity_right_8point)
        self.assertEqual(
            attempted_fields_as_sent(
                ["polling_rate", "sensitivity_left", "sensitivity_right_8point"], sent
            ),
            ["polling_rate", "sensitivity_left"],
        )

    def test_what_went_out(self) -> None:
        svc = self._service()
        svc.supports_8point_sensitivity.return_value = False
        ok, lost = (
            _polling_result(SetPollingRateOutcome[name]) for name in ("OK", "NOT_SENT")
        )
        svc.set_polling_rate.return_value = lost
        svc.set_step_size_verified.return_value = ok
        svc.set_left_stick_sensitivity_curve.side_effect = RuntimeError("boom")
        to_b = ButtonMapping.controller_button(ControllerButtonTarget.B)
        svc.get_button_binding.return_value = to_b
        svc.set_button_binding.side_effect = lambda slot, _to: ok if slot is ButtonSlot.A else lost
        snapshot = _empty_snapshot(
            polling_rate=PollingRate.HZ_1000,
            step_size=5,
            sensitivity_left=self._LEFT_3,
            sensitivity_left_8point=self._LEFT_8,
            button_bindings={ButtonSlot.A: to_b, ButtonSlot.B: to_b},
        )
        result = SettingsApplyCoordinator(
            svc, field_trailer_delay_s=0.0, step_size_trailer_delay_s=0.0
        ).apply_snapshot(snapshot)
        # The curve may have gone out. Nobody knows.
        expected = _empty_snapshot(
            step_size=5, sensitivity_left=self._LEFT_3, button_bindings={ButtonSlot.A: to_b}
        )
        went = snapshot_that_went_out(snapshot, result)
        self.assertEqual(
            replace(went, back_paddle_bindings={}, lighting_zones={}),
            replace(expected, back_paddle_bindings={}, lighting_zones={}),
        )

    def test_a_3point_curve_that_failed_was_not_an_8point_one(self) -> None:
        svc = self._service()
        svc.supports_8point_sensitivity.return_value = False
        svc.set_left_stick_sensitivity_curve.side_effect = RuntimeError("boom")
        snapshot = _empty_snapshot(
            sensitivity_left=self._LEFT_3, sensitivity_left_8point=self._LEFT_8
        )
        result = SettingsApplyCoordinator(svc, field_trailer_delay_s=0.0).apply_snapshot(snapshot)
        self.assertEqual([f.problem for f in result.failed], ["unknown"])
        sent = snapshot_as_sent(snapshot, result)
        self.assertIsNone(sent.sensitivity_left_8point)
        self.assertEqual(sent.sensitivity_left, self._LEFT_3)

    def test_skipped_3point_fallback_metadata_survives_failed_retry(self) -> None:
        svc = self._service()
        svc.supports_8point_sensitivity.return_value = False
        svc.set_polling_rate.return_value = _polling_result(
            SetPollingRateOutcome.WRITE_FAILED,
            error_code=1167,
        )
        coordinator = SettingsApplyCoordinator(svc, field_trailer_delay_s=0.0)
        apply_result = coordinator.apply_snapshot(
            _empty_snapshot(
                polling_rate=PollingRate.HZ_1000,
                sensitivity_left=self._LEFT_3,
                sensitivity_left_8point=self._LEFT_8,
            )
        )
        sensitivity_failure = apply_result.failed[1]
        svc.set_left_stick_sensitivity_curve.side_effect = [
            _polling_result(SetPollingRateOutcome.WRITE_FAILED),
            _polling_result(SetPollingRateOutcome.OK),
        ]

        failed_retry = coordinator.retry_failures(
            [sensitivity_failure],
            originating_result=apply_result,
        )

        self.assertEqual(failed_retry.sensitivity_downgrades, ())
        self.assertEqual(len(failed_retry.failed), 1)
        self.assertEqual(
            failed_retry.failed[0].sensitivity_downgrades_on_success,
            ("sens_left",),
        )

        recovered_retry = coordinator.retry_failures(
            failed_retry.failed,
            originating_result=failed_retry,
        )

        self.assertEqual(recovered_retry.succeeded, 1)
        self.assertEqual(recovered_retry.failed, [])
        self.assertEqual(recovered_retry.sensitivity_downgrades, ("sens_left",))

    def test_skipped_capable_8point_retry_does_not_report_downgrade(self) -> None:
        svc = self._service()
        svc.supports_8point_sensitivity.return_value = True
        svc.set_polling_rate.return_value = _polling_result(
            SetPollingRateOutcome.WRITE_FAILED,
            error_code=1167,
        )
        coordinator = SettingsApplyCoordinator(svc, field_trailer_delay_s=0.0)
        apply_result = coordinator.apply_snapshot(
            _empty_snapshot(
                polling_rate=PollingRate.HZ_1000,
                sensitivity_left=self._LEFT_3,
                sensitivity_left_8point=self._LEFT_8,
            )
        )
        self.assertEqual(
            apply_result.failed[1].sensitivity_downgrades_on_success,
            (),
        )
        svc.set_polling_rate.return_value = _polling_result(SetPollingRateOutcome.OK)

        retry_result = coordinator.retry_failures(
            apply_result.failed,
            originating_result=apply_result,
        )

        self.assertEqual(retry_result.succeeded, 2)
        self.assertEqual(retry_result.sensitivity_downgrades, ())
        svc.set_left_stick_sensitivity_curve_8point.assert_called_once_with(
            self._LEFT_8
        )
        svc.set_left_stick_sensitivity_curve.assert_not_called()

    def test_legacy_snapshot_without_8point_never_probes(self) -> None:
        # The guard: a snapshot with no 8-point curve must NOT consult the
        # capability probe (short-circuit), so legacy/profile applies keep the
        # exact prior 3-point path on any service.
        svc = self._service()
        coordinator = SettingsApplyCoordinator(svc, field_trailer_delay_s=0.0)
        snapshot = _empty_snapshot(
            sensitivity_left=self._LEFT_3,
            sensitivity_right=self._RIGHT_3,
        )

        result = coordinator.apply_snapshot(snapshot)

        svc.supports_8point_sensitivity.assert_not_called()
        svc.set_left_stick_sensitivity_curve.assert_called_once_with(self._LEFT_3)
        svc.set_right_stick_sensitivity_curve.assert_called_once_with(self._RIGHT_3)
        self.assertEqual(result.sensitivity_downgrades, ())

    def test_8point_write_preserves_trailer_settle(self) -> None:
        # The per-field burst-rejection trailer must wrap the 8-point write
        # exactly as it wraps the 3-point one.
        svc = self._service()
        svc.supports_8point_sensitivity.return_value = True
        coordinator = SettingsApplyCoordinator(svc, field_trailer_delay_s=0.05)
        snapshot = _empty_snapshot(
            sensitivity_left_8point=self._LEFT_8,
            sensitivity_right_8point=self._RIGHT_8,
        )

        with mock.patch(
            "zd_app.services.settings_apply_coordinator.time.sleep"
        ) as sleep:
            coordinator.apply_snapshot(snapshot)

        svc.set_left_stick_sensitivity_curve_8point.assert_called_once_with(self._LEFT_8)
        svc.set_right_stick_sensitivity_curve_8point.assert_called_once_with(self._RIGHT_8)
        # One settle sleep per 8-point write (left + right).
        self.assertEqual(sleep.call_count, 2)
        for call_args in sleep.call_args_list:
            self.assertAlmostEqual(call_args.args[0], 0.05)

    def test_mixed_one_stick_8point_other_falls_back_to_3point(self) -> None:
        # Only LEFT carries an 8-point curve; a capable device writes LEFT via
        # 0x86 and RIGHT via the 3-point fallback.
        svc = self._service()
        svc.supports_8point_sensitivity.return_value = True
        coordinator = SettingsApplyCoordinator(svc, field_trailer_delay_s=0.0)
        snapshot = _empty_snapshot(
            sensitivity_left_8point=self._LEFT_8,
            sensitivity_right=self._RIGHT_3,
        )

        coordinator.apply_snapshot(snapshot)

        svc.set_left_stick_sensitivity_curve_8point.assert_called_once_with(self._LEFT_8)
        svc.set_right_stick_sensitivity_curve.assert_called_once_with(self._RIGHT_3)
        svc.set_left_stick_sensitivity_curve.assert_not_called()
        svc.set_right_stick_sensitivity_curve_8point.assert_not_called()


if __name__ == "__main__":
    unittest.main()
