"""Stick Check: from readings to figures."""

from __future__ import annotations

import math
import random
import unittest
from itertools import product

from zd_app.services.stick_check import measure
from zd_app.services.stick_check.measure import (
    measure_circle,
    measure_rest,
    measure_trigger,
)
from zd_app.services.stick_check.sampling import Sample

MS = 1_000_000
STEP_NS = 250_000  # 4,000 readings a second.


def at(values, *, start=0, side="left", step_ns=STEP_NS):
    """Readings at ``values`` (x, y in percent), evenly in time."""

    fields = (f"{side}_x", f"{side}_y")
    return [
        Sample(start + i * step_ns, **dict(zip(fields, (round(x * 327.67), round(y * 327.67)))))
        for i, (x, y) in enumerate(values)
    ]


def measure_releases(samples, side):
    """What these show if the stick reports in steps of 1/32,768, as the controller does."""

    first = samples[0].time_ns
    fine = [
        Sample(first - 1_000 * MS + i, **{f"{side}_x": 30_000 + i, f"{side}_y": i})
        for i in range(2)
    ]
    return measure.measure_releases(fine + samples, side)


def noisy(seconds, *, spread=0.0, center=(0.4, -0.2)):
    rng = random.Random(7)
    return [
        (rng.gauss(center[0], spread), rng.gauss(center[1], spread / 2))
        for _ in range(int(seconds * 1e9 / STEP_NS))
    ]


