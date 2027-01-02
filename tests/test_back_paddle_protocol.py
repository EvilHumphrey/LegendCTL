"""The messages for the extra buttons (M1-M4, LM, RM, LK, RK), sent and read."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_controller_profiles import FakeController
from zd_app.services import settings_service
from zd_app.services.settings_service import (
    BACK_PADDLE_DEFAULT_DURATION_MS,
    BACK_PADDLE_EVENT_INDEX_TERMINATOR,
    BACK_PADDLE_UNBOUND_FLAG,
    CATEGORY_BACK_PADDLE_BINDING,
    CATEGORY_BACK_PADDLE_MODE,
    HID_FEATURE_REPORT_SIZE,
    MAGIC_WRITE_PREFIX,
    PADDLE_MAX_STEPS,
    BackPaddleBinding,
    ControllerButtonTarget,
    FrontAction,
    MacroSlot,
    PaddleMacro,
    PaddleStep,
    WriteOutcome,
    build_back_paddle_binding_payloads,
)

MACRO = BackPaddleBinding(
    None,
    macro=PaddleMacro(
        (PaddleStep(0x0F, 300, 600), PaddleStep(0x04, 20, 10, keyboard=True)), loop=True
    ),
)


class WhatIsSentTests(unittest.TestCase):
    def test_one_button(self) -> None:
        for slot in MacroSlot:
            for target in (*ControllerButtonTarget, *FrontAction):
                with self.subTest(slot=slot, target=target):
                    binding, end, mode = build_back_paddle_binding_payloads(
                        slot, BackPaddleBinding(target)
                    )
                    self.assertEqual(len(binding), HID_FEATURE_REPORT_SIZE)
                    self.assertEqual(binding[1:5], MAGIC_WRITE_PREFIX)
                    self.assertEqual(binding[5], CATEGORY_BACK_PADDLE_BINDING)
                    self.assertEqual(tuple(binding[7:10]), (0, slot.value, 0))
                    self.assertEqual(binding[10], target.value)
                    self.assertEqual(binding[12], BACK_PADDLE_DEFAULT_DURATION_MS)
                    # Starting over right when it ends keeps the button pressed.
                    self.assertEqual(binding[14], BACK_PADDLE_DEFAULT_DURATION_MS)
                    self.assertEqual((binding[48], binding[49]), (slot.value, target.value))
                    self.assertEqual(binding[57], BACK_PADDLE_DEFAULT_DURATION_MS)
                    self.assertEqual((end[8], end[48]), (slot.value, slot.value))
                    self.assertEqual(end[9], BACK_PADDLE_EVENT_INDEX_TERMINATOR)
                    self.assertEqual(end[45], BACK_PADDLE_EVENT_INDEX_TERMINATOR)
                    self.assertEqual(mode[5], CATEGORY_BACK_PADDLE_MODE)
                    self.assertEqual(tuple(mode[7:10]), (slot.value, 0, 0))

    def test_nothing(self) -> None:
        for slot in MacroSlot:
            with self.subTest(slot=slot):
                payload, mode = build_back_paddle_binding_payloads(slot, BackPaddleBinding(None))
                self.assertEqual(payload[5], CATEGORY_BACK_PADDLE_BINDING)
                self.assertEqual((payload[8], payload[9]), (slot.value, 0))
                self.assertEqual(payload[15], BACK_PADDLE_UNBOUND_FLAG)
                self.assertEqual((payload[10], payload[48], payload[49]), (0, slot.value, 0))
                self.assertEqual((mode[5], mode[7]), (CATEGORY_BACK_PADDLE_MODE, slot.value))

    def test_times_longer_than_a_byte(self) -> None:
        binding, _end, _mode = build_back_paddle_binding_payloads(
            MacroSlot.LK, BackPaddleBinding(ControllerButtonTarget.B, press_ms=300, gap_ms=1000)
        )
        self.assertEqual(int.from_bytes(binding[11:13], "big"), 300)
        # The controller counts until the next press from the start of this one.
        self.assertEqual(int.from_bytes(binding[13:15], "big"), 1300)

    def test_a_macro_goes_out_step_by_step(self) -> None:
        first, second, mode = build_back_paddle_binding_payloads(MacroSlot.RK, MACRO)
        self.assertEqual(
            tuple(first[7:17]), (0, MacroSlot.RK.value, 0, 0x0F, 1, 44, 2, 88, 0, 2)
        )
        self.assertEqual(
            tuple(second[7:17]), (1, MacroSlot.RK.value, 1, 0x04, 0, 20, 0, 10, 1, 2)
        )
        self.assertEqual(tuple(mode[7:10]), (MacroSlot.RK.value, 0, 1))

    def test_what_cannot_be_sent(self) -> None:
        step = PaddleStep(0x0F, 10, 10)
        for binding in (
            None,
            ControllerButtonTarget.A,
            BackPaddleBinding("A"),
            BackPaddleBinding(ControllerButtonTarget.A, press_ms=-1),
            BackPaddleBinding(ControllerButtonTarget.A, press_ms=60000, gap_ms=6000),
            BackPaddleBinding(ControllerButtonTarget.A, macro=MACRO.macro),
            BackPaddleBinding(None, macro=PaddleMacro(())),
            BackPaddleBinding(None, macro=PaddleMacro((step,) * (PADDLE_MAX_STEPS + 1))),
            BackPaddleBinding(None, macro=PaddleMacro((PaddleStep(0, 10, 10), step))),
        ):
            with self.subTest(binding=binding):
                with self.assertRaises((NotImplementedError, ValueError, TypeError)):
                    build_back_paddle_binding_payloads(MacroSlot.M1, binding)


class ReadingThemBackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.controller = FakeController()
        self.service = self.controller.service()
        self.addCleanup(self.service.stop)

    def test_what_was_sent_is_read_back(self) -> None:
        longest = BackPaddleBinding(
            None, macro=PaddleMacro((PaddleStep(0x10, 5, 9),) * PADDLE_MAX_STEPS, click=True)
        )
        for binding in (
            BackPaddleBinding(ControllerButtonTarget.A),
            BackPaddleBinding(ControllerButtonTarget.RS, press_ms=300, gap_ms=29000),
            BackPaddleBinding(FrontAction.CHANGE_LIGHTS),
            MACRO,
            longest,
            BackPaddleBinding(None),
        ):
            with self.subTest(binding=binding):
                result = self.service.set_back_paddle_binding(MacroSlot.LM, binding)
                self.assertEqual(result.outcome, WriteOutcome.OK)
                self.assertEqual(self.service.get_back_paddle_binding(MacroSlot.LM), binding)
        # The others, and the other profiles, still do nothing.
        self.assertEqual(
            self.service.get_back_paddle_binding(MacroSlot.RM), BackPaddleBinding(None)
        )
        self.service.set_back_paddle_binding(MacroSlot.LM, MACRO)
        self.service.select_profile(2)
        self.assertEqual(
            self.service.get_back_paddle_binding(MacroSlot.LM), BackPaddleBinding(None)
        )

    def test_one_step_that_is_not_a_plain_button_is_a_macro(self) -> None:
        for step, how in (
            (PaddleStep(0x04, 10, 10, keyboard=True), {}),  # A key
            (PaddleStep(0x0F, 10, 10), {"loop": True}),
            (PaddleStep(0x0F, 10, 10), {"click": True}),
            (PaddleStep(0x77, 10, 10), {}),  # Nobody knows that button.
            (PaddleStep(0x0F, 10, 4), {}),  # Starts over before it's let go.
        ):
            with self.subTest(step=step, how=how):
                binding = BackPaddleBinding.from_steps((step,), **how)
                self.assertEqual(binding.macro, PaddleMacro((step,), **how))
                self.service.set_back_paddle_binding(MacroSlot.M1, binding)
                self.assertEqual(self.service.get_back_paddle_binding(MacroSlot.M1), binding)

    def test_never_a_part_of_it(self) -> None:
        self.service.set_back_paddle_binding(MacroSlot.M1, MACRO)
        steps = self.controller.extra[0][MacroSlot.M1.value]
        with self.subTest("more than there is room for"):
            with patch.dict(steps, {n: steps[0] for n in range(PADDLE_MAX_STEPS + 1)}):
                self.assertIsNone(self.service.get_back_paddle_binding(MacroSlot.M1))
        for name, category, part in (
            ("second step", CATEGORY_BACK_PADDLE_BINDING, 1),
            ("how it starts", CATEGORY_BACK_PADDLE_MODE, 0),
        ):
            with self.subTest(name):
                self.controller.silent = {(category, part)}
                with self.assertRaises(TimeoutError):
                    self.service.get_back_paddle_binding(MacroSlot.M1)
                self.controller.silent = set()
        self.assertEqual(self.service.get_back_paddle_binding(MacroSlot.M1), MACRO)

    def test_it_remembers_what_one_was_last_read_as(self) -> None:
        plain = BackPaddleBinding(ControllerButtonTarget.A)
        seen = lambda: self.service.last_seen_back_paddle_binding(MacroSlot.M1)  # noqa: E731
        self.service.set_back_paddle_binding(MacroSlot.M1, MACRO)
        self.assertIsNone(seen())
        self.service.get_back_paddle_binding(MacroSlot.M1)
        self.assertEqual(seen(), MACRO)
        self.service.set_back_paddle_binding(MacroSlot.M2, plain)
        self.assertEqual(seen(), MACRO)

        for arrives, left in (((), MACRO), ((0,), None), ((0, 1, 2), None)):
            with self.subTest(arrives=arrives):
                self.service.set_back_paddle_binding(MacroSlot.M1, MACRO)
                self.service.get_back_paddle_binding(MacroSlot.M1)
                result = SimpleNamespace(
                    ok=False, unknown=False, err=5, bytes_written=0, retried=False
                )
                sent = []

                def some(*args, **kwargs):
                    sent.append(args)
                    if len(sent) - 1 in arrives:
                        return real(*args, **kwargs)
                    return result

                real = self.service._write_payload_with_retry
                with patch.object(self.service, "_write_payload_with_retry", some):
                    self.service.set_back_paddle_binding(MacroSlot.M1, plain)
                self.assertEqual(seen(), left)
        self.service.get_back_paddle_binding(MacroSlot.M1)
        self.assertIsNotNone(seen())
        self.service.select_profile(2)
        self.assertIsNone(seen())

    def test_a_read_that_a_write_overlapped_is_not_remembered(self) -> None:
        self.service.set_back_paddle_binding(MacroSlot.M1, MACRO)
        real, wrote = self.service._read_about_paddle, []

        def read(*args):
            answer = real(*args)
            if not wrote:
                wrote.append(True)
                self.service.set_back_paddle_binding(MacroSlot.M1, MACRO)
            return answer

        with patch.object(self.service, "_read_about_paddle", read):
            self.assertEqual(self.service.get_back_paddle_binding(MacroSlot.M1), MACRO)
        self.assertIsNone(self.service.last_seen_back_paddle_binding(MacroSlot.M1))

    def test_an_unclear_answer_is_not_nothing(self) -> None:
        real = self.controller._answer

        def unclear(*args):
            answer = bytearray(real(*args))
            answer[14] = 7
            return bytes(answer)

        with patch.object(self.controller, "_answer", unclear):
            self.assertIsNone(self.service.get_back_paddle_binding(MacroSlot.M1))

    def test_an_answer_about_another_step_is_not_taken_for_this_one(self) -> None:
        self.service.set_back_paddle_binding(MacroSlot.M1, MACRO)
        real = self.controller._answer

        def late(category, profile, selector, part=0):
            if category == CATEGORY_BACK_PADDLE_BINDING and part == 1:
                self.controller.answers.append(real(category, profile, selector, 0))
            return real(category, profile, selector, part)

        with patch.object(self.controller, "_answer", late):
            self.assertEqual(self.service.get_back_paddle_binding(MacroSlot.M1), MACRO)

    def test_a_missed_answer_is_asked_for_again(self) -> None:
        self.service.set_back_paddle_binding(MacroSlot.M1, MACRO)
        real, missed = self.controller.read, []

        def read(*args):
            answer = real(*args)
            if not missed:
                missed.append(answer)
                raise settings_service.SettingsServiceError("spoiled")
            return answer

        self.service._read_file = read
        self.assertEqual(self.service.get_back_paddle_binding(MacroSlot.M1), MACRO)

    def test_all_settings_have_only_those_that_were_read(self) -> None:
        self.service.set_back_paddle_binding(MacroSlot.M1, MACRO)
        self.controller.silent = {(CATEGORY_BACK_PADDLE_MODE, 0)}
        read = self.service.get_all_settings().back_paddle_bindings
        self.assertEqual(
            read, {slot: BackPaddleBinding(None) for slot in MacroSlot if slot is not MacroSlot.M1}
        )


if __name__ == "__main__":
    unittest.main()
