"""Bounded WriteFile: a controller that stops accepting reports must not hang the app."""

from __future__ import annotations

import ctypes
import dataclasses
import sys
import threading
import time
import unittest
from unittest import mock

from zd_app.i18n import t
from zd_app.services import settings_service as ss
from zd_app.services.settings_apply_coordinator import (
    ApplyFailure,
    SettingsApplyCoordinator,
    result_error_text,
)
from zd_app.services.settings_service import (
    ERROR_DEVICE_NOT_CONNECTED,
    ERROR_WRITE_TIMEOUT,
    ControllerNotAcceptingWritesError,
    PollingRate,
    SettingsService,
    WriteOutcome,
    empty_controller_snapshot,
)
from zd_app.services.write_verification import (
    CONTROLLER_NOT_RESPONDING_ERROR,
    fresh_read,
)

_PATH = r"\\?\hid#vid_413d&pid_2104&mi_02#7&1&0&0000#{4d1e55b2-f16f-11cf-88cb-001111000030}"
_FIRST = 0x101
_SECOND = 0x202
_WAIT_S = 2.0


class _FakeKernel32:
    """WriteFile/CancelIoEx fake. ``plans`` maps a handle to its write behaviour.

    ``ok`` completes at once. ``block`` waits for release, then aborts (995).
    ``block-then-ok`` waits for release, then succeeds; ``block-then-unplugged``
    waits, then fails with 1167. ReadFile always waits
    for its cancel, like a controller that never replies.
    """

    def __init__(self, plans, *, cancel_releases=True) -> None:
        self.plans = {handle: list(kinds) for handle, kinds in plans.items()}
        self.cancel_releases = cancel_releases
        self.writes: list[int] = []
        self.release = threading.Event()
        self._read_cancel = threading.Event()
        self._error = threading.local()
        self._write_blocked = False
        self.write_entered = threading.Event()

    def _finish(self, count_ptr, length, ok, error=995):
        self._error.value = 0 if ok else error
        if ok:
            ctypes.cast(count_ptr, ctypes.POINTER(ss.w.DWORD))[0] = length
        return int(ok)

    def WriteFile(self, handle, buf, length, written, overlapped):
        if overlapped is not None or length != ss.HID_FEATURE_REPORT_SIZE:
            raise AssertionError("WriteFile contract changed")
        self.writes.append(handle)
        kind = self.plans[handle].pop(0)
        self.write_entered.set()
        if kind != "ok":
            self._write_blocked = True
            if not self.release.wait(10.0):
                raise AssertionError("test never released the blocked write")
        if kind == "block-then-unplugged":
            return self._finish(written, length, False, ERROR_DEVICE_NOT_CONNECTED)
        return self._finish(written, length, kind != "block")

    def ReadFile(self, handle, buf, length, read, overlapped):
        self._read_cancel.wait(10.0)
        self._read_cancel.clear()
        return self._finish(read, length, False)

    def CancelIoEx(self, handle, overlapped):
        self._error.value = 0
        if not self._write_blocked:
            self._read_cancel.set()
        elif self.cancel_releases:
            self.release.set()
        return 1

    def GetLastError(self):
        return getattr(self._error, "value", 0)


