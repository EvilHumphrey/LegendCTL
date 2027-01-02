"""Nothing for one controller reaches another that was swapped in unnoticed.

The window notices a swap by looking every few seconds. Until it does, only the
connection itself can tell. These run the real settings service on fake handles.
"""

from __future__ import annotations

import ctypes
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import dearpygui.dearpygui as dpg

import main_zd
from tests.r2_shell_test_helpers import empty_snapshot, make_shell
from tests.test_settings_service import _FAKE_PATH, _HANDLE, _READ_WRITE_HANDLE
from tests.test_settings_service_continuity import _SECOND_HANDLE, _SECOND_PATH
from zd_app import i18n
from zd_app.models import WrapperProfile
from zd_app.services import device_service
from zd_app.services.device_service import DeviceService
from zd_app.services.import_classifier import RiskCategory
from zd_app.services.settings_apply_coordinator import (
    ApplyFailure,
    result_error_text,
    result_is_transient,
)
from zd_app.services.settings_service import (
    BackPaddleBinding,
    ControllerButtonTarget,
    MacroSlot,
    PollingRate,
    SetPollingRateOutcome,
    SettingsService,
    TriggerVibrationMode,
    VibrationSettings,
)
from zd_app.ui import app_shell
from zd_app.ui.safe_import_model import ImportAudit

_PATHS = {"A": _FAKE_PATH, "B": _SECOND_PATH}
_WRITE_HANDLES = {_FAKE_PATH: _HANDLE, _SECOND_PATH: _SECOND_HANDLE}
_UNBOUND, _A = (BackPaddleBinding(target) for target in (None, ControllerButtonTarget.A))
_M1_TO_A = {MacroSlot.M1: _A}
_WEAK, _STRONG = (VibrationSettings(n, n, n, n, TriggerVibrationMode.NATIVE) for n in (11, 85))


class _Pc:
    """What's plugged in, and what each controller was sent."""

    def __init__(self, *units: str) -> None:
        self.units = units
        self.hidden: set[str] = set()  # Plugged in, but its settings can't be reached.
        self.open_error = 0
        self.sent: list[int] = []
        self.asked: list[int] = []
        self.write_results: list[tuple[bool, int, int]] = []
        self.on_connect = lambda: None

    def controller_of(self, instance_id):
        """A unit's name, for it and for what its path names."""

        paths = {device_service._instance_id_of_path(path): unit for unit, path in _PATHS.items()}
        unit = paths.get(instance_id, instance_id)
        return unit if unit in self.units else None

    def connect(self, path):
        self.on_connect()
        return (None, self.open_error) if self.open_error else (_WRITE_HANDLES[path], 0)

    def connect_for_reading(self, path):
        handle, error = self.connect(path)
        return handle and handle + _READ_WRITE_HANDLE, error

    def write(self, handle, payload):
        if handle not in (_HANDLE, _SECOND_HANDLE):
            self.asked.append(handle)
            return True, 0, len(payload)
        self.sent.append(handle)
        return self.write_results.pop(0) if self.write_results else (True, 0, len(payload))

    def service(self) -> SettingsService:
        return SettingsService(
            enumerate_paths=lambda: [_PATHS[u] for u in self.units if u not in self.hidden],
            open_write_handle=self.connect,
            open_read_write_handle=self.connect_for_reading,
            write_file=self.write,
            read_file=MagicMock(side_effect=TimeoutError("no reply")),
            close_handle=lambda _handle: True,
            sleep=lambda _seconds: None,
        )


