"""Changes that haven't been applied yet."""

from __future__ import annotations

import unittest
from dataclasses import replace

from tests.r2_shell_test_helpers import empty_snapshot
from zd_app.services.settings_service import (
    ButtonMapping,
    ButtonSlot,
    ControllerButtonTarget,
    PollingRate,
    StickDeadzones,
    TriggerMode,
    TriggerSettings,
)
from zd_app.ui.curves import PRESETS, PRESETS_8POINT
from zd_app.ui.draft import Change, Draft

_A_IS_B = ButtonMapping.controller_button(ControllerButtonTarget.B)
_A = Change("button_bindings", ButtonSlot.A)


class DraftTests(unittest.TestCase):
    def setUp(self) -> None:
        a = ButtonMapping.controller_button(ControllerButtonTarget.A)
        self.read = empty_snapshot(
            step_size=73,
            deadzones=StickDeadzones(0, 0, 4, 4),
            button_bindings={ButtonSlot.A: a},
        )
        self.draft = Draft(self.read)

    def send(self, snapshot) -> None:
        self.draft.sending(snapshot)
        self.draft.sent(snapshot)

    def test_only_what_was_changed_is_sent(self) -> None:
        self.assertEqual(self.draft.to_send(), empty_snapshot())
        self.draft.put("button_bindings", _A_IS_B, ButtonSlot.A)
        self.draft.put("step_size", 1)
        self.assertEqual(self.draft.changes(), [_A, Change("step_size")])
        self.assertEqual(
            self.draft.to_send(),
            empty_snapshot(step_size=1, button_bindings={ButtonSlot.A: _A_IS_B}),
        )
        self.assertEqual(
            self.draft.whole(),
            replace(self.read, step_size=1, button_bindings={ButtonSlot.A: _A_IS_B}),
        )
        # What was read stays as it was.
        self.assertEqual(self.draft.was("step_size"), 73)
        self.assertNotEqual(self.read.button_bindings[ButtonSlot.A], _A_IS_B)

    def test_setting_it_back_is_no_change(self) -> None:
        self.draft.put("step_size", 1)
        self.draft.put("step_size", 73)
        self.assertEqual(self.draft.changes(), [])

    def test_discarding(self) -> None:
        self.draft.put("step_size", 1)
        self.draft.discard()
        self.assertEqual((self.draft.get("step_size"), self.draft.changes()), (73, []))

    def test_what_was_not_read_cannot_be_changed(self) -> None:
        self.draft.put("button_bindings", _A_IS_B, ButtonSlot.X)
        draft = Draft(empty_snapshot())
        draft.put("step_size", 1)
        self.assertEqual((self.draft.changes(), draft.changes()), ([], []))
        self.assertIsNone(draft.get("step_size"))

    def test_edits_outlive_another_read(self) -> None:
        self.draft.put("step_size", 1)
        self.draft.put("button_bindings", _A_IS_B, ButtonSlot.A)
        self.draft.read_again(replace(self.read, step_size=90, deadzones=None))
        self.assertEqual((self.draft.was("step_size"), self.draft.get("step_size")), (90, 1))
        self.assertIsNone(self.draft.get("deadzones"))
        # The controller has it by now.
        self.draft.read_again(replace(self.read, step_size=1))
        self.assertEqual(self.draft.changes(), [_A])

    def test_only_the_edited_part_goes_on_top_of_what_it_is_now(self) -> None:
        self.draft.put("deadzones", StickDeadzones(5, 0, 4, 4))
        self.draft.read_again(replace(self.read, deadzones=StickDeadzones(0, 0, 9, 9)))
        self.assertEqual(self.draft.to_send().deadzones, StickDeadzones(5, 0, 9, 9))

    def test_a_trigger_never_ends_before_it_starts(self) -> None:
        was = TriggerSettings(0, 100, TriggerMode.LONG)
        draft = Draft(empty_snapshot(trigger_left=was))
        draft.put("trigger_left", replace(was, range_min=60))
        now = empty_snapshot(trigger_left=replace(was, range_max=50))
        # Keeping the edit takes the new end back, so that isn't sent unasked.
        self.assertEqual(draft.clashes(now), [Change("trigger_left")])
        draft.read_again(now)
        self.assertEqual(draft.get("trigger_left"), replace(was, range_min=60))

    def test_setting_it_back_while_it_is_sent_is_a_change_from_what_was_sent(self) -> None:
        new = StickDeadzones(5, 0, 4, 4)
        self.draft.put("step_size", 1)
        self.draft.put("deadzones", new)
        self.send(self.draft.to_send())
        self.draft.put("step_size", 73)
        self.draft.put("deadzones", StickDeadzones(0, 0, 4, 4))
        self.draft.read_again(replace(self.read, step_size=1, deadzones=new))
        self.assertEqual((self.draft.get("step_size"), self.draft.was("step_size")), (73, 1))
        self.assertEqual(self.draft.get("deadzones"), StickDeadzones(0, 0, 4, 4))
        self.assertEqual(len(self.draft.changes()), 2)
        # If it wasn't kept after all, there's nothing to change back.
        self.send(self.draft.to_send())
        self.draft.read_again(self.read)
        self.assertEqual(self.draft.changes(), [])

    def test_another_part_edited_while_one_is_sent_loses_neither(self) -> None:
        self.draft.put("deadzones", StickDeadzones(5, 0, 4, 4))
        self.send(self.draft.to_send())
        self.draft.put("deadzones", StickDeadzones(5, 0, 6, 4))
        self.draft.read_again(self.read)  # The first one didn't get through.
        self.assertEqual(self.draft.get("deadzones"), StickDeadzones(5, 0, 6, 4))

    def test_what_is_set_while_something_else_is_sent_is_a_change(self) -> None:
        # An import sends its own values, whatever is on the page.
        sent = empty_snapshot(
            step_size=90,
            deadzones=StickDeadzones(7, 8, 9, 9),
            button_bindings={ButtonSlot.A: _A_IS_B},
        )
        self.draft.put("deadzones", StickDeadzones(5, 0, 4, 4))
        self.send(sent)
        for step in (80, 73):
            self.draft.put("step_size", step)
        self.draft.put("deadzones", StickDeadzones(0, 0, 4, 4))
        self.draft.put("button_bindings", self.draft.was(*_A), ButtonSlot.A)  # Nothing new.
        self.draft.read_again(sent, wrote=True)
        self.assertEqual(self.draft.changes(), [Change("deadzones"), Change("step_size")])
        self.assertEqual(self.draft.get("step_size"), 73)
        # Only the part that was set back. The others are what was sent.
        self.assertEqual(self.draft.get("deadzones"), StickDeadzones(0, 8, 9, 9))
        self.draft.put("step_size", 90)
        self.assertEqual(self.draft.changes(), [Change("deadzones")])

    def test_it_stays_a_change_if_it_is_sent_twice_before_a_read(self) -> None:
        new, back = StickDeadzones(5, 0, 4, 4), StickDeadzones(0, 0, 4, 4)
        self.draft.put("deadzones", new)
        sent = self.draft.to_send()
        self.send(sent)
        self.draft.put("deadzones", back)
        self.send(sent)
        self.draft.read_again(replace(self.read, deadzones=new), wrote=True)
        self.assertEqual(self.draft.get("deadzones"), back)

    def test_a_part_that_was_set_back_can_clash_after_a_missed_read(self) -> None:
        self.draft.put("deadzones", StickDeadzones(5, 0, 4, 4))
        self.send(self.draft.to_send())
        self.draft.put("deadzones", StickDeadzones(0, 0, 6, 4))
        self.draft.read_again(replace(self.read, deadzones=None), wrote=True)
        for now, clashes in (
            (StickDeadzones(5, 0, 4, 4), False),  # What was sent
            (StickDeadzones(9, 0, 4, 4), True),
            (StickDeadzones(5, 9, 4, 4), False),  # Another part
        ):
            with self.subTest(now):
                found = self.draft.clashes(replace(self.read, deadzones=now))
                self.assertEqual(found, [Change("deadzones")] if clashes else [])

    def test_the_other_parts_stay_current_after_a_read_that_missed_them(self) -> None:
        self.draft.put("deadzones", StickDeadzones(5, 0, 4, 4))
        # Something else was sent, maybe to another profile, and this wasn't read then.
        self.draft.read_again(replace(self.read, deadzones=None), wrote=True)
        now = replace(self.read, deadzones=StickDeadzones(0, 7, 4, 4))
        self.assertEqual(self.draft.clashes(now), [])
        self.assertEqual(
            self.draft.clashes(replace(now, deadzones=StickDeadzones(3, 0, 4, 4))),
            [Change("deadzones")],
        )
        self.draft.read_again(now)
        self.assertEqual(self.draft.get("deadzones"), StickDeadzones(5, 7, 4, 4))

    def test_what_was_sent_but_not_read_is_no_change_by_something_else(self) -> None:
        self.draft.put("step_size", 1)
        self.send(self.draft.to_send())
        self.draft.read_again(replace(self.read, step_size=None), wrote=True)
        self.draft.put("step_size", 2)
        self.assertEqual(self.draft.clashes(replace(self.read, step_size=1)), [])
        self.assertEqual(
            self.draft.clashes(replace(self.read, step_size=9)), [Change("step_size")]
        )

    def test_what_was_not_sent_after_all_can_clash(self) -> None:
        self.draft.put("step_size", 1)
        self.draft.sending(empty_snapshot(step_size=90))
        self.assertEqual(
            self.draft.clashes(replace(self.read, step_size=90)), [Change("step_size")]
        )
        self.draft.sent(empty_snapshot(step_size=90))
        self.assertEqual(self.draft.clashes(replace(self.read, step_size=90)), [])

    def test_an_edit_outlives_a_read_that_missed_its_setting(self) -> None:
        self.draft.put("step_size", 1)
        self.draft.put("button_bindings", _A_IS_B, ButtonSlot.A)
        self.draft.read_again(replace(self.read, step_size=None, button_bindings={}))
        self.assertEqual(self.draft.changes(), [_A, Change("step_size")])
        self.assertEqual(self.draft.was("step_size"), 73)

    def test_after_a_write_nothing_old_is_kept_below_an_edit(self) -> None:
        self.draft.put("deadzones", StickDeadzones(5, 0, 4, 4))
        self.draft.put("button_bindings", _A_IS_B, ButtonSlot.A)
        self.draft.read_again(empty_snapshot(), wrote=True)
        self.assertEqual((self.draft.was("deadzones"), self.draft.was(*_A)), (None, None))
        self.assertEqual(self.draft.get("deadzones"), StickDeadzones(5, 0, 4, 4))
        # It can still be changed, and what it has isn't called a change by something else.
        self.draft.put("deadzones", StickDeadzones(6, 0, 4, 4))
        self.draft.put("deadzones", StickDeadzones(5, 0, 4, 4))
        self.assertEqual(self.draft.clashes(self.read), [])
        self.draft.read_again(empty_snapshot())
        self.assertEqual(len(self.draft.changes()), 2)
        self.draft.read_again(replace(self.read, button_bindings={ButtonSlot.A: _A_IS_B}))
        self.assertEqual(self.draft.changes(), [Change("deadzones")])
        self.assertEqual(self.draft.was("deadzones"), StickDeadzones(0, 0, 4, 4))

    def test_an_edit_clashes_with_a_change_to_the_same_thing(self) -> None:
        self.draft.put("step_size", 1)
        self.draft.put("deadzones", StickDeadzones(5, 0, 4, 4))
        for read, clashes in (
            (self.read, []),
            (empty_snapshot(), []),
            (replace(self.read, step_size=1), []),  # It's what the edit wants.
            (replace(self.read, step_size=90), ["step_size"]),
            (replace(self.read, deadzones=StickDeadzones(0, 0, 9, 9)), []),  # Other parts.
            (replace(self.read, deadzones=StickDeadzones(7, 0, 4, 4)), ["deadzones"]),
        ):
            with self.subTest(read=read):
                self.assertEqual([c.field for c in self.draft.clashes(read)], clashes)

    def test_only_some_edits_can_be_sent(self) -> None:
        self.draft.put("step_size", 1)
        clicked = self.draft.edits()
        self.draft.put("deadzones", StickDeadzones(5, 0, 4, 4))
        self.assertEqual(self.draft.to_send(clicked), empty_snapshot(step_size=1))

    def test_what_is_said_about_the_edits_goes_with_them(self) -> None:
        def gone_after(what) -> None:
            self.draft.put("step_size", 1)
            self.draft.about = ("Check LM.",)
            self.draft.read_again(self.read)
            self.assertEqual(self.draft.about, ("Check LM.",))
            what()
            self.draft.put("step_size", 2)
            self.assertEqual(self.draft.about, ())

        gone_after(self.draft.discard)
        gone_after(lambda: self.draft.put("step_size", 73))
        gone_after(lambda: self.draft.read_again(replace(self.read, step_size=1)))

    def test_what_a_later_look_missed_stays(self) -> None:
        self.draft.put("step_size", 1)
        self.draft.update(empty_snapshot(deadzones=StickDeadzones(9, 9, 9, 9)))
        self.assertEqual(self.draft.read, replace(self.read, deadzones=StickDeadzones(9, 9, 9, 9)))
        self.assertEqual(self.draft.changes(), [Change("step_size")])

    def test_taking_a_saved_profile(self) -> None:
        b = ButtonMapping.controller_button(ControllerButtonTarget.B)
        left = self.draft.take(
            empty_snapshot(
                step_size=5, polling_rate=PollingRate.HZ_1000,
                button_bindings={ButtonSlot.A: b, ButtonSlot.X: b},
            )
        )
        # Only what the controller gave can be changed, and nothing else is touched.
        self.assertEqual(
            self.draft.to_send(), empty_snapshot(step_size=5, button_bindings={ButtonSlot.A: b})
        )
        self.assertEqual(left, ["polling_rate", "button_bindings[X]"])

    def test_taking_one_leaves_edits_to_what_is_not_in_it(self) -> None:
        b, x = (
            ButtonMapping.controller_button(ControllerButtonTarget[name]) for name in "BX"
        )
        curve, other = PRESETS_8POINT["Smooth"], PRESETS_8POINT["Aggressive"]
        linear = PRESETS_8POINT["Linear"]
        draft = Draft(replace(
            self.read, button_bindings=dict.fromkeys(ButtonSlot, b),
            sensitivity_left_8point=linear, sensitivity_right_8point=linear,
        ))
        deadzones = StickDeadzones(9, 9, 9, 9)
        draft.put("step_size", 9)
        draft.put("deadzones", deadzones)
        draft.put("button_bindings", x, ButtonSlot.A)
        draft.put("button_bindings", x, ButtonSlot.B)
        draft.put("sensitivity_left_8point", curve)
        draft.put("sensitivity_right_8point", curve)
        # The same as on the controller is also something it says.
        left = draft.take(empty_snapshot(
            step_size=draft.was("step_size"), button_bindings={ButtonSlot.A: b},
            sensitivity_left_8point=other, sensitivity_right=PRESETS["Default"],
        ))
        self.assertEqual(left, ["sensitivity_right"])
        self.assertEqual(draft.to_send(), empty_snapshot(
            deadzones=deadzones, button_bindings={ButtonSlot.B: x}, sensitivity_left_8point=other,
        ))

    def test_two_saved_profiles_never_mix(self) -> None:
        deadzones, other = StickDeadzones(9, 9, 9, 9), StickDeadzones(8, 9, 9, 9)
        first = empty_snapshot(step_size=9, deadzones=deadzones)
        nothing = empty_snapshot()
        self.draft.take(first)
        self.draft.take(nothing)
        self.assertEqual(self.draft.to_send(), nothing)
        # Nor after a read, which puts the edits on top of something else.
        self.draft.take(first)
        self.draft.read_again(replace(self.read, deadzones=StickDeadzones(7, 7, 7, 7)))
        self.draft.take(nothing)
        self.assertEqual(self.draft.to_send(), nothing)
        # Picking what it already is changes nothing.
        self.draft.take(first)
        self.draft.put("step_size", 9)
        self.draft.take(nothing)
        self.assertEqual(self.draft.to_send(), nothing)
        # What the user changed since then is the user's.
        self.draft.take(first)
        self.draft.put("deadzones", other)
        self.draft.take(nothing)
        self.assertEqual(self.draft.to_send(), empty_snapshot(deadzones=other))
        self.draft.discard()
        self.draft.put("step_size", 9)
        self.draft.take(nothing)
        self.assertEqual(self.draft.to_send(), empty_snapshot(step_size=9))

    def test_a_macro_on_a_front_button_is_left_out_and_a_key_is_not(self) -> None:
        # LegendCTL can't send those macros. On an extra button it can.
        macro, key = ButtonMapping(0x03, 0x00, 0x01), ButtonMapping(0x02, 0x00, 0x04)
        for one, left, changed in ((macro, ["button_bindings[A]"], []), (key, [], [Change("button_bindings", ButtonSlot.A)])):
            with self.subTest(one):
                self.assertEqual(
                    self.draft.take(empty_snapshot(button_bindings={ButtonSlot.A: one})), left
                )
                self.assertEqual(self.draft.changes(), changed)

    def test_a_saved_curve_only_goes_to_a_controller_with_that_kind(self) -> None:
        three, eight = PRESETS["Delayed"], PRESETS_8POINT["Smooth"]
        straight, straight_8 = PRESETS["Default"], PRESETS_8POINT["Linear"]
        newer = empty_snapshot(sensitivity_left=straight, sensitivity_left_8point=straight_8)
        older = empty_snapshot(sensitivity_left=straight)
        only_three = empty_snapshot(sensitivity_left=three)
        only_eight = empty_snapshot(sensitivity_left_8point=eight)
        both = replace(only_three, sensitivity_left_8point=eight)
        for read, saved, sent, left in (
            (newer, both, only_eight, []),
            (older, both, only_three, []),
            (newer, only_three, empty_snapshot(), ["sensitivity_left"]),
            (older, only_eight, empty_snapshot(), ["sensitivity_left_8point"]),
            # A file can have any number of points under either name.
            (older, empty_snapshot(sensitivity_left=eight), empty_snapshot(), ["sensitivity_left"]),
            (older, empty_snapshot(sensitivity_left=()), empty_snapshot(), ["sensitivity_left"]),
        ):
            with self.subTest(read=read, saved=saved):
                draft = Draft(read)
                self.assertEqual(draft.take(saved), left)
                self.assertEqual(draft.to_send(), sent)

    def test_the_rough_copy_of_an_edited_curve_is_not_saved(self) -> None:
        read = empty_snapshot(
            sensitivity_left=PRESETS["Default"], sensitivity_left_8point=PRESETS_8POINT["Linear"]
        )
        draft = Draft(read)
        self.assertEqual(draft.whole(), read)
        draft.put("sensitivity_left_8point", PRESETS_8POINT["Smooth"])
        self.assertEqual(
            draft.whole(), empty_snapshot(sensitivity_left_8point=PRESETS_8POINT["Smooth"])
        )


if __name__ == "__main__":
    unittest.main()