class BoundedWriteTests(unittest.TestCase):
    def setUp(self) -> None:
        for name, value in (
            ("WRITE_FILE_TIMEOUT_MS", 40),
            ("WRITE_FILE_CANCEL_JOIN_TIMEOUT_MS", 200),
        ):
            patcher = mock.patch.object(ss, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _service(self, kernel, handles=(_FIRST, _SECOND)):
        patcher = mock.patch.object(ss._Win32, "kernel32", return_value=kernel)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(kernel.release.set)
        available = list(handles)
        self.opened: list[int] = []
        self.closed: list[int] = []

        def open_handle(_path):
            handle = available.pop(0)
            self.opened.append(handle)
            return handle, 0

        def close_handle(handle):
            # Production swallows close errors, so record every attempt and
            # check at the end instead of raising here.
            self.closed.append(handle)
            return True

        self.addCleanup(
            lambda: self.assertEqual(
                len(self.closed), len(set(self.closed)), "a handle was closed twice"
            )
        )

        service = SettingsService(
            enumerate_paths=lambda: [_PATH],
            open_write_handle=open_handle,
            open_read_write_handle=open_handle,
            close_handle=close_handle,
            flush_input=lambda _handle: True,
            sleep=lambda _s: None,
        )
        service._polling_rate_suffix = ss.POLLING_RATE_SUFFIX  # Already read.
        return service

    def _wait_until(self, predicate, message):
        deadline = time.monotonic() + _WAIT_S
        while not predicate():
            if time.monotonic() >= deadline:
                self.fail(message)
            time.sleep(0.002)

    def test_healthy_write_keeps_its_handle_and_leaves_no_lease(self) -> None:
        kernel = _FakeKernel32({_FIRST: ["ok", "ok"]})
        service = self._service(kernel)

        for _ in range(2):
            result = service.set_polling_rate(PollingRate.HZ_1000)
            self.assertEqual(result.outcome, WriteOutcome.OK)

        self.assertEqual(self.opened, [_FIRST])
        self.assertEqual(self.closed, [])
        self.assertEqual(service._active_io_leases, {})

    def test_blocked_write_is_cancelled_never_replayed_and_ends_the_burst(self) -> None:
        kernel = _FakeKernel32({_FIRST: ["block"], _SECOND: ["ok"]})
        service = self._service(kernel)

        started = time.monotonic()
        result = service.set_polling_rate(PollingRate.HZ_1000)
        self.assertLess(time.monotonic() - started, _WAIT_S)
        self.assertEqual(result.outcome, WriteOutcome.UNKNOWN)
        self.assertEqual(result.error_code, ERROR_WRITE_TIMEOUT)
        self.assertTrue(service.connection_requires_readmission)
        self.assertEqual(self.closed, [_FIRST])

        later = service.set_step_size(10)
        self.assertNotIn(later.outcome, (WriteOutcome.OK, WriteOutcome.OK_WITH_RETRY))
        self.assertEqual(kernel.writes, [_FIRST])
        self.assertEqual(self.opened, [_FIRST])

        service.stop()
        service._polling_rate_suffix = ss.POLLING_RATE_SUFFIX  # Read again.
        self.assertEqual(
            service.set_polling_rate(PollingRate.HZ_1000).outcome, WriteOutcome.OK
        )
        self.assertEqual(kernel.writes, [_FIRST, _SECOND])

    def test_apply_burst_stops_at_the_timeout_and_does_not_claim_a_swap(self) -> None:
        kernel = _FakeKernel32({_FIRST: ["block"]})
        service = self._service(kernel)
        snapshot = dataclasses.replace(
            empty_controller_snapshot(), polling_rate=PollingRate.HZ_1000, step_size=10
        )

        result = SettingsApplyCoordinator(
            service, step_size_trailer_delay_s=0, field_trailer_delay_s=0
        ).apply_snapshot(snapshot)

        self.assertEqual(kernel.writes, [_FIRST])
        self.assertEqual(result.succeeded, 0)
        self.assertEqual(len(result.attempted_labels), 1)
        self.assertEqual(len(result.failed), 2)
        self.assertEqual(result.failed[0].error, t("apply.read.not_responding"))
        self.assertEqual([f.problem for f in result.failed], ["unknown", "not_sent"])
        self.assertTrue(result.failed[0].is_transient)
        self.assertEqual(
            result.failed[1].error, t("apply.error.not_responding_not_written")
        )

    def test_second_manual_apply_after_a_timeout_keeps_the_reason(self) -> None:
        kernel = _FakeKernel32({_FIRST: ["block"]})
        service = self._service(kernel)
        service.set_polling_rate(PollingRate.HZ_1000)

        for again in (
            lambda: service.set_polling_rate(PollingRate.HZ_1000),
            lambda: service.set_step_size(10),
            lambda: service.set_back_paddle_binding(
                ss.MacroSlot.M1, ss.BackPaddleBinding(None)
            ),
        ):
            self.assertEqual(
                result_error_text(again()), t("apply.read.not_responding")
            )
        self.assertEqual(kernel.writes, [_FIRST])

    def test_read_after_a_timed_out_write_is_refused_until_readmission(self) -> None:
        kernel = _FakeKernel32({_FIRST: ["block"]})
        service = self._service(kernel)
        service.set_polling_rate(PollingRate.HZ_1000)
        service.last_read_skipped_fields = 5

        self.assertTrue(service.write_timed_out)
        with self.assertRaises(ControllerNotAcceptingWritesError):
            service.get_all_settings()
        self.assertEqual(service.last_read_skipped_fields, 0)

        service.stop()
        self.assertFalse(service.write_timed_out)

    def test_restart_during_a_blocked_write_opens_no_second_handle(self) -> None:
        # The gap before the deadline: nothing has timed out yet, but the write
        # is already in the kernel on a handle that stop() retires.
        kernel = _FakeKernel32({_FIRST: ["block"], _SECOND: ["ok"]})
        service = self._service(kernel)
        results = []
        with mock.patch.object(ss, "WRITE_FILE_TIMEOUT_MS", 5000):
            caller = threading.Thread(
                target=lambda: results.append(
                    service.set_polling_rate(PollingRate.HZ_1000)
                )
            )
            caller.start()
            self.assertTrue(kernel.write_entered.wait(_WAIT_S))
            service.stop()
            self.assertNotEqual(service.start(), ss.SetPollingRateOutcome.OK)
            # Still blocked, but within its deadline: not a timeout.
            self.assertFalse(service.write_timed_out)
            self.assertEqual(self.opened, [_FIRST])
            self.assertEqual(self.closed, [])

            kernel.release.set()
            caller.join(_WAIT_S)
        self.assertFalse(caller.is_alive())
        self.assertEqual(results[0].outcome, WriteOutcome.WRITE_FAILED)
        self.assertEqual(self.closed, [_FIRST])
        self.assertEqual(service.start(), ss.SetPollingRateOutcome.OK)

    def test_restart_before_the_write_registers_sends_nothing(self) -> None:
        # The gap between the caller's lease and the worker: the old session
        # ends and a new one opens before WriteFile is ever called.
        kernel = _FakeKernel32({_FIRST: ["ok"], _SECOND: ["ok"]})
        service = self._service(kernel)
        register = service._writer_started

        def restart_first(writer, admission):
            service.stop()
            self.assertEqual(service.start(), ss.SetPollingRateOutcome.OK)
            return register(writer, admission)

        with mock.patch.object(service, "_writer_started", restart_first):
            result = service.set_polling_rate(PollingRate.HZ_1000)

        self.assertEqual(result.outcome, WriteOutcome.NOT_SENT)
        self.assertEqual(kernel.writes, [])
        self.assertEqual(self.closed, [_FIRST])
        self.assertEqual(service._active_io_leases, {})
        self.assertEqual(service._active_writers, {})
        service._polling_rate_suffix = ss.POLLING_RATE_SUFFIX  # Read again.
        self.assertEqual(
            service.set_polling_rate(PollingRate.HZ_1000).outcome, WriteOutcome.OK
        )
        self.assertEqual(kernel.writes, [_SECOND])

    def test_readback_after_a_timeout_does_not_claim_a_swap(self) -> None:
        kernel = _FakeKernel32({_FIRST: ["block"]})
        service = self._service(kernel)
        service.set_polling_rate(PollingRate.HZ_1000)

        _snapshot, _success, errors = fresh_read(service)

        self.assertEqual(set(errors.values()), {CONTROLLER_NOT_RESPONDING_ERROR})

    def test_query_timeout_during_a_read_logs_the_real_reason(self) -> None:
        for read in (fresh_read, SettingsService.get_all_settings):
            with self.subTest(read=read.__name__):
                service = self._service(_FakeKernel32({_FIRST: ["block"]}))
                get_polling_rate = service.get_polling_rate

                def swallow_the_timeout():
                    # As the optional getters of a batch do.
                    with self.assertRaises(ControllerNotAcceptingWritesError):
                        get_polling_rate()

                service.get_polling_rate = swallow_the_timeout
                with self.assertLogs("zd_app", "WARNING") as logs:
                    read(service)
                text = "\n".join(logs.output)
                self.assertIn("stopped responding", text)
                self.assertNotIn("identity changed", text)

    def test_retry_after_a_timeout_sends_nothing_and_gives_the_reason(self) -> None:
        kernel = _FakeKernel32({_FIRST: ["block"]})
        service = self._service(kernel)
        service.set_polling_rate(PollingRate.HZ_1000)
        retry = mock.Mock()

        result = SettingsApplyCoordinator(service).retry_failures(
            [ApplyFailure("polling", "timed out", True, retry)]
        )

        retry.assert_not_called()
        self.assertEqual(
            [failure.error for failure in result.failed],
            [t("apply.error.not_responding_not_written")],
        )
        self.assertEqual([failure.problem for failure in result.failed], ["not_sent"])
        self.assertEqual(kernel.writes, [_FIRST])

    def test_read_error_1460_does_not_end_the_session(self) -> None:
        service = self._service(_FakeKernel32({_FIRST: ["ok"]}))
        service._read_file = mock.Mock(
            side_effect=ss.SettingsServiceError(
                "ReadFile failed (Win32 err 1460)", win32_error=ERROR_WRITE_TIMEOUT
            )
        )

        service.get_polling_rate()

        service._read_file.assert_called()
        self.assertFalse(service.write_timed_out)
        self.assertEqual(self.closed, [])

    def test_timeout_outside_the_setter_result_still_explains_the_abort(self) -> None:
        # The first setter succeeds, but the session times out behind it, as
        # when a setter's own verification query blocks.
        kernel = _FakeKernel32({_FIRST: ["ok", "block"]})
        service = self._service(kernel)
        send = service.set_polling_rate

        def then_time_out(rate):
            result = send(rate)
            send(rate)
            return result

        snapshot = dataclasses.replace(
            empty_controller_snapshot(),
            polling_rate=PollingRate.HZ_1000,
            vibration=ss.VibrationSettings(
                10, 10, 10, 10, ss.TriggerVibrationMode(0)
            ),
            step_size=10,
        )
        with mock.patch.object(service, "set_polling_rate", then_time_out):
            result = SettingsApplyCoordinator(
                service, step_size_trailer_delay_s=0, field_trailer_delay_s=0
            ).apply_snapshot(snapshot)

        self.assertEqual(result.succeeded, 1)
        self.assertEqual(
            [failure.error for failure in result.failed],
            [t("apply.error.not_responding_not_written")] * 2,
        )
        self.assertEqual(kernel.writes, [_FIRST, _FIRST])

    def test_unplug_during_cancel_keeps_the_disconnect_error(self) -> None:
        kernel = _FakeKernel32({_FIRST: ["block-then-unplugged"]})
        service = self._service(kernel)

        result = service.set_polling_rate(PollingRate.HZ_1000)

        self.assertEqual(result.error_code, ERROR_DEVICE_NOT_CONNECTED)
        self.assertEqual(kernel.writes, [_FIRST])
        self.assertFalse(service.write_timed_out)
        self.assertTrue(service.connection_requires_readmission)

    def test_what_went_out_as_the_connection_ended_is_unknown(self) -> None:
        # One that is still in the kernel may finish later, so it's the same.
        for how in ("ok", "block"):
            with self.subTest(how):
                kernel = _FakeKernel32({_FIRST: [how]}, cancel_releases=False)
                service = self._service(kernel)
                dispatch = service._dispatch_write

                def then_stop(*args, **kwargs):
                    sent = dispatch(*args, **kwargs)
                    service.stop()
                    return sent

                with mock.patch.object(service, "_dispatch_write", then_stop):
                    result = service.set_step_size(10)
                self.assertEqual(kernel.writes, [_FIRST])
                self.assertEqual(result.outcome, WriteOutcome.UNKNOWN)
                self.assertEqual(result_error_text(result), t("apply.read.not_responding"))
                kernel.release.set()
                self._wait_until(
                    lambda: not service._active_writers, "blocked writer never cleared"
                )

    def test_uncancellable_write_blocks_every_new_handle_until_it_returns(self) -> None:
        kernel = _FakeKernel32({_FIRST: ["block"], _SECOND: ["ok"]}, cancel_releases=False)
        service = self._service(kernel)

        result = service.set_polling_rate(PollingRate.HZ_1000)
        self.assertEqual(result.error_code, ERROR_WRITE_TIMEOUT)
        # It may arrive at any time, so what was read before is outdated already.
        self.assertEqual(service.setting_writes_begun, 1)
        self.assertIsNone(service.last_setting_sent_at)
        # The kernel still owns the write: its handle must stay open, and an
        # explicit re-admission must not start a second one beside it.
        self.assertEqual(self.closed, [])
        service.stop()
        refused = service.set_polling_rate(PollingRate.HZ_8000)
        self.assertEqual(refused.outcome, WriteOutcome.OPEN_FAILED)
        self.assertEqual(result_error_text(refused), t("apply.read.not_responding"))
        with self.assertRaises(ControllerNotAcceptingWritesError):
            service.get_all_settings()
        # stop() cleared the session's own flag; the stuck write is still why.
        self.assertTrue(service.write_timed_out)
        self.assertEqual(
            set(fresh_read(service)[2].values()), {CONTROLLER_NOT_RESPONDING_ERROR}
        )
        self.assertEqual(self.opened, [_FIRST])

        kernel.release.set()
        self._wait_until(
            lambda: not service._active_writers, "blocked writer never cleared"
        )
        self.assertFalse(service.write_timed_out)
        self.assertIsNotNone(service.last_setting_sent_at)
        self.assertEqual(self.closed, [_FIRST])
        self.assertEqual(service._active_io_leases, {})
        service._polling_rate_suffix = ss.POLLING_RATE_SUFFIX  # Read again.
        self.assertEqual(
            service.set_polling_rate(PollingRate.HZ_1000).outcome, WriteOutcome.OK
        )
        self.assertEqual(kernel.writes, [_FIRST, _SECOND])

    def test_write_that_completes_during_cancel_reports_success(self) -> None:
        kernel = _FakeKernel32({_FIRST: ["block-then-ok"]})
        service = self._service(kernel)

        result = service.set_polling_rate(PollingRate.HZ_1000)

        self.assertEqual(result.outcome, WriteOutcome.OK)
        self.assertFalse(service.connection_requires_readmission)

    def test_silent_then_blocked_controller_fails_the_whole_read_promptly(self) -> None:
        # The field sequence: the first query is accepted but never answered,
        # then the next query blocks inside WriteFile. Nothing is asked after that.
        kernel = _FakeKernel32({_FIRST: ["ok", "block"]})
        service = self._service(kernel)

        for _ in range(2):
            started = time.monotonic()
            with self.assertRaises(ControllerNotAcceptingWritesError):
                service.get_all_settings()
            self.assertLess(time.monotonic() - started, _WAIT_S)
            self.assertEqual(kernel.writes, [_FIRST, _FIRST])

    def test_writer_thread_that_cannot_start_releases_its_lease(self) -> None:
        kernel = _FakeKernel32({_FIRST: ["ok"]})
        service = self._service(kernel)
        service.start()

        with mock.patch.object(
            ss.threading.Thread, "start", side_effect=RuntimeError("no threads")
        ), self.assertRaises(RuntimeError):
            service.set_polling_rate(PollingRate.HZ_1000)

        self.assertEqual(service._active_io_leases, {})
        self.assertEqual(service._active_writers, {})
        self.assertEqual(kernel.writes, [])


@unittest.skipUnless(sys.platform == "win32", "real Win32 synchronous I/O")
class RealBlockedWriteTests(unittest.TestCase):
    def test_real_cancel_unblocks_a_synchronous_write(self) -> None:
        """A full pipe blocks WriteFile as a non-draining HID endpoint does."""

        import _winapi

        payload = bytes(ss.HID_FEATURE_REPORT_SIZE)
        read_end, write_end = _winapi.CreatePipe(None, 1)
        try:
            with mock.patch.object(ss, "WRITE_FILE_TIMEOUT_MS", 150):
                for _ in range(200):
                    started = time.monotonic()
                    ok, err, _written = ss._default_write_file(write_end, payload)
                    if not ok:
                        break
                else:
                    self.fail("the pipe never filled")
            self.assertEqual(err, ERROR_WRITE_TIMEOUT)
            self.assertLess(time.monotonic() - started, _WAIT_S)
            self.assertFalse(
                [t for t in threading.enumerate() if t.name == "hid-write-bounded"]
            )
        finally:
            _winapi.CloseHandle(write_end)
            _winapi.CloseHandle(read_end)


if __name__ == "__main__":
    unittest.main()