class RightControllerTests(unittest.TestCase):
    def setUp(self) -> None:
        i18n.set_locale("en")
        dpg.create_context()
        self.addCleanup(dpg.destroy_context)
        self.questions: list = []
        for target, name, kwargs in (
            (app_shell.time, "sleep", {}),
            (app_shell, "safe_import", {"NAME_INPUT": "not on the page"}),
            (app_shell.logger, "error", {}),
            (
                device_service, "_controller_of",
                {"side_effect": lambda instance_id: self.pc.controller_of(instance_id)},
            ),
        ):
            patcher = patch.object(target, name, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _start(self, *units: str) -> None:
        self.pc = _Pc(*units)
        self.service = self.pc.service()
        self.shell = shell = make_shell(settings_service=self.service)
        shell.device_service = self.device = DeviceService()
        self._notice("A")
        shell.show_our_controller_to(self.service)
        self._show_settings_of("A")
        self.jobs: list = []
        self.questions.clear()
        shell._hid_executor = lambda job, deliver: self.jobs.append((job, deliver))
        shell._defer_modal_swap = lambda open_it, **_kwargs: open_it()
        shell._open_no_restore_point_confirm = lambda **kwargs: self.questions.append(
            kwargs["on_continue"]
        )
        shell._create_safe_import_restore_point = lambda *_a, **_k: "rp"
        for name in (
            "rebuild_current_screen", "refresh_from_controller", "_show_apply_failure_modal",
            "_open_profile_apply_readback_details_modal", "_verify_safe_import_write",
        ):
            setattr(shell, name, MagicMock())
        shell.restore_point_service.capture.return_value = None

    def _notice(self, unit: str, kind: str = "zd_ultimate_legend") -> None:
        state = self.device.state
        state.connection_state, state.device_class, state.stable_identifier = "connected", kind, unit
        self.shell._observe_controller_presence()

    def _show_settings_of(self, unit: str) -> None:
        self.shell._take_read(
            empty_snapshot(vibration=_WEAK, back_paddle_bindings={MacroSlot.M1: _UNBOUND}), unit
        )

    def _run_jobs(self) -> None:
        while self.jobs:
            job, deliver = self.jobs.pop(0)
            try:
                result = job()
            except Exception as exc:
                result = exc
            deliver(result)
            self.shell._drain_hid_job_completions()

    # --- each way to send something; they stop where a swap can go unnoticed ---

    def _apply(self, field="back_paddle_bindings", value=_A, slot=MacroSlot.M1):
        self.shell.draft.put(field, value, slot)
        self.shell.apply_changes()
        self._run_jobs()
        return self.questions.pop()

    def _a_retry(self):
        # It was made while the other connection was open.
        send = lambda: self.service.set_back_paddle_binding(MacroSlot.M1, _A)
        failure = ApplyFailure("back_paddle_M1", "no", True, retry_fn=send)
        return lambda: self.shell._retry_failed_settings([failure])

    def _an_import(self):
        self.shell._safe_import_result = SimpleNamespace(
            profile=WrapperProfile("Import", empty_snapshot(back_paddle_bindings=_M1_TO_A)),
            generated_name="Imported", audit=ImportAudit(), categories={RiskCategory.LAYOUT: []},
        )
        self.shell._safe_import_selected = {RiskCategory.LAYOUT}
        return lambda: self.shell.safe_import_apply(apply_to_controller=True)

    WAYS = (_apply, _a_retry, _an_import)

    def _each_way(self, *units, check) -> None:
        for way in self.WAYS:
            with self.subTest(way.__name__):
                self._start(*units)
                check(way(self))

    def test_it_reaches_the_controller_that_stayed(self) -> None:
        def check(go_on):
            self.assertIsNone(self.service.last_setting_sent_at)
            go_on()
            self._run_jobs()
            self.assertEqual(set(self.pc.sent), {_HANDLE})
            self.assertIsNotNone(self.service.last_setting_sent_at)

        self._each_way("A", check=check)

    def test_it_does_not_reach_one_swapped_in_unnoticed(self) -> None:
        # With both plugged in there's no connection for it to have begun on.
        def check(go_on):
            self.assertIsNone(self.service.current_session_admission())
            self.pc.units = ("B",)
            go_on()
            self._run_jobs()
            self.assertEqual(self.pc.sent + self.pc.asked, [])
            self.assertIsNone(self.service.current_session_admission())

        self._each_way("A", "B", check=check)

    def test_it_does_not_reach_one_noticed_while_connecting(self) -> None:
        def check(go_on):
            self.pc.units = ("B",)
            self.pc.on_connect = lambda: self._notice("B")
            go_on()
            self._run_jobs()
            self.assertEqual(self.pc.sent, [])

        self._each_way("A", "B", check=check)

    def test_it_does_not_reach_one_that_is_alone_only_later(self) -> None:
        # Two are plugged in when the job looks, and one when it sends.
        def check(go_on):
            opened = app_shell._EditSession.open

            def then_unplug(session):
                result = opened(session)
                self.pc.units = ("A",)
                return result

            with patch.object(app_shell._EditSession, "open", then_unplug):
                go_on()
                self._run_jobs()
            self.assertEqual(self.pc.sent, [])

        self._each_way("A", "B", check=check)

    def test_it_does_not_reach_one_whose_connection_failed_before(self) -> None:
        def check(go_on):
            self.pc.units = ("B",)
            self.pc.open_error = 5
            self.service.get_step_size()
            self.assertIsNone(self.service.target_path)
            self.pc.open_error = 0
            go_on()
            self._run_jobs()
            self.assertEqual(self.pc.sent + self.pc.asked, [])

        self._each_way("A", "B", check=check)

    def test_it_does_not_reach_the_only_one_windows_gives_a_way_to(self) -> None:
        # The one on screen is plugged in, but the connection is to the other one.
        def check(go_on):
            self.pc.hidden = {"A"}
            go_on()
            self._run_jobs()
            self.assertEqual(self.pc.sent + self.pc.asked, [])

        self._each_way("A", "B", check=check)

    def test_one_found_later_is_not_connected_to_before_its_on_screen(self) -> None:
        self._start("A", "B")
        late, self.shell.settings_service = self.pc.service(), None
        self.pc.units = ("B",)
        stop = threading.Event()
        waits = []

        def wait(_seconds):
            waits.append(self.shell.settings_service)
            if len(waits) == 3:
                self._notice("B")
            return len(waits) == 5

        with patch.object(stop, "wait", wait):
            main_zd._settings_service_watchdog(self.shell, late, stop)
        self.assertEqual(waits, [None, None, None, late, late])

    def test_a_connection_from_before_the_window_is_let_go_if_its_another_one(self) -> None:
        for shown, kept in (("A", True), ("B", False)):
            with self.subTest(shown=shown):
                self._start("A")
                early = self.pc.service()
                self.assertEqual(early.start(), SetPollingRateOutcome.OK)
                self.pc.units = ("A", "B")
                self._notice(shown)
                self.shell.attach_settings_service(early)
                early.let_go_of_another_controller()
                self.assertEqual(early.target_path is not None, kept)
        self._start("A")
        self.service.let_go_of_another_controller()  # Nothing is open.

    def test_a_second_handle_is_asked_about_as_well(self) -> None:
        self._start("A")
        self.assertIsNotNone(self.service.admit_write_operation())
        self.service.confirm_controller = lambda _path: False
        self.assertIsNone(self.service.admit_read_batch())
        self.assertEqual(self.pc.asked, [])

    def test_a_setting_refused_while_sending_is_not_a_failed_write(self) -> None:
        for again in (False, True):
            with self.subTest(again=again):
                self._start("A")
                coordinator = self.shell._apply_coordinator
                snapshot = empty_snapshot(back_paddle_bindings=_M1_TO_A)
                send = self.service.set_back_paddle_binding

                def gone(*args):
                    self.pc.units = ()
                    return send(*args)

                with patch.object(self.service, "set_back_paddle_binding", gone):
                    result = coordinator.apply_snapshot(snapshot)
                    if again:
                        self.service.stop()
                        self.pc.units = ("A",)
                        result = coordinator.retry_failures(result.failed)
                self.assertEqual(self.pc.sent, [])
                self.assertEqual((len(result.failed), result.attempted_labels), (1, ()))
                self.assertTrue(result.nothing_sent)

    def test_what_was_sent_before_a_refusal_still_counts(self) -> None:
        self._start("A")
        coordinator = self.shell._apply_coordinator

        def half(*_args):
            self.service.set_vibration(_WEAK)
            return SimpleNamespace(outcome=SetPollingRateOutcome.OPEN_FAILED, error_code=5)

        with patch.object(self.service, "set_back_paddle_binding", half):
            result = coordinator.apply_snapshot(empty_snapshot(back_paddle_bindings=_M1_TO_A))
            self.assertFalse(result.nothing_sent)
            self.pc.sent.clear()
            result = coordinator.retry_failures(result.failed)
            self.assertFalse(result.nothing_sent)

    def test_a_withdrawn_preview_leaves_another_page_alone(self) -> None:
        self._start("A")
        for before, after, rebuilt in (
            ("about", "about", 0),
            ("restore_points", "about", 0),  # Opened in that same frame.
            ("restore_points", "restore_points", 1),
        ):
            with self.subTest(before=before, after=after), patch.object(
                app_shell.restore_points, "invalidate_if_session_changed", return_value=True
            ), patch.object(self.shell, "_defer_ui_call") as later:
                self.shell.rebuild_current_screen.reset_mock()
                self.shell.current_screen = before
                self.shell._last_presence_poll = app_shell.time.time()
                self.shell._tick()
                self.shell.current_screen = after
                for call in later.call_args_list:
                    call.args[0]()
                self.assertEqual(self.shell.rebuild_current_screen.call_count, rebuilt)

    # --- a connection that was made before the window saw the other one ---

    def _attach_late(self, units, hidden=()) -> SettingsService:
        """A connection to A arrives while B is already on screen."""

        self.shell.settings_service = None
        self.pc.units = ("A",)
        late = self.pc.service()
        self.shell.show_our_controller_to(late)
        self.assertEqual(late.start(), SetPollingRateOutcome.OK)
        self.pc.units, self.pc.hidden = units, set(hidden)
        self._notice("B")
        self.shell._last_connection_state = "connected"  # It saw B arrive already.
        self.shell.attach_settings_service(late)
        self.service = late
        return late

    def test_a_late_connection_is_not_used_for_the_one_on_screen_since(self) -> None:
        for units, hidden in ((("A", "B"), "B"), (("B",), "")):
            self._start("A")
            late = self._attach_late(units, hidden)
            self.assertEqual(
                late.set_vibration(_WEAK).outcome, SetPollingRateOutcome.DEVICE_NOT_FOUND
            )
            self.assertIsNone(late.get_vibration())
            self.assertEqual(self.pc.sent + self.pc.asked, [])
        # Nor for what was clicked before the window got to check it.
        for way in self.WAYS:
            with self.subTest(way.__name__):
                self._start("A")
                self._attach_late(("A", "B"), "B")
                self._show_settings_of("B")
                way(self)()
                self._run_jobs()
                self.assertEqual(self.pc.sent + self.pc.asked, [])

    def test_the_window_lets_go_of_a_late_connection_to_another_one(self) -> None:
        for refused_before in (False, True):
            for units, hidden, connects in (
                (("B",), "", True), (("A", "B"), "B", False),
            ):
                with self.subTest(units=units, refused_before=refused_before):
                    self._start("A")
                    late = self._attach_late(units, hidden)
                    if refused_before:
                        late.set_vibration(_WEAK)
                        self.assertTrue(late.connection_requires_readmission)
                    with patch.object(self.device, "refresh_state"):
                        self.shell._tick_settings_service_tasks(0.0)
                    self.assertIsNone(late.target_path)
                    self.assertEqual(late.start() == SetPollingRateOutcome.OK, connects)
                    self.assertEqual(late.target_path, _SECOND_PATH if connects else None)

    def test_letting_go_keeps_what_a_silent_controller_ended(self) -> None:
        self._start("A")
        self.pc.write_results = [(False, 1460, 0)]
        self.service.set_vibration(_WEAK)
        self.assertTrue(self.service.stopped_answering)
        self.service.let_go_of_another_controller()
        self.assertTrue(self.service.stopped_answering)

    def test_a_connection_ends_when_another_controller_is_noticed(self) -> None:
        self._start("A")
        admission = self.service.admit_write_operation()
        self.assertTrue(self.service.session_admission_is_current(admission))
        self._notice("B")
        self.assertFalse(self.service.session_admission_is_current(admission))
        self.assertTrue(self.service.connection_requires_readmission)

    # --- refused at the last moment ------------------------------------

    def _gone_just_before_sending(self):
        """The connection ends after it was checked and before it's used."""

        return patch.object(self.service, "_acquire_io_lease", return_value=False)

    def test_what_never_went_out_is_not_a_failed_write(self) -> None:
        for setting, send in (
            ("back_paddle_M1", lambda: self.service.set_back_paddle_binding(MacroSlot.M1, _A)),
            ("vibration", lambda: self.service.set_vibration(_WEAK)),
            ("polling_rate", lambda: self.service.set_polling_rate(PollingRate.HZ_1000)),
            ("step_size", lambda: self.service.set_step_size_verified(1)),
        ):
            with self.subTest(setting):
                self._start("A")
                with self._gone_just_before_sending():
                    result = send()
                self.assertEqual(result.outcome, SetPollingRateOutcome.NOT_SENT)
                self.assertEqual(self.pc.sent, [])
                self.assertEqual(result_error_text(result).split(" (")[0], "not sent to the controller")
                self.assertTrue(result_is_transient(result))

    def test_an_apply_refused_at_the_last_moment_changes_nothing(self) -> None:
        for way in (RightControllerTests._apply, RightControllerTests._a_retry):
            with self.subTest(way.__name__):
                self._start("A")
                self.shell._record_wear_event = MagicMock()
                go_on = way(self)
                with self._gone_just_before_sending(), patch.object(
                    self.shell, "_forget_controller_values"
                ):
                    go_on()
                    self._run_jobs()
                self.assertEqual(self.pc.sent, [])
                self.assertIsNone(self.device.state.last_write_result)
                self.shell._record_wear_event.assert_not_called()

    def test_one_that_goes_while_it_is_refused_was_not_sent_anything(self) -> None:
        for way in (RightControllerTests._apply, RightControllerTests._a_retry):
            for when in ("while sending", "before it is told"):
                with self.subTest(way.__name__, when=when):
                    self._start("A")
                    go_on = way(self)
                    drain = self.shell._drain_hid_job_completions

                    def refuse(*_args, **_kwargs):
                        if when == "while sending":
                            self._notice("B")
                        return False

                    def told() -> None:
                        if when == "before it is told":
                            self._notice("B")
                        drain()

                    with patch.object(
                        self.service, "_acquire_io_lease", side_effect=refuse
                    ), patch.object(self.shell, "_drain_hid_job_completions", told):
                        go_on()
                        self._run_jobs()
                    self.assertEqual(self.pc.sent, [])
                    state = self.device.state
                    self.assertIsNone(state.last_write_result)
                    said = self.shell._last_result_text()
                    self.assertNotIn(i18n.t("apply.device_changed_after_write"), said)

    def test_a_setting_that_was_sent_once_was_sent(self) -> None:
        self._start("A")
        write = self.service._write_payload
        tries = []

        def second_refused(*args, **kwargs):
            tries.append(1)
            return write(*args, **kwargs) if len(tries) == 1 else (False, 1167, 0)

        with patch.object(self.service, "_write_payload", second_refused), patch.object(
            self.service, "get_step_size", return_value=7
        ):
            result = self.service.set_step_size_verified(1)
        self.assertEqual((len(self.pc.sent), len(tries)), (1, 2))
        self.assertEqual(result.outcome, SetPollingRateOutcome.OK)
        self.assertTrue(result.verify_inconclusive)

    def test_a_write_that_timed_out_is_not_called_failed(self) -> None:
        def check(go_on):
            self.pc.write_results = [(False, 1460, 0)]
            go_on()
            self._run_jobs()
            self.assertEqual(len(self.pc.sent), 1)
            state = self.device.state
            self.assertEqual(
                (state.last_write_result, state.sync_status), ("unknown", "Apply Unclear"),
            )
            said = self.shell._last_result_text()
            self.assertNotIn("1 failed", said)
            self.assertFalse(said.startswith("Failed"))

        self._each_way("A", check=check)
        # And one the controller did turn down.
        for written, result in (((False, 1460, 0), "unknown"), ((False, 5, 0), "failed")):
            with self.subTest(written=written):
                self._start("A")
                self.pc.write_results = [written] * 2
                self._apply("vibration", _STRONG, None)()
                self._run_jobs()
                self.assertTrue(self.pc.sent)
                self.assertEqual(self.device.state.last_write_result, result)
                self.assertEqual(
                    "can't tell whether these settings changed" in self.shell._last_result_text(),
                    result == "unknown",
                )

    # --- lost after everything was sent --------------------------------

    def test_nothing_to_send_is_not_about_a_lost_connection(self) -> None:
        nothing = SimpleNamespace(failed=[], nothing_sent=True)
        lost = SimpleNamespace(still_open=lambda: False)
        self._start("A")
        self.assertFalse(self.shell._ended_after_writing(nothing, lost))
        nothing.nothing_sent = False
        self.assertTrue(self.shell._ended_after_writing(nothing, lost))

    def test_a_result_is_not_confirmed_once_its_connection_was_lost(self) -> None:
        for way in (RightControllerTests._apply, RightControllerTests._a_retry):
            for lost in (False, True):
                with self.subTest(way.__name__, lost=lost):
                    self._start("A")
                    go_on = way(self)

                    def then(*_args, **_kwargs):
                        if lost and self.pc.sent:
                            self.pc.units = ("B",)
                            self.service.get_vibration()

                    # The last thing each of them does.
                    self.shell.refresh_from_controller.side_effect = then
                    retry = way is RightControllerTests._a_retry
                    with patch.object(app_shell.time, "sleep", then if retry else MagicMock()):
                        go_on()
                        self._run_jobs()
                    self.assertEqual(self.pc.sent and set(self.pc.sent), {_HANDLE})
                    gone = self.shell._last_result_text().startswith(
                        i18n.t("apply.device_changed_after_write"))
                    self.assertEqual(gone, lost, self.shell._last_result_text())

    # ------------------------------------------------------------------

    def test_the_service_connects_only_to_the_controller_on_screen(self) -> None:
        for units, shown, kind, connects in (
            (("A",), "A", "zd_ultimate_legend", True),
            (("B",), "A", "zd_ultimate_legend", False),
            (("A",), "xinput-slot-0", "generic_xinput", False),
        ):
            for connect in ("admit_write_operation", "admit_read_batch"):
                with self.subTest(units=units, shown=shown, connect=connect):
                    self._start(*units)
                    self._notice(shown, kind)
                    closed = self.service._close_handle = MagicMock(return_value=True)
                    self.assertEqual(getattr(self.service, connect)() is not None, connects)
                    self.assertEqual(closed.call_count, 0 if connects else 1)
                    # It connects by itself once the window caught up.
                    self._notice(units[0])
                    self.assertIsNotNone(getattr(self.service, connect)())

    def test_it_does_not_connect_if_windows_will_not_say(self) -> None:
        self._start("A")
        with patch.object(device_service, "_controller_of", return_value=None):
            self.assertIsNone(self.service.admit_write_operation())
        with patch.object(
            self.service, "confirm_controller", side_effect=RuntimeError("boom")
        ), self.assertLogs("zd_app.services.settings_service", "WARNING"):
            self.assertIsNone(self.service.admit_write_operation())
        self.assertIsNotNone(self.service.admit_write_operation())

    def test_a_service_from_the_start_is_told(self) -> None:
        self._start("A")
        with patch.object(app_shell.AppShell, "show_our_controller_to") as tell:
            make_shell(settings_service=self.service)
        tell.assert_called_once_with(self.service)

    def test_without_a_connection_it_says_nothing_was_sent(self) -> None:
        self._start("A", "B")
        self._apply()()
        self._run_jobs()
        self.assertEqual(self.pc.sent, [])
        self.assertIn(
            i18n.t("apply.result.nothing_sent", n=1), self.shell._last_result_text()
        )

    def test_a_late_service_is_told_too(self) -> None:
        self._start("A")
        late = self.pc.service()
        self.shell.attach_settings_service(late)
        self.pc.units = ("B",)
        self.assertEqual(late.start(), SetPollingRateOutcome.DEVICE_NOT_FOUND)


class _DeviceTree:
    """Windows' tree of devices, as cfgmgr32 tells about it."""

    def __init__(self, *chains) -> None:
        self.names = {}
        self.parents = {}
        for chain in chains:
            for name, parent in zip(chain, [*chain[1:], None]):
                self.names.setdefault(name.lower(), len(self.names) + 1)
                self.parents[name.lower()] = parent and parent.lower()
        self.broken: set[str] = set()

    def _name(self, device) -> str:
        return next(n for n, number in self.names.items() if number == device.value)

    def CM_Locate_DevNodeW(self, found, name, _flags):
        found._obj.value = self.names.get(name.lower(), 0)
        return 0 if found._obj.value else 13

    def CM_Get_Parent(self, found, device, _flags):
        parent = self.parents[self._name(device)]
        if parent is None:
            return 13
        found._obj.value = self.names[parent]
        return 0

    def CM_Get_Device_IDW(self, device, buffer, _length, _flags):
        name = self._name(device)
        if name in self.broken:
            return 13
        buffer.value = name.upper()
        return 0


class WhichControllerTests(unittest.TestCase):
    """The names are how Windows showed a real one."""

    _ZD = "VID_413D&PID_2104"
    _HUB = "USB\\VID_05E3&PID_0610\\5&1"
    PATH = (
        r"\\?\hid#vid_413d&pid_2104&mi_02#8&33be1974&0&0000#"
        "{4d1e55b2-f16f-11cf-88cb-001111000030}"
    )

    def setUp(self) -> None:
        zd, hub = self._ZD, self._HUB
        self.one, self.two = f"USB\\{zd}\\6&1b2b7d3c&0&1", f"USB\\{zd}\\6&1b2b7d3c&0&2"
        self.tree = _DeviceTree(
            (f"HID\\{zd}&MI_02\\8&33be1974&0&0000", f"USB\\{zd}&MI_02\\7&1&0&0002", self.one, hub),
            (f"USB\\{zd}&IG_01\\8&43700EA&0&01", f"USB\\{zd}&MI_00\\7&1&0&0000", self.one, hub),
            (f"USB\\{zd}&IG_01\\8&5555555&0&01", f"USB\\{zd}&MI_00\\7&2&0&0000", self.two, hub),
        )
        patcher = patch.object(device_service._Win32, "cfgmgr32", return_value=self.tree)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.device = DeviceService()

    def _is_at(self, shown: str) -> bool:
        self.device.state.stable_identifier = shown
        return self.device.zd_in_state_is_at(self.PATH)

    def test_parts_of_one_controller_belong_together(self) -> None:
        for shown, same in (
            (f"USB\\{self._ZD}&IG_01\\8&43700EA&0&01", True),
            (f"USB\\{self._ZD}&MI_00\\7&1&0&0000", True),
            (self.one, True),
            (f"USB\\{self._ZD}&IG_01\\8&5555555&0&01", False),
            (self.two, False),
            (self._HUB, False),
            ("xinput-slot-0", False),
            ("unknown", False),
        ):
            with self.subTest(shown=shown):
                self.assertEqual(self._is_at(shown), same)

    def test_without_an_answer_it_is_not(self) -> None:
        self.assertTrue(self._is_at(self.one))
        self.tree.broken = {self.one.lower()}
        self.assertFalse(self._is_at(self.one))
        self.tree.broken = set()
        self.tree.names.pop(f"hid\\{self._ZD}&mi_02\\8&33be1974&0&0000".lower())
        self.assertFalse(self._is_at(self.one))
        with patch.object(
            device_service._Win32, "cfgmgr32", side_effect=OSError("no")
        ), self.assertLogs("zd_app.services.device_service", "WARNING"):
            self.assertFalse(self._is_at(self.one))

    @unittest.skipUnless(hasattr(ctypes, "windll"), "asks Windows")
    def test_windows_answers(self) -> None:
        patch.stopall()
        with patch.object(device_service, "instance_id_is_allowlisted_zd", return_value=True):
            self.assertTrue(device_service._controller_of("HTREE\\ROOT\\0"))
            self.assertIsNone(device_service._controller_of("USB\\NOT_THERE\\0"))


if __name__ == "__main__":
    unittest.main()