class RestTests(unittest.TestCase):
    def test_jitter_is_the_spread_on_the_worse_axis(self) -> None:
        rest = measure_rest(at(noisy(3, spread=0.1)), "left")
        self.assertAlmostEqual(rest.jitter, 0.1, delta=0.01)
        self.assertEqual((rest.spikes_per_second, rest.largest_spike, rest.hidden), (0, 0, False))

    def test_a_slow_drift_is_not_jitter(self) -> None:
        drift = [(1.5 * i / 12000, 0) for i in range(12000)]
        self.assertLess(measure_rest(at(drift), "left").jitter, 0.05)

    def test_a_short_jump_is_a_spike_and_not_jitter(self) -> None:
        values = noisy(4, spread=0.02)
        for start in (2000, 6000, 10000):
            for i in range(start, start + 4):  # 1 ms
                values[i] = (values[i][0] + 2.5, values[i][1])
        rest = measure_rest(at(values), "left")
        self.assertEqual(rest.spikes_per_second, 0.75)
        self.assertAlmostEqual(rest.largest_spike, 2.5, delta=0.1)
        self.assertLess(rest.jitter, 0.03)

    def test_a_spike_can_go_any_way_and_need_not_be_sudden(self) -> None:
        for name, shape in (
            ("diagonal", [(0.9, 0.9)] * 20),  # 1.27% away, for 5 ms.
            ("ramp", [(1.6 * (1 - abs(i - 16) / 16), 0) for i in range(33)]),  # 8 ms.
        ):
            with self.subTest(name):
                values = noisy(4, spread=0.02)
                for i, (x, y) in enumerate(shape, 8000):
                    values[i] = (values[i][0] + x, values[i][1] + y)
                rest = measure_rest(at(values), "left")
                self.assertEqual(rest.spikes_per_second, 0.25)
                self.assertAlmostEqual(
                    rest.largest_spike, max(math.hypot(*p) for p in shape), delta=0.1
                )

    def test_what_is_smaller_or_lasts_longer_is_not_a_spike(self) -> None:
        for size, readings in ((0.9, 20), (1.5, 60)):  # 60 is 15 ms.
            values = noisy(4, spread=0.01)
            for i in range(8000, 8000 + readings):
                values[i] = (values[i][0] + size, values[i][1])
            self.assertEqual(measure_rest(at(values), "left").spikes_per_second, 0)

    def test_a_small_jump_that_stays_is_never_a_spike(self) -> None:
        for where in range(8000, 8100, 7):
            values = [(1.5 if i >= where else 0, 0) for i in range(16000)]
            self.assertEqual(measure_rest(at(values), "left").spikes_per_second, 0, where)

    def test_a_slow_wander_is_not_at_rest(self) -> None:
        self.assertIsNone(measure_rest(at([(i / 4000, 0) for i in range(16000)]), "left"))

    def test_it_can_move_too_far_in_any_direction(self) -> None:
        for far, stayed in ((2.9, False), (2.0, True)):
            values = [(0, 0)] * 10000 + [(far, far)] * 10000
            with self.subTest(far=far):
                self.assertEqual(measure_rest(at(values), "left") is not None, stayed)

    def test_two_spikes_close_together_are_two(self) -> None:
        values = noisy(4, spread=0.01)
        for i in (8000, 8002):
            values[i] = (3, 0)
        self.assertEqual(measure_rest(at(values), "left").spikes_per_second, 0.5)

    def test_a_jump_that_stays_is_not_a_spike(self) -> None:
        values = [(0.4 if i < 6000 else 2.0, 0) for i in range(12000)]
        self.assertEqual(measure_rest(at(values), "left").spikes_per_second, 0)

    def test_a_pause_in_the_readings_hides_no_spike_and_makes_none(self) -> None:
        calm = noisy(2, spread=0.02)
        moved = [(x + 2, y) for x, y in noisy(2, spread=0.02)]
        samples = at(calm) + at(moved, start=2_500 * MS)
        self.assertEqual(measure_rest(samples, "left").spikes_per_second, 0)
        # Time without readings doesn't count: 2 spikes in 4 seconds, not in 9.
        calm[2000] = calm[5000] = (3, 0)
        samples = at(calm) + at(noisy(2, spread=0.02), start=7_000 * MS)
        self.assertEqual(measure_rest(samples, "left").spikes_per_second, 0.5)

    def test_it_says_when_the_deadzone_hides_it(self) -> None:
        self.assertTrue(measure_rest(at([(0, 0)] * 12000), "left").hidden)

    def test_a_touched_stick_gives_nothing(self) -> None:
        touched = [(5 if i > 6000 else 0, 0) for i in range(12000)]
        nudged = [(60 if 6000 < i < 6280 else 0, 0) for i in range(12000)]  # 70 ms.
        held = [(90, 0)] * 12000
        for values in (touched, nudged, held):
            self.assertIsNone(measure_rest(at(values), "left"))

    def test_a_hand_that_leaves_late_or_comes_back_early(self) -> None:
        def moved(far, start_ms, end_ms):
            return [
                (x + far * min(1, max(0, (i * STEP_NS / MS - start_ms) / (end_ms - start_ms))), y)
                for i, (x, y) in enumerate(noisy(3, spread=0.08))
            ]

        for name, values, measured in (
            ("picked up", moved(8, 2800, 3000), False),
            ("picked up at the last moment", moved(8, 2960, 3160), True),
            ("just let go", [(-x, y) for x, y in moved(8, 2960, 3160)][::-1], True),
            ("let go late", moved(8, 2800, 3000)[::-1], False),
        ):
            with self.subTest(name):
                rest = measure_rest(at(values), "left")
                self.assertEqual(rest is not None, measured)
                if rest:
                    self.assertAlmostEqual(rest.jitter, 0.08, delta=0.005)

    def test_a_quick_nudge_cannot_hide_and_a_small_hop_counts(self) -> None:
        for far, measured in ((5, False), (1, True)):
            values = noisy(3, spread=0.02)
            for i in range(6080, 6880):  # 200 ms out and back, inside one block.
                x, y = values[i]
                values[i] = (x + far * (1 - abs(i - 6480) / 400), y)
            with self.subTest(far=far):
                rest = measure_rest(at(values), "left")
                self.assertEqual(rest is not None, measured)
                if rest:  # Sticks also do that by themselves.
                    self.assertGreater(rest.jitter, 0.08)

    def test_a_short_nudge_is_noticed_wherever_it_falls_between_the_blocks(self) -> None:
        for step_ns, half_ms, later in product(
            (125_000, STEP_NS, 1_000_000), (50, 90), range(0, 25, 2)
        ):
            rng = random.Random(later)
            nudged = [
                (
                    rng.gauss(0, 0.08)
                    + 3.25 * max(0, 1 - abs(i * step_ns / MS - 1_600 - later) / half_ms),
                    rng.gauss(0, 0.08),
                )
                for i in range(3_000 * MS // step_ns)
            ]
            with self.subTest(step_ns=step_ns, half_ms=half_ms, later=later):
                self.assertIsNone(measure_rest(at(nudged, step_ns=step_ns), "left"))

    def test_a_stick_that_shakes_a_lot_by_itself_still_gets_a_figure(self) -> None:
        for step_ns in (STEP_NS, 1_000_000, 8_000_000):
            values = noisy(3 * step_ns / STEP_NS, spread=0.4)[: 5_000 * MS // step_ns]
            with self.subTest(step_ns=step_ns):
                rest = measure_rest(at(values, step_ns=step_ns), "left")
                self.assertAlmostEqual(rest.jitter, 0.4, delta=0.03)

    def test_a_move_at_the_very_end_does_not_lift_the_deadzone(self) -> None:
        values = [(0, 0)] * 12000
        for i in range(11800, 12000):  # 50 ms.
            values[i] = (2, 0)
        rest = measure_rest(at(values), "left")
        self.assertEqual((rest.jitter, rest.hidden), (0, True))
        values[6000] = (2, 0)
        self.assertFalse(measure_rest(at(values), "left").hidden)

    def test_too_few_readings_give_nothing(self) -> None:
        self.assertIsNone(measure_rest([], "left"))
        self.assertIsNone(measure_rest(at(noisy(0.5)), "left"))

    def test_each_side_has_its_own_readings(self) -> None:
        samples = at(noisy(3, spread=0.1), side="right")
        self.assertAlmostEqual(measure_rest(samples, "right").jitter, 0.1, delta=0.01)
        self.assertTrue(measure_rest(samples, "left").hidden)


def release(rest, *, hold=400):
    """Pushed out, and back to ``rest``."""

    back = [(90 - (90 - rest[0]) * i / 40, rest[1] * i / 40) for i in range(40)]
    return [(90, 0)] * hold + back + [rest] * 1600


class ReleaseTests(unittest.TestCase):
    def test_it_measures_from_the_true_center(self) -> None:
        values = release((3, 4)) + release((0, 1)) + release((0, 0)) + [(90, 0)]
        found = measure_releases(at(values), "left")
        self.assertEqual(found.count, 3)
        self.assertAlmostEqual(found.average_offset, 2.0, delta=0.02)
        self.assertAlmostEqual(found.farthest_offset, 5.0, delta=0.02)
        self.assertFalse(found.hidden)

    def test_a_slow_return_counts_from_where_it_ends(self) -> None:
        slow = [(20 - 18 * i / 1200, 0) for i in range(1200)]  # 0.3 s from 20% to 2%.
        values = ([(90, 0)] * 400 + slow + [(2, 0)] * 1600) * 3
        found = measure_releases(at(values), "left")
        self.assertAlmostEqual(found.farthest_offset, 2.0, delta=0.05)

    def test_a_creep_counts_from_where_it_ends(self) -> None:
        for percent_a_second in (3, 1.5):
            readings = int(5 / percent_a_second * 4000)
            creep = [(5 - 5 * i / readings, 0) for i in range(readings)]
            values = ([(90, 0)] * 400 + creep + [(0, 0)] * 1600) * 3
            with self.subTest(percent_a_second=percent_a_second):
                found = measure_releases(at(values), "left")
                self.assertLess(found.farthest_offset, 0.7)

    def test_a_stick_that_never_stops_creeping_has_not_settled(self) -> None:
        # Back to 20% in 0.1 s, then on toward the center until it's pushed out again.
        back = [(90 - 70 * i / 400, 0) for i in range(400)]
        for percent_a_second in (5, 3, 1.5):
            for per_reading in (0, 0.1):  # With and without jitter.
                rng = random.Random(5)
                creep = [
                    (20 - percent_a_second * i / 4000 + rng.gauss(0, per_reading), 0)
                    for i in range(12000)
                ]
                with self.subTest(percent_a_second=percent_a_second, jitter=per_reading):
                    values = ([(90, 0)] * 400 + back + creep) * 3
                    self.assertIsNone(measure_releases(at(values), "left"))

    def _creeps(self, where, *, readings=4000, more=1, seconds=3) -> list[Sample]:
        """Three times 1 s at 90%, then ``where`` after each time. ``more`` is how many
        times as many readings there are in the middle third of every 0.3 s."""

        samples, now = [], 0.0
        for push in range(3):
            start = push * (1 + seconds)
            while now < start + 1 + seconds:
                since = now - start - 1
                x = 90 if since < 0 else where(since)
                samples.append(Sample(round(now * 1e9), left_y=round(x * 327.67)))
                now += 1 / readings / (more if 0.1 <= now % 0.3 < 0.2 else 1)
        return samples

    def test_creeping_is_found_however_the_readings_come(self) -> None:
        for readings in (1000, 4000):
            # The steps are as the controller counts, up to 32,768.
            for percent_a_second, steps in ((1.6, (0, 64)), (2.44, (0, 64, 128))):
                for step in steps:
                    for more in (1, 2):
                        def where(since):
                            x = 20 - percent_a_second * since
                            return x if not step else x * 327.67 // step * step / 327.67

                        with self.subTest(
                            readings=readings, speed=percent_a_second, step=step, more=more
                        ):
                            samples = self._creeps(where, readings=readings, more=more)
                            self.assertIsNone(measure_releases(samples, "left"))

    def test_swinging_past_the_middle_first_does_not_matter(self) -> None:
        # Through the middle, then slowly out to 4%, where it stays.
        def where(since):
            return max(0, 20 - 200 * since) if since < 0.1 else min(4, 8 * (since - 0.1))

        found = measure_releases(self._creeps(where, seconds=2), "left")
        self.assertEqual(found.count, 3)
        self.assertAlmostEqual(found.average_offset, 4.0, delta=0.05)

    def test_a_thumb_back_on_the_stick_does_not_move_where_it_settled(self) -> None:
        values = (release((1, 0)) + [(2.5, 0)] * 1000) * 3
        self.assertEqual(measure_releases(at(values), "left").farthest_offset, 1.0)

    def test_two_stops_of_about_the_same_length_give_no_figure(self) -> None:
        # Nobody can say where it settled. The second stop ends with the recording, so
        # its last moment doesn't fill a block.
        ready = [(-90, 0)] * 800
        for first, second, farthest in (
            (1000, 500, 8.0), (715, 800, 2.0), (750, 800, 2.0), (800, 800, 2.0), (800, 750, 2.0),
            (500, 1000, 2.0),
        ):
            for late in range(0, 200, 30):  # However the blocks fall.
                last = (
                    self._move(4000, 0.04, -90, 8) + [(8, 0)] * (first * 4)
                    + self._move(4000, 0.02, 8, 2) + [(2, 0)] * (second * 4 + late)
                )
                found = measure_releases(at(release((2, 0)) * 3 + ready + last), "left")
                with self.subTest(first=first, second=second, late=late):
                    self.assertEqual(found.farthest_offset, farthest)
                    self.assertEqual(found.count, 3 if abs(first - second) < 90 else 4)

    def _move(self, readings, seconds, start, end):
        """From one place to another, starting and ending gently."""

        count = round(seconds * readings)
        return [
            (start + (end - start) * (1 - math.cos(math.pi * i / count)) / 2, 0)
            for i in range(count)
        ]

    def test_pushing_it_over_the_middle_does_not_undo_where_it_settled(self) -> None:
        for readings in (1000, 8000):
            for seconds in (0.2, 0.65, 1.0, 1.8):
                hold = readings * 6 // 10
                values = (
                    release((5, 0), hold=hold)[: hold + 40] + [(5, 0)] * hold
                    + self._move(readings, seconds, 5, -90) + [(-90, 0)] * hold
                    + [(-1, 0)] * hold + self._move(readings, 0.2, -1, 90)
                ) * 3
                with self.subTest(readings=readings, seconds=seconds):
                    found = measure_releases(at(values, step_ns=10**9 // readings), "left")
                    self.assertEqual((found.count, found.farthest_offset), (6, 5.0))
                    self.assertAlmostEqual(found.average_offset, 3.0, delta=0.02)

    def test_turning_around_slowly_is_not_settling_there(self) -> None:
        # In to the middle and out again, at the same speed, to 4%. There it stays.
        for readings in (1000, 8000):
            for percent_a_second in (1.5, 4, 9):
                for late in (0, 0.01, 0.025):
                    turn = 4 / percent_a_second
                    out = [
                        (min(4, percent_a_second * math.hypot(i / readings - turn - late, 0.02)), 0)
                        for i in range(round(readings * (2 * turn + 0.5)))
                    ]
                    values = ([(90, 0)] * (readings // 5) + out) * 3
                    with self.subTest(readings=readings, speed=percent_a_second, late=late):
                        found = measure_releases(at(values, step_ns=10**9 // readings), "left")
                        self.assertEqual(found.count, 3)
                        self.assertAlmostEqual(found.average_offset, 4.0, delta=0.6)

    def test_it_settled_where_it_stayed_longest(self) -> None:
        # Stuck at 10% for 0.4 s, and then it snaps to 3%. The last one is too short to count.
        for seconds, settled in ((0.8, 3.0), (0.5, 3.0), (0.2, 10.0)):
            values = release((10, 0)) + [(3, 0)] * round(seconds * 4000)
            with self.subTest(seconds=seconds):
                found = measure_releases(at(values * 3), "left")
                self.assertEqual((found.count, found.average_offset), (3, settled))

    def test_pushing_it_through_a_deadzone_does_not_undo_where_it_settled(self) -> None:
        # In the deadzone the stick reads 0, also while it moves.
        for readings in (1000, 8000):
            hold = readings * 65 // 100
            values = []
            for start, end in ((8, -90), (-2, 90)) * 4:
                values += [(start, 0)] * hold + self._move(readings, 0.6, start, end)
                values += [(end, 0)] * (readings // 5)
            values = [(90, 0)] * hold + [
                (math.copysign(max(0, abs(x) - 5) / 0.95, x), 0) for x, _ in values
            ]
            with self.subTest(readings=readings):
                found = measure_releases(at(values, step_ns=10**9 // readings), "left")
                self.assertEqual((found.count, found.farthest_offset), (8, 3.16))
                self.assertAlmostEqual(found.average_offset, 1.58, delta=0.01)
                self.assertFalse(found.hidden)

    def test_jitter_does_not_hide_that_it_turned_around(self) -> None:
        for polling in (250, 1000):
            rng = random.Random(7)
            values = []
            for _ in range(3):
                values += [(90, 0)] * (polling // 5) + [
                    (min(4, 4 * math.hypot(i / polling - 1, 0.02)), 0) for i in range(3 * polling)
                ]
            values = [(x + rng.gauss(0, 0.3), y + rng.gauss(0, 0.3)) for x, y in values]
            values = [value for value in values for _ in range(4000 // polling)]
            with self.subTest(polling=polling):
                found = measure_releases(at(values), "left")
                self.assertEqual(found.count, 3)
                self.assertAlmostEqual(found.average_offset, 4.0, delta=0.2)
                self.assertAlmostEqual(found.farthest_offset, 4.0, delta=0.2)

    def test_jitter_does_not_make_a_slow_creep_the_stop(self) -> None:
        # Released to 8%, 3% a second in to 2%, 0.6 s there, and slowly out again.
        for polling, measured in ((250, False), (1000, True)):
            creep = [(8 - 3 * i / polling, 0) for i in range(2 * polling)]
            one = (
                self._move(polling, 0.04, 90, 8) + creep + [(2, 0)] * round(0.6 * polling)
                + self._move(polling, 0.36, 2, -90) + [(-90, 0)] * polling
            )
            for seed in range(8):
                rng = random.Random(seed)
                values = [(90, 0)] * polling
                for push in range(3):
                    values += [(-x if push % 2 else x, 0) for x, _ in one]
                values = [(x + rng.gauss(0, 0.6), y + rng.gauss(0, 0.6)) for x, y in values]
                values = [value for value in values for _ in range(4000 // polling)]
                with self.subTest(polling=polling, seed=seed):
                    found = measure_releases(at(values), "left")
                    if measured:
                        self.assertIsNotNone(found)
                    if found:  # With few readings it may not know, but it's never wrong.
                        self.assertLess(found.farthest_offset, 3)

    def test_creeping_on_after_a_stop_does_not_undo_it(self) -> None:
        for percent_a_second in (1.5, 3, 5):
            on = [(4 + percent_a_second * i / 4000, 0) for i in range(1200)]
            values = ([(90, 0)] * 400 + [(4, 0)] * 1400 + on) * 3
            with self.subTest(percent_a_second=percent_a_second):
                found = measure_releases(at(values), "left")
                self.assertEqual((found.count, found.farthest_offset), (3, 4.0))

    def test_jitter_does_not_break_up_a_rest(self) -> None:
        # 0.8 s at 8%, and then slowly through a deadzone of 5%, where it reads 0.
        for seed in (14, 1, 2, 3):
            rng = random.Random(seed)
            one = (
                [(90, 0)] * 60 + self._move(250, 0.04, 90, 8) + [(8, 0)] * 200
                + self._move(250, 0.12, 8, 3) + [(3 - 6 * i / 100, 0) for i in range(100)]
                + self._move(250, 0.2, -3, -90)
            )
            values = []
            for push in range(6):
                for x, _ in one:
                    x, y = (-x if push % 2 else x) + rng.gauss(0, 0.4), rng.gauss(0, 0.4)
                    radius = math.hypot(x, y)
                    less = max(0, radius - 5) / 0.95 / radius
                    values += [(x * less, y * less)] * 16
            with self.subTest(seed=seed):
                found = measure_releases(at(values), "left")
                self.assertEqual((found.count, found.hidden), (6, False))
                self.assertAlmostEqual(found.average_offset, 3.16, delta=0.1)

    def test_a_rest_hidden_by_jitter_is_not_replaced_by_a_shorter_one(self) -> None:
        # A second at 8%, and then slowly through a deadzone of 5%, where it reads 0.
        # Here each reading has much of the one before in it, so it looks like creeping.
        found_it = 0
        for seed in (*range(1, 9), 16, 24, 37, 38):
            keeps = 0.75 if seed < 9 else 0.9
            adds = 0.4 * math.sqrt(1 - keeps**2)
            rng = random.Random(seed)
            u = v = 0.0
            values = []
            for push in range(6):
                stop = 8 if push == 2 else 2
                one = (
                    [(90, 0)] * 60 + self._move(250, 0.04, 90, stop) + [(stop, 0)] * 250
                    + self._move(250, 0.12, stop, 3) + [(3 - 6 * i / 100, 0) for i in range(100)]
                    + self._move(250, 0.2, -3, -90)
                )
                for x, _ in one:
                    u = keeps * u + rng.gauss(0, adds)
                    v = keeps * v + rng.gauss(0, adds)
                    x, y = (-x if push % 2 else x) + u, v
                    radius = math.hypot(x, y)
                    less = max(0, radius - 5) / 0.95 / radius
                    values += [(x * less, y * less)] * 16
            with self.subTest(seed=seed):
                found = measure_releases(at(values), "left")
                if found.count == 6:
                    self.assertAlmostEqual(found.farthest_offset, 3.16, delta=0.3)
                    found_it += 1
        self.assertGreater(found_it, 6)
        self.assertLess(found_it, 12)  # Or this shows nothing.

    def test_a_pause_in_the_readings_does_not_make_a_shorter_stop_the_longest(self) -> None:
        # A second at 3%, with a pause halfway, and then 0.6 s where it reads 0.
        for pause_ms in (0, 30, 60, 200, 700):
            one = (
                [(90, 0)] * 2000 + self._move(4000, 0.04, 90, 3) + [(3, 0)] * 4000
                + self._move(4000, 0.05, 3, 0) + [(0, 0)] * 2400 + self._move(4000, 0.2, 0, -90)
            )
            first = 2000 + 160 + 1920
            samples = [
                sample for i, sample in enumerate(at(one * 4))
                if not first <= i % len(one) < first + pause_ms * 4
            ]
            with self.subTest(pause_ms=pause_ms):
                found = measure_releases(samples, "left")
                if pause_ms:
                    self.assertIsNone(found)
                else:
                    self.assertEqual((found.count, found.average_offset), (4, 3.0))

    def _third_of_five(self, *, pause_ms, rest, then):
        """Five releases that rest at 2%. The third goes on to ``then``, and has a pause at rest."""

        values, paused = [], range(0)
        for push in range(5):
            one = [(90, 0)] * 800 + self._move(4000, 0.04, 90, 2) + [(2, 0)] * (rest * 4)
            if push == 2:
                start = len(values) + 960 + rest * 2
                paused = range(start, start + pause_ms * 4)
                one += then
            one += self._move(4000, 0.2, one[-1][0], -90)
            values += [(-x if push % 2 else x, 0) for x, _ in one]
        return [sample for i, sample in enumerate(at(values)) if i not in paused]

    def test_a_short_pause_does_not_turn_a_later_stop_into_where_it_rested(self) -> None:
        # Held on the other side for nearly as long, or a little away from there for less.
        for where, ms in ((-12, 850), (1, 600)):
            then = self._move(4000, 0.1, 2, where) + [(where, 0)] * (ms * 4)
            for pause_ms, count in ((0, 5), (30, 4)):
                with self.subTest(where=where, pause_ms=pause_ms):
                    found = measure_releases(
                        self._third_of_five(pause_ms=pause_ms, rest=1030, then=then), "left"
                    )
                    self.assertEqual(
                        (found.count, found.average_offset, found.farthest_offset), (count, 2.0, 2.0)
                    )

    def test_a_release_that_does_not_count_needs_a_new_push_too(self) -> None:
        # Nudged to 34% and back to 10%. That's no push, so 10% isn't where it went after one.
        nudge = self._move(4000, 0.1, 2, 34) + self._move(4000, 0.1, 34, 10) + [(10, 0)] * 2200
        creeps = [(8 - i / 800, 0) for i in range(4800)]  # 5% a second, so it never settles.
        for pause_ms, count in ((0, 5), (30, 4), (120, 4)):
            with self.subTest(pause_ms=pause_ms):
                found = measure_releases(
                    self._third_of_five(pause_ms=pause_ms, rest=1000, then=nudge), "left"
                )
                self.assertEqual((found.count, found.farthest_offset), (count, 2.0))
        # The pause takes most of the time it rested.
        for start in (-400, 100):
            values = release((2, 0)) * 3 + [(90, 0)] * 800
            first = len(values) + start
            samples = at(values + [(2, 0)] * 4000 + nudge)
            with self.subTest(start=start):
                found = measure_releases(samples[:first] + samples[first + 4000:], "left")
                self.assertEqual((found.count, found.farthest_offset), (3, 2.0))
        # It ends before the stick is seen near the middle, or after it was nudged.
        back = self._move(4000, 0.05, 90, -30) + self._move(4000, 0.05, -30, 10)
        for then, skipped in (
            (back + [(10, 0)] * 2200, range(20, 180)),
            ([(2, 0)] * 4000 + nudge, range(-200, 4300)),
        ):
            values = release((2, 0)) * 3 + [(90, 0)] * 800
            gone = {len(values) + i for i in skipped}
            samples = [s for i, s in enumerate(at(values + then)) if i not in gone]
            with self.subTest(skipped=skipped):
                radius = abs(samples[min(gone)].left_x / 327.67)
                self.assertTrue(25 < radius < 50, radius)
                found = measure_releases(samples, "left")
                self.assertEqual((found.count, found.farthest_offset), (3, 2.0))
        values = release((2, 0)) * 3 + [(90, 0)] * 800 + creeps + nudge[400:]
        found = measure_releases(at(values), "left")
        self.assertEqual((found.count, found.farthest_offset), (3, 2.0))

    def test_a_quick_pass_through_the_middle_is_still_the_same_push(self) -> None:
        one = (
            [(90, 0)] * 800 + self._move(4000, 0.05, 90, -30) + self._move(4000, 0.1, -30, 2)
            + [(2, 0)] * 2400
        )
        self.assertEqual(measure_releases(at(one * 4), "left").count, 4)

    def test_a_long_pause_leaves_out_only_that_release(self) -> None:
        one = release((1, 0), hold=1200) + [(1, 0)] * 1200
        out = next(i for i, (x, _) in enumerate(one) if x < 25) * STEP_NS
        whole = at(one * 5)
        length = len(one) * STEP_NS
        for start, count in (
            (length + out + 100 * MS, 4),  # While it rests.
            (length + out - 10 * MS, 4),  # From before it was let go.
            (2 * length - 60 * MS, 4),  # Until after the next push.
            (length + 50 * MS, 5),  # While it's held out.
        ):
            with self.subTest(start=start / MS):
                samples = [s for s in whole if not start <= s.time_ns < start + 120 * MS]
                self.assertEqual(measure_releases(samples, "left").count, count)

    def test_coarse_steps_do_not_hide_that_it_creeps_on(self) -> None:
        # Both ways at once, so each step goes further. 256 is the coarsest there is.
        for step in (128, 256):
            for percent_a_second in (1.5, 2, 3):
                one = (
                    [90] * 500 + [x for x, _ in self._move(1000, 0.04, 90, 8)]
                    + [8 - percent_a_second * i / 1000 for i in range(2500)]
                    + [x for x, _ in self._move(1000, 0.2, 0, -90)]
                )
                samples = []
                for i, x in enumerate([-x if push % 2 else x for push in range(3) for x in one]):
                    place = round(x * 327.67 / math.sqrt(2) / step) * step
                    samples.append(Sample(i * MS, place, place))
                with self.subTest(step=step, percent_a_second=percent_a_second):
                    self.assertIsNone(measure.measure_releases(samples, "left"))

    def test_a_coarse_step_does_not_hide_a_longer_rest(self) -> None:
        # It rests while it creeps in a little, and then a thumb holds it for less long.
        # One step on the way looks faster than it may creep.
        rest = [(3.27 - 0.75 * i / 1000, 0) for i in range(1350)]
        one = (
            [(90, 0)] * 200 + self._move(1000, 0.04, 90, 3.27) + rest
            + self._move(1000, 0.1, 2.26, 9.94) + [(9.94, 0)] * 1100
            + self._move(1000, 0.05, 9.94, 0)
        )
        for step, counts in ((1, 4), (256, None)):
            rng = random.Random(1)
            samples = [
                Sample(
                    i * MS,
                    *(
                        round((x / math.sqrt(2) + rng.gauss(0, 0.08)) * 327.67 / step) * step
                        for _ in range(2)
                    ),
                )
                for i, (x, _) in enumerate(one * 4)
            ]
            with self.subTest(step=step):
                found = measure.measure_releases(samples, "left")
                self.assertEqual(found and found.count, counts)
                if found:
                    self.assertLess(found.farthest_offset, 3.5)

    def test_a_stick_with_coarse_steps_has_to_rest_longer(self) -> None:
        for seconds, counts in ((0.6, None), (1.2, 3)):
            one = self._move(1000, 0.1, 90, 4) + [(4, 0)] * round(seconds * 1000)
            samples = [
                Sample(i * MS, round(x * 327.67 / 256) * 256, round(x * 327.67 / 512) * 256)
                for i, (x, _) in enumerate(([(90, 0)] * 500 + one) * 3)
            ]
            with self.subTest(seconds=seconds):
                found = measure.measure_releases(samples, "left")
                self.assertEqual(found and found.count, counts)

    def test_it_can_wander_only_so_far_in_one_place(self) -> None:
        # So slow that it counts as still. In to 4% and out again, 1% a second. It's in one
        # place for as long as it's within 0.6% of the middle, so up to 5.2%.
        for readings in (1000, 4000):
            there = [(4 + abs(i / readings - 1.5), 0) for i in range(3 * readings)]
            values = ([(90, 0)] * readings + there) * 3
            with self.subTest(readings=readings):
                found = measure_releases(at(values, step_ns=10**9 // readings), "left")
                self.assertAlmostEqual(found.average_offset, 4.6, delta=0.06)

    def test_slowing_down_around_a_short_stop_does_not_make_it_longer(self) -> None:
        for readings in (1000, 8000):
            for seconds, counts in ((0.2, None), (0.26, None), (0.4, 5)):
                one = (
                    self._move(readings, 0.04, 90, 5) + [(5, 0)] * round(seconds * readings)
                    + self._move(readings, 0.2, 5, -90) + [(-90, 0)] * (readings // 5)
                )
                values = [(-x if push % 2 else x, 0) for push in range(5) for x, _ in one]
                values = [(90, 0)] * (readings // 5) + values
                with self.subTest(readings=readings, seconds=seconds):
                    found = measure_releases(at(values, step_ns=10**9 // readings), "left")
                    self.assertEqual(found and found.count, counts)

    def test_a_stop_of_less_than_0_3_seconds_does_not_count(self) -> None:
        for readings in (1000, 8000):
            for seconds, counts in ((0.26, None), (0.29, None), (0.37, 3)):
                values = ([(90, 0)] * readings + [(4, 0)] * round(seconds * readings)) * 3
                with self.subTest(readings=readings, seconds=seconds):
                    found = measure_releases(at(values, step_ns=10**9 // readings), "left")
                    self.assertEqual(found and found.count, counts)

    def test_a_push_during_a_pause_in_the_readings_does_not_move_it(self) -> None:
        one = at(release((1, 0)))
        two = at([(4, 0)] * 1600, start=one[-1].time_ns + 50_000_000)
        three = at(release((1, 0)) * 3, start=two[-1].time_ns + STEP_NS)
        found = measure_releases(one + two + three, "left")
        self.assertEqual((found.count, found.farthest_offset), (3, 1.0))

    def test_moving_on_a_little_is_still_the_same_place(self) -> None:
        values = (release((1, 0)) + [(1.4, 0)] * 1600) * 3
        self.assertAlmostEqual(measure_releases(at(values), "left").farthest_offset, 1.2, delta=0.21)

    def test_it_did_not_settle_while_it_kept_moving(self) -> None:
        moving = [(10 * math.sin(i / 300), 0) for i in range(4000)]
        self.assertIsNone(measure_releases(at(([(90, 0)] * 400 + moving) * 3), "left"))

    def test_going_round_the_middle_is_not_settling_there(self) -> None:
        for per_second in (1000, 4000, 8000):
            for radius, counts in ((10, False), (2, False), (1, True)):
                turn = per_second // 20
                round_it = [
                    (radius * math.sin(2 * math.pi * i / turn),
                     radius * math.cos(2 * math.pi * i / turn))
                    for i in range(per_second * 6 // 5)
                ]
                values = ([(90, 0)] * (per_second // 10) + round_it) * 3
                with self.subTest(per_second=per_second, radius=radius):
                    found = measure_releases(
                        at(values, step_ns=1_000_000_000 // per_second), "left"
                    )
                    self.assertEqual(found is not None, counts)

    def test_jumping_around_a_place_is_not_settling_there(self) -> None:
        # 10 ms at each. It's in the middle on average, and never close to it.
        places = [(1.3, 0), (-1.3, 0), (0, 1.3), (0, -1.3), (1.3, 0)]
        jumps = [places[i // 40 % 5] for i in range(4000)]
        self.assertIsNone(measure_releases(at(([(90, 0)] * 400 + jumps) * 3), "left"))
        # Now it's in the middle for 4 of every 10 of them.
        places = [(0, 0), (1.3, 0), (0, 1.3), (0, 0), (-1.3, 0), (0, -1.3), (0, 0), (1.3, 0), (0, 0), (-1.3, 0)]
        jumps = [places[i // 40 % 10] for i in range(4000)]
        self.assertIsNone(measure_releases(at(([(90, 0)] * 400 + jumps) * 3), "left"))

    def test_a_wobble_around_one_place_is_not_settling_there(self) -> None:
        # It's the same on average in both halves of any such stretch.
        wobble = [(1.4 * math.sin(2 * math.pi * i / 600), 0) for i in range(4000)]
        self.assertIsNone(measure_releases(at(([(90, 0)] * 400 + wobble) * 3), "left"))

    def test_a_worn_stick_with_spikes_still_settles(self) -> None:
        rng = random.Random(3)
        values = [
            (x + rng.gauss(0, 0.6) + 9 * (x < 50 and i % 200 < 32), y + rng.gauss(0, 0.6))
            for i, (x, y) in enumerate(release((3, 4)) * 3)
        ]
        self.assertAlmostEqual(
            measure_releases(at(values), "left").average_offset, 5.0, delta=0.3
        )

    def test_readings_with_pauses_do_not_show_that_it_settled(self) -> None:
        def samples(keep):
            return [s for s in at(release((1, 0)) * 3) if s.time_ns % (50 * MS) in keep or s.left_x > 20000]

        self.assertIsNotNone(measure_releases(samples(range(50 * MS)), "left"))
        self.assertIsNone(measure_releases(samples(range(15 * MS)), "left"))  # 35 ms pauses.
        self.assertIsNone(measure_releases(samples(range(0, 50 * MS, 20 * MS)), "left"))

    def test_a_few_readings_do_not_show_that_it_settled(self) -> None:
        out = at([(90, 0)] * 400)
        samples = []
        for push in range(3):
            start = push * 3_000 * MS
            samples += [Sample(s.time_ns + start, s.left_x) for s in out]
            samples += at([(4, 0)] * 4, start=start + 200 * MS, step_ns=300 * MS)
        self.assertIsNone(measure_releases(samples, "left"))
        for readings, counts in ((150, None), (250, 3)):  # A second, without a pause.
            values = ([(90, 0)] * 100 + [(4, 0)] * 400) * 3
            with self.subTest(readings=readings):
                found = measure_releases(at(values, step_ns=10**9 // readings), "left")
                self.assertEqual(found and found.count, counts)

    def test_the_last_release_counts_without_another_push(self) -> None:
        self.assertEqual(measure_releases(at(release((1, 0)) * 3), "left").count, 3)

    def test_two_are_not_enough(self) -> None:
        self.assertIsNone(measure_releases(at(release((1, 0)) * 2), "left"))

    def test_passing_the_middle_is_not_a_release(self) -> None:
        across = [(90 - i, 0) for i in range(181)]
        values = release((1, 0)) * 3 + [(90, 0)] * 100 + across
        self.assertEqual(measure_releases(at(values), "left").count, 3)

    def test_a_small_push_does_not_count(self) -> None:
        small = [(30, 0)] * 400 + [(6, 0)] * 1600
        found = measure_releases(at(release((1, 0)) * 3 + small), "left")
        self.assertEqual((found.count, found.farthest_offset), (3, 1.0))

    def test_it_says_when_the_deadzone_hides_it(self) -> None:
        self.assertTrue(measure_releases(at(release((0, 0)) * 3), "left").hidden)
        # It averages out at zero, but it isn't.
        shaking = release((0, 0))[:440] + [(0.2, 0), (0, 0), (-0.2, 0)] * 530
        found = measure_releases(at(shaking * 3), "left")
        self.assertEqual((found.farthest_offset, found.hidden), (0.0, False))

    def test_the_next_push_does_not_undo_that_the_deadzone_hides_it(self) -> None:
        # It rests at 2%, and everything up to 5% reads 0.
        for readings in (1000, 8000):
            for hundredths in range(32, 70, 2):
                one = (
                    self._move(readings, 0.04, 90, 2) + [(2, 0)] * (hundredths * readings // 100)
                    + self._move(readings, 0.2, 2, -90) + [(-90, 0)] * (readings // 5)
                )
                values = [(90, 0)] * (readings // 5) + [
                    (math.copysign(max(0, abs(x) - 5) / 0.95, -x if push % 2 else x), 0)
                    for push in range(4) for x, _ in one
                ]
                with self.subTest(readings=readings, hundredths=hundredths):
                    found = measure_releases(at(values, step_ns=10**9 // readings), "left")
                    self.assertEqual((found.farthest_offset, found.hidden), (0.0, True))
        slowly = release((0, 0))[:440] + [(0, 0)] * 2600 + [(i / 500, 0) for i in range(2000)]
        found = measure_releases(at(slowly * 3), "left")
        self.assertEqual((found.farthest_offset, found.hidden), (0.0, True))


def circle(radius, *, until=1.0):
    return [
        (radius(a) * math.cos(a), radius(a) * math.sin(a))
        for a in (2 * math.pi * i / 2000 for i in range(int(2000 * until)))
    ]


class CircleTests(unittest.TestCase):
    def test_a_true_circle_has_no_error(self) -> None:
        found = measure_circle(at(circle(lambda _a: 99.9)), "left")
        self.assertAlmostEqual(found.average_error, 0.1, delta=0.05)
        self.assertAlmostEqual(found.shortest_reach, 99.9, delta=0.05)
        self.assertEqual(len(found.outline), 72)

    def test_it_finds_where_it_falls_short_and_goes_over(self) -> None:
        found = measure_circle(at(circle(lambda a: 90 if math.cos(a) > 0 else 100)), "left")
        self.assertAlmostEqual(found.average_error, 5, delta=0.3)
        self.assertAlmostEqual(found.shortest_reach, 90, delta=0.2)
        self.assertAlmostEqual(found.outline[0], 0.9, delta=0.002)
        self.assertAlmostEqual(found.outline[36], 1.0, delta=0.002)

    def test_directions_it_did_not_reach_stay_open(self) -> None:
        sector = lambda a: 60 if a < math.radians(35) else 100
        found = measure_circle(at(circle(sector)), "left")
        self.assertEqual(found.outline[:8], (None,) * 7 + (1.0,))
        self.assertEqual((found.missing, found.shortest_reach), (7, 100.0))

    def test_most_of_the_way_around_is_not_enough(self) -> None:
        self.assertIsNone(measure_circle(at(circle(lambda _a: 100, until=0.85)), "left"))

    def test_a_small_circle_is_not_the_edge(self) -> None:
        self.assertIsNone(measure_circle(at(circle(lambda _a: 60)), "left"))


class TriggerTests(unittest.TestCase):
    def test_its_range(self) -> None:
        samples = [Sample(i, left_trigger=v, right_trigger=3) for i, v in enumerate((2, 255, 40))]
        found = measure_trigger(samples, "left")
        self.assertEqual((found.lowest, found.highest), (0.8, 100.0))
        self.assertIsNone(measure_trigger(samples, "right"))
        self.assertIsNone(measure_trigger([], "left"))


if __name__ == "__main__":
    unittest.main()
