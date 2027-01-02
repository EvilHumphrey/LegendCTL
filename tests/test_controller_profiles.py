"""The controller's four profiles: every message names the right one."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from zd_app.services.settings_service import (
    CATEGORY_INFO,
    CONTROLLER_PROFILES,
    INFO_ANSWER_MAY_COME_S,
    BackPaddleBinding,
    ButtonMapping,
    ButtonSlot,
    ControllerButtonTarget,
    ControllerNotAcceptingWritesError,
    MacroSlot,
    PollingRate,
    SettingsService,
    WriteOutcome,
)
from zd_app.services.write_verification import fresh_read

PATH = r"\\?\hid#vid_413d&pid_2104&mi_02#7&1&0&0000#{guid}"


class FakeController:
    """Keeps step sizes and buttons of four profiles apart, like the real one.

    ``extra`` has the steps of each extra button by number, and ``starts`` the two
    bytes that say how it starts and whether it repeats.
    """

    def __init__(self, *, in_use: int = 0) -> None:
        self.in_use = in_use
        self.steps = [10, 20, 30, 40]
        self.buttons = [0x0F, 0x10, 0x11, 0x12]  # What A does: A, B, X, Y.
        self.suffixes = [(1, 1), (2, 2), (3, 3), (0, 1)]
        self.extra: list[dict[int, dict[int, bytes]]] = [{} for _ in range(4)]
        self.starts: list[dict[int, bytes]] = [{} for _ in range(4)]
        self.silent: set[tuple[int, int]] = set()  # Categories and parts it won't tell.
        self.sent: list[bytes] = []
        self.answers: list[bytes] = []
        self.silent_about_itself = 0
        # Answers about itself come this many questions too late.
        self.info_lag = 0
        self.held: list[bytes] = []
        self.refuses_to_switch = False
        self.wrong_profile_first = False
        # The middle of the 8-point curves, and how many questions about them it misses.
        self.curves = [41, 42, 43, 44]
        self.silent_about_curves = 0

    def write(self, _handle: int, payload: bytes) -> tuple[bool, int, int]:
        self.sent.append(bytes(payload))
        kind, category, profile = payload[4], payload[5], payload[6]
        if kind == 0x51:
            if category == CATEGORY_INFO and not self.refuses_to_switch:
                self.in_use = profile
            elif category == 0x0D:
                self.steps[profile] = payload[7]
            elif category == 0x05:
                steps = self.extra[profile].setdefault(payload[8], {})
                if payload[9] == 0:
                    steps.clear()
                if payload[10]:
                    steps[payload[9]] = payload[10:15] + payload[7:8] + payload[15:16]
            elif category == 0x12:
                self.starts[profile][payload[7]] = payload[8:10]
        else:
            answer = self._answer(category, profile, payload[7], payload[8])
            if category == CATEGORY_INFO and self.info_lag:
                self.held.append(answer)
                answer = self.held.pop(0) if len(self.held) > self.info_lag else b""
            self.answers.append(answer)
        return True, 0, len(payload)

    def _answer(self, category: int, profile: int, selector: int, part: int = 0) -> bytes:
        if (category, part) in self.silent:
            return b""
        r = bytearray(65)
        r[1:5] = bytes.fromhex("3055aad0")
        r[5], r[6] = category, profile
        if category == CATEGORY_INFO:
            if self.silent_about_itself:
                self.silent_about_itself -= 1
                return b""
            r[6:11] = self.in_use, 0, 1, 2, 4
        elif category == 0x0D:
            r[7] = self.steps[profile]
        elif category == 0x11:
            r[7:10] = 5, *self.suffixes[profile]
        elif category == 0x02:
            r[7:11] = selector, 1, 0, self.buttons[profile]
        elif category == 0x86:
            if self.silent_about_curves:
                self.silent_about_curves -= 1
                return b""
            middle = self.curves[profile]
            r[7] = selector
            r[8:24] = 0, 0, 10, 10, 20, 20, middle, middle, 60, 60, 70, 70, 80, 80, 100, 100
        elif category == 0x05:
            r[7:16] = selector, part, *self.extra[profile].get(selector, {}).get(part, bytes(7))
        elif category == 0x12:
            r[7:10] = selector, *self.starts[profile].get(selector, bytes(2))
        else:
            r[7] = selector
        if self.wrong_profile_first and category != CATEGORY_INFO:
            self.wrong_profile_first = False
            other = bytearray(r)
            other[6], other[7] = (profile + 1) % 4, 99
            self.answers.append(bytes(other))
        return bytes(r)

    def read(self, _handle: int, _length: int, _timeout_ms: int) -> bytes:
        answer = self.answers.pop(0) if self.answers else b""
        if not answer:
            raise TimeoutError("no answer")
        return answer

    def service(self, **seams) -> SettingsService:
        opened = iter(range(100, 200))
        return SettingsService(
            enumerate_paths=lambda: [PATH],
            open_write_handle=lambda _path: (next(opened), 0),
            open_read_write_handle=lambda _path: (next(opened), 0),
            write_file=self.write,
            read_file=self.read,
            close_handle=lambda _handle: True,
            sleep=lambda _seconds: None,
            **seams,
        )


class ControllerProfileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.controller = FakeController(in_use=2)
        self.service = self.controller.service()
        self.addCleanup(self.service.stop)

    def test_it_says_which_profile_is_in_use_and_its_firmware(self) -> None:
        info = self.service.read_info()
        self.assertEqual((info.firmware_version, info.profile_in_use), ("1.24", 2))

    def test_a_glance_at_another_profile_selects_nothing(self) -> None:
        self.service.select_profile(1)
        self.assertEqual(self.service.get_step_size(), 20)
        seen = self.service.glance(3)
        self.assertEqual((seen.step_size, seen.vibration), (40, None))
        self.assertEqual(self.service.profile, 1)
        self.assertEqual(self.service.get_step_size(), 20)
        self.assertEqual({payload[4] for payload in self.controller.sent}, {0x50})
        # Setting the rate needs two bytes the controller said, and those differ too.
        self.assertIsNotNone(seen.polling_rate)
        self.service.set_polling_rate(PollingRate.HZ_1000)
        sent = [p for p in self.controller.sent if p[4:6] == b"\x51\x11"]
        self.assertEqual([(p[6], tuple(p[8:10])) for p in sent], [(1, (2, 2))])

    def test_one_missed_answer_about_itself_is_asked_again(self) -> None:
        self.controller.silent_about_itself = 1
        self.assertEqual(self.service.read_info().profile_in_use, 2)
        self.controller.silent_about_itself = 9
        self.assertIsNone(self.service.read_info())

    def test_a_late_answer_is_not_taken_for_the_one_after_a_switch(self) -> None:
        now = [0.0]
        service = self.controller.service(clock=lambda: now[0])
        self.addCleanup(service.stop)
        self.controller.in_use = 3
        self.controller.info_lag = 1
        self.assertIsNone(service.read_info(quick=True))
        # The one from then and the next one agree. The last one is still to come.
        now[0] = INFO_ANSWER_MAY_COME_S - 1
        self.assertEqual(service.read_info(quick=True).profile_in_use, 3)
        now[0] = INFO_ANSWER_MAY_COME_S
        self.controller.in_use = 2  # START + D-Pad
        self.controller.refuses_to_switch = True
        # Also if another profile was picked to look at meanwhile.
        service.select_profile(1)
        result = service.use_profile(3)
        self.assertEqual((result.outcome, result.in_use), (WriteOutcome.VERIFY_FAILED, 2))
        # Much later nothing from back then can come, so one answer is enough again.
        self.controller.info_lag = 0
        now[0] += INFO_ANSWER_MAY_COME_S
        asked = len(self.controller.sent)
        self.assertEqual(service.read_info().profile_in_use, 2)
        self.assertEqual(len(self.controller.sent), asked + 1)

    def test_which_questions_can_still_be_answered(self) -> None:
        with patch.object(
            self.service, "_read_response", side_effect=ControllerNotAcceptingWritesError("stuck")
        ):
            with self.assertRaises(ControllerNotAcceptingWritesError):
                self.service.read_info()
        self.assertEqual(len(self.service._info_asked), 1)
        unplugged = SettingsService(enumerate_paths=lambda: [], sleep=lambda _seconds: None)
        self.assertIsNone(unplugged.read_info())
        self.assertEqual(unplugged._info_asked, [])

    def test_what_it_says_about_itself_is_not_a_changed_setting(self) -> None:
        self.service.read_info()
        self.service.get_step_size()
        self.controller.in_use = 0
        self.service.read_info()
        self.assertEqual(self.service.answers_changed, 0)
        self.controller.steps[0] = 77
        self.service.get_step_size()
        self.assertEqual(self.service.answers_changed, 1)

    def test_a_setting_is_read_from_and_written_to_the_selected_profile(self) -> None:
        for profile in range(CONTROLLER_PROFILES):
            with self.subTest(profile=profile):
                self.assertTrue(self.service.select_profile(profile))
                self.assertEqual(self.service.profile, profile)
                self.assertEqual(self.service.get_step_size(), (profile + 1) * 10)
                before = list(self.controller.steps)
                result = self.service.set_step_size_verified(200 + profile)
                self.assertEqual(result.outcome, WriteOutcome.OK)
                before[profile] = 200 + profile
                self.assertEqual(self.controller.steps, before)
                self.assertEqual(bytes.fromhex(result.payload_hex)[6], profile)

    def test_other_writes_and_a_full_read_stay_in_their_profile(self) -> None:
        self.service.select_profile(3)
        self.service.set_button_binding(
            ButtonSlot.A, ButtonMapping.controller_button(ControllerButtonTarget.B)
        )
        result = self.service.set_back_paddle_binding(
            MacroSlot.M1, BackPaddleBinding(ControllerButtonTarget.B)
        )
        for payload in result.payload_hex.split(";"):
            self.assertEqual(bytes.fromhex(payload)[6], 3)
        self.service.set_back_paddle_unbound(MacroSlot.M2)
        self.service.get_all_settings()
        self.assertGreater(len(self.controller.sent), 30)
        self.assertEqual({payload[6] for payload in self.controller.sent}, {3})

    def test_an_answer_about_another_profile_is_not_taken_for_this_one(self) -> None:
        self.service.select_profile(1)
        self.controller.wrong_profile_first = True
        self.assertEqual(self.service.get_step_size(), 20)

    def test_selecting_sends_nothing_and_forgets_what_was_read(self) -> None:
        self.service.get_button_binding(ButtonSlot.A)
        self.service.get_polling_rate()
        sent = len(self.controller.sent)
        self.service.select_profile(1)
        self.assertEqual(len(self.controller.sent), sent)
        self.assertIsNone(self.service.last_seen_button_binding(ButtonSlot.A))
        # The bytes sent along with the rate are this profile's own.
        self.service.set_polling_rate(PollingRate.HZ_1000)
        self.assertEqual(tuple(self.controller.sent[-1][8:10]), (2, 2))

    def test_missed_questions_do_not_hide_the_8_point_curves_for_good(self) -> None:
        def middle() -> int | None:
            curve = self.service.get_all_settings().sensitivity_left_8point
            return curve and curve[3].x

        self.service.select_profile(2)
        for then in ("another profile", "another read"):
            with self.subTest(then):
                self.controller.silent_about_curves = 2
                self.assertFalse(self.service.supports_8point_sensitivity())
                if then == "another profile":
                    self.service.select_profile(0)
                    self.assertIsNone(self.service.has_8point_sensitivity)
                    self.assertTrue(self.service.supports_8point_sensitivity())
                    self.assertEqual(middle(), 41)
                    # Once it has shown one, that is known in every profile.
                    self.service.select_profile(3)
                    self.assertIs(self.service.has_8point_sensitivity, True)
                    self.service.stop()
                else:
                    self.assertEqual(middle(), 44)

    def test_a_restore_point_asks_again_for_8_point_curves_it_missed(self) -> None:
        self.controller.silent_about_curves = 2
        self.assertIsNone(self.service.get_all_settings().sensitivity_left_8point)
        self.assertIs(self.service.has_8point_sensitivity, False)
        snapshot, _success, _errors = fresh_read(self.service)
        self.assertEqual(snapshot.sensitivity_left_8point[3].x, 41)
        self.assertIs(self.service.has_8point_sensitivity, True)

    def test_what_began_in_one_profile_does_not_go_on_in_another(self) -> None:
        admission = self.service.admit_write_operation()
        self.service.select_profile(1)
        self.assertFalse(self.service.session_admission_is_current(admission))
        sent = len(self.controller.sent)
        result = self.service.run_session_operation(
            admission, lambda: self.service.set_step_size(77)
        )
        self.assertNotIn(result.outcome, (WriteOutcome.OK, WriteOutcome.OK_WITH_RETRY))
        self.assertEqual(len(self.controller.sent), sent)

    def test_selecting_is_refused_in_the_middle_of_something(self) -> None:
        admission = self.service.admit_write_operation()
        self.assertFalse(
            self.service.run_session_operation(
                admission, lambda: self.service.select_profile(1)
            )
        )
        self.assertEqual(self.service.profile, 0)

    def test_selecting_the_same_one_ends_nothing(self) -> None:
        admission = self.service.admit_write_operation()
        self.assertTrue(self.service.select_profile(0))
        self.assertTrue(self.service.session_admission_is_current(admission))

    def test_there_are_only_four(self) -> None:
        for call in (self.service.select_profile, self.service.use_profile):
            for profile in (-1, 4):
                with self.subTest(call=call.__name__, profile=profile):
                    self.assertRaises(ValueError, call, profile)
            self.assertRaises(TypeError, call, True)
        self.assertEqual(self.controller.sent, [])

    def test_using_a_profile_asks_whether_it_did(self) -> None:
        self.service.select_profile(0)
        result = self.service.use_profile(3)
        self.assertEqual((result.outcome, result.in_use), (WriteOutcome.OK, 3))
        self.assertEqual(self.controller.in_use, 3)
        # Which one is being edited doesn't change.
        self.assertEqual(self.service.profile, 0)
        self.assertEqual(self.controller.steps, [10, 20, 30, 40])

    def test_using_a_profile_that_did_not_happen_or_is_not_known(self) -> None:
        self.controller.refuses_to_switch = True
        result = self.service.use_profile(3)
        self.assertEqual((result.outcome, result.in_use), (WriteOutcome.VERIFY_FAILED, 2))
        # It named the old one at first, and then nothing: it may have switched since.
        real, infos = self.service.read_info, [self.service.read_info(), None]
        with patch.object(
            self.service, "read_info", lambda: infos.pop(0) if infos else None
        ):
            result = self.service.use_profile(3)
        self.assertEqual((result.outcome, result.in_use), (WriteOutcome.OK, None))
        self.assertEqual(real().profile_in_use, 2)
        self.controller.refuses_to_switch = False
        self.controller.silent_about_itself = 99
        result = self.service.use_profile(1)
        self.assertEqual((result.outcome, result.in_use), (WriteOutcome.OK, None))


if __name__ == "__main__":
    unittest.main()
