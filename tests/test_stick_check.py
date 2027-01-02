"""Stick Check: the steps, the readings and what gets saved."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import unittest.mock
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from zd_app.services.module_passport import ModulePassportService
from zd_app.services.stick_check import check as check_module
from zd_app.services.stick_check.check import STEPS, Phase, StickCheck
from zd_app.services.stick_check.sampling import (
    Sample,
    SampleCollector,
    XInputPads,
)
from zd_app.storage.module_passport_models import ModulePassport
from zd_app.storage.stick_check_models import (
    CheckSettings,
    Circle,
    Releases,
    Rest,
    StickRecord,
    Trigger,
)

SETTINGS = CheckSettings(polling_hz=8000, step_size=1, center_deadzone=0, outer_deadzone=4)
RECORD = StickRecord(
    measured_at_utc="2027-01-01T12:00:00Z",
    rest=Rest(0.1, 0.5, 1.2, False),
    releases=Releases(8, 0.8, 3.0, False),
    circle=Circle(2.9, 95.0, 101.0, (None, *[1.0] * 71)),
    trigger=Trigger(0.0, 100.0),
    settings=SETTINGS,
)


class _Pads:
    """Controllers that do what the test says."""

    available = True

    def __init__(self, *slots: int) -> None:
        self.slots = slots
        self.sample = Sample(0)
        self.down: set[int] = set()

    def connected(self):
        return self.slots

    def pressed(self, slot):
        return slot in self.down

    def reader(self, _slot):
        return lambda: self.sample


class _Collector:
    """Hands over whatever the pad says at ``stop``, without a thread."""

    def __init__(self, read) -> None:
        self._read = read
        self.stopped = False

    def start(self) -> None:
        pass

    @property
    def latest(self):
        return self._read()

    def stop(self):
        self.stopped = True
        return [self._read()]


class StickCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.pads = _Pads(0)
        self.now = 100.0
        self.found = {"rest": Rest(0.1, 0, 0, False), "releases": Releases(5, 1, 2, False),
                      "circle": Circle(1, 99, 101, (1.0,) * 72), "trigger": Trigger(0, 100)}
        self.missing: set[tuple[str, str]] = set()
        self.asked: list[tuple] = []
        original = check_module.STEPS, check_module.SampleCollector
        check_module.SampleCollector = _Collector
        check_module.STEPS = tuple(
            replace(step, measure=self._measure(step.part)) for step in STEPS
        )
        self.addCleanup(
            lambda: (
                setattr(check_module, "STEPS", original[0]),
                setattr(check_module, "SampleCollector", original[1]),
            )
        )
        self.check = StickCheck(
            self.pads, clock=lambda: self.now,
            utc_now=lambda: datetime(2027, 1, 1, 12, tzinfo=timezone.utc),
        )

    def _measure(self, part):
        def measure(samples, side):
            self.asked.append((part, side, len(samples)))
            return None if (part, side) in self.missing else self.found[part]
        return measure

    def _tick(self, seconds=0.0):
        self.now += seconds
        self.check.tick()

    def _do(self):
        """Carry out the step that's up."""

        step = self.check.current
        self.check.begin()
        if step.part == "rest":
            self._tick(check_module.HANDS_OFF_S)
        else:
            self.pads.sample = Sample(1, left_x=30000, right_x=30000, left_trigger=99)
            self._tick()
        self.assertIs(self.check.phase, Phase.RECORDING)
        self._tick(step.seconds)
        self.check._measuring.join(5)
        self._tick()

    def test_it_goes_through_every_step(self) -> None:
        self.check.start()
        for i, step in enumerate(STEPS):
            self.assertIs(self.check.phase, Phase.READY)
            self.assertEqual((self.check.step, self.check.current.key), (i, step.key))
            self._do()
            self.assertTrue(self.check.finished(i))
        self.assertIs(self.check.phase, Phase.DONE)
        self.assertEqual(
            [(part, side) for part, side, _n in self.asked],
            [("rest", "left"), ("rest", "right"), ("releases", "left"), ("releases", "right"),
             ("circle", "left"), ("circle", "right"), ("trigger", "left"), ("trigger", "right")],
        )
        for side in ("left", "right"):
            record = self.check.record(side)
            self.assertEqual(record.measured_at_utc, "2027-01-01T12:00:00Z")
            self.assertEqual(
                (record.rest, record.releases, record.circle, record.trigger),
                tuple(self.found.values()),
            )

    def test_a_step_waits_for_the_first_movement(self) -> None:
        self.check.start()
        self.check.skip()
        self.check.begin()
        self._tick(5)
        self.assertIs(self.check.phase, Phase.WAITING)
        self.assertEqual(self.check.progress, 0)
        self.pads.sample = Sample(7, left_x=30000)
        self._tick()
        self._tick(6)
        self.assertEqual(self.check.progress, 0.5)

    def test_it_stops_waiting_after_a_while(self) -> None:
        self.check.start()
        self.check.skip()
        self.check.begin()
        self._tick(check_module.WAIT_S + 1)
        self.assertIs(self.check.phase, Phase.READY)
        self.assertFalse(self.check.sampling)

    def test_a_circle_waits_for_its_own_stick(self) -> None:
        self.check.start()
        self.check.skip()
        self.check.skip()
        self.check.begin()
        self.pads.sample = Sample(1, right_x=30000)
        self._tick(1)
        self.assertIs(self.check.phase, Phase.WAITING)

    def test_readings_from_before_the_movement_are_left_out(self) -> None:
        self.check.start()
        self.check.skip()
        self.check.begin()
        self.pads.sample = Sample(50, left_x=30000)
        self._tick()
        self.pads.sample = Sample(49)
        self._tick(20)
        self.check._measuring.join(5)
        self.assertEqual(self.asked[-1], ("releases", "right", 0))

    def test_a_step_without_an_answer_comes_up_again(self) -> None:
        self.found["rest"] = None
        self.check.start()
        self._do()
        self.assertEqual((self.check.phase, self.check.step), (Phase.READY, 0))
        self.assertTrue(self.check.missed)
        self.check.skip()
        self.assertFalse(self.check.missed)
        self.assertTrue(self.check.skipped(0))
        self.assertIsNone(self.check.record("left").rest)

    def test_measuring_that_fails_comes_up_again(self) -> None:
        self.found.pop("rest")
        self.check.start()
        with self.assertLogs(check_module.logger, "ERROR"):
            self._do()
        self.assertTrue(self.check.missed)

    def test_doing_a_step_over_replaces_only_that_one(self) -> None:
        self.check.start()
        for _ in STEPS:
            self._do()
        self.found["circle"] = Circle(9, 90, 110, (1.0,) * 72)
        self.check.again(2)
        self.assertEqual(self.check.record("left").circle.average_error, 1)
        self._do()
        self.assertIs(self.check.phase, Phase.DONE)
        self.assertEqual(self.check.record("left").circle.average_error, 9)
        self.assertEqual(self.check.record("right").circle.average_error, 1)

    def test_a_step_that_worked_for_one_side_comes_up_for_the_other(self) -> None:
        self.check.start()
        self.missing = {("rest", "right")}
        self._do()
        self.assertEqual((self.check.phase, self.check.step), (Phase.READY, 0))
        self.assertEqual(self.check.missed, ("right",))
        self.missing = {("rest", "left"), ("rest", "right")}
        self._do()
        self.assertEqual(self.check.missed, ("right",))
        self.missing = {("rest", "left")}
        self._do()
        self.assertEqual((self.check.step, self.check.missed), (1, ()))
        self.assertEqual(self.check.measured, 2)  # One of the three gave nothing.
        # The next step starts afresh.
        self.missing = {("releases", "left"), ("releases", "right")}
        self._do()
        self.assertEqual(self.check.missed, ("left", "right"))
        self.check.skip()
        self.assertIsNotNone(self.check.record("left").rest)
        self.assertIsNotNone(self.check.record("right").rest)

    def test_trying_again_for_one_side_keeps_what_the_other_gave(self) -> None:
        self.check.start()
        for _ in STEPS[:4]:
            self._do()
        self.found["trigger"], self.missing = Trigger(0.0, 100.0), {("trigger", "right")}
        self._do()
        self.found["trigger"], self.missing = Trigger(0.0, 30.0), set()
        self._do()
        self.assertEqual(self.check.record("left").trigger, Trigger(0.0, 100.0))
        self.assertEqual(self.check.record("right").trigger, Trigger(0.0, 30.0))
        # Doing the whole step over is for both.
        self.check.again(4)
        self._do()
        self.assertEqual(self.check.record("left").trigger, Trigger(0.0, 30.0))

    def test_a_step_done_over_for_one_side_leaves_the_other_as_it_was(self) -> None:
        for done_before in (False, True):
            with self.subTest(done_before=done_before):
                self.missing = set()
                self.check._utc_now = lambda: datetime(2027, 1, 1, 12, tzinfo=timezone.utc)
                self.check.start()
                for _ in STEPS[:4]:
                    self._do()
                self._do() if done_before else self.check.skip()
                left, right = self.check.record("left"), self.check.record("right")
                self.check._utc_now = lambda: datetime(2027, 1, 1, 12, 5, tzinfo=timezone.utc)
                self.found["trigger"] = Trigger(1.0, 99.0)
                self.missing = {("trigger", "right")}
                self.check.again(4)
                self._do()
                self.assertEqual(self.check.missed, ("right",))
                self.check.skip()
                self.assertIs(self.check.phase, Phase.DONE)
                self.assertTrue(self.check.finished(4))
                self.assertEqual(self.check.record("right"), right)
                self.assertEqual(
                    self.check.record("left"),
                    replace(left, measured_at_utc="2027-01-01T12:05:00Z",
                            trigger=self.found["trigger"]),
                )

    def test_with_two_controllers_a_button_says_which(self) -> None:
        self.pads.slots = (0, 2)
        self.check.start()
        self._tick()
        self.assertIs(self.check.phase, Phase.CHOOSE)
        self.pads.down = {2}
        self._tick()
        self.assertEqual((self.check.phase, self.check.slot), (Phase.READY, 2))
        self.assertFalse(self.check.only_controller)

    def test_a_controller_picked_elsewhere_is_used(self) -> None:
        self.pads.slots = (0, 2)
        self.check.start(2)
        self.assertEqual((self.check.phase, self.check.slot), (Phase.READY, 2))
        self.assertFalse(self.check.only_controller)
        self.check.start(3)
        self.assertIs(self.check.phase, Phase.NO_CONTROLLER)

    def test_without_a_controller_or_xinput_it_says_so(self) -> None:
        self.pads.slots = ()
        self.check.start()
        self.assertIs(self.check.phase, Phase.NO_CONTROLLER)
        self.pads.available = False
        self.check.start()
        self.assertIs(self.check.phase, Phase.NO_XINPUT)

    def test_unplugging_drops_an_unfinished_check(self) -> None:
        # The next one in that slot can be another controller.
        for when in ("ready", "waiting", "recording"):
            with self.subTest(when):
                self.pads.sample = Sample(0)
                self.check.start()
                self._do()
                if when != "ready":
                    self.check.begin()
                    self.pads.sample = Sample(1, left_x=30000)
                    if when == "recording":
                        self._tick()
                self.pads.sample = Sample(2, connected=False)
                self._tick(1)
                self.assertIs(self.check.phase, Phase.LOST)
                self.assertFalse(self.check.sampling)
                self.assertTrue(self.check.record("left").empty)

    def test_unplugging_after_it_is_complete_keeps_the_figures(self) -> None:
        for over_again in (False, True):
            with self.subTest(over_again=over_again):
                self.pads.sample = Sample(0)
                self.check.start()
                for _ in STEPS:
                    self._do()
                if over_again:
                    self.check.again(0)
                    self.check.begin()
                self.pads.sample = Sample(2, connected=False)
                self._tick(1)
                self.assertIs(self.check.phase, Phase.DONE)
                self.assertFalse(self.check.sampling)
                self.assertIsNotNone(self.check.record("left").rest)
                self.check.again(0)
                self.assertIs(self.check.phase, Phase.DONE)

    def test_cancel_stops_reading(self) -> None:
        self.check.start()
        self.check.begin()
        collector = self.check._collector
        self.check.cancel()
        self.assertTrue(collector.stopped)
        self.assertIs(self.check.phase, Phase.READY)

    def test_unplugging_counts_however_the_step_ends(self) -> None:
        # Pulled out and back in between two frames: only the last reading tells.
        for how in ("cancel", "skip"):
            with self.subTest(how):
                self.pads.sample = Sample(0)
                self.check.start()
                self._do()
                self.check.begin()
                self.pads.sample = Sample(2, connected=False)
                getattr(self.check, how)()
                self.assertIs(self.check.phase, Phase.LOST)
                self.assertTrue(self.check.record("left").empty)

    def test_the_last_reading_of_a_step_can_say_it_was_unplugged(self) -> None:
        self.check.start()
        self.check.begin()
        self._tick(check_module.HANDS_OFF_S)
        with unittest.mock.patch.object(
            _Collector, "stop", return_value=[Sample(1), Sample(2, connected=False)]
        ):
            self._tick(STEPS[0].seconds)
        self.assertIs(self.check.phase, Phase.LOST)

    def _ask(self, settings=None, source="a", *, sides=("left",)) -> None:
        """The controller is asked what it's set to. Without ``settings``, in vain."""

        ask = self.check.ask_settings()
        if settings is not None:
            self.check.note_settings(ask, dict.fromkeys(sides, settings), source=source)

    def _checked_with(self, *notes, steps=2):
        """Do that many steps, with the settings noted after so many of them."""

        self.check.start()
        for done in range(steps + 1):
            for at, settings, source in notes:
                if at == done:
                    self._ask(settings, source)
            if done < steps:
                self._do()
        self.assertEqual(self.check.record("right").settings, CheckSettings())
        return self.check.record("left").settings

    def test_settings_only_count_if_they_stayed_the_same(self) -> None:
        other = replace(SETTINGS, step_size=255)
        for notes, want in (
            ([], None),
            ([(0, SETTINGS, "a")], None),
            ([(2, SETTINGS, "a")], None),
            ([(1, SETTINGS, "a"), (2, SETTINGS, "a")], None),
            ([(0, SETTINGS, "a"), (1, SETTINGS, "a")], None),
            ([(0, SETTINGS, "a"), (2, SETTINGS, "a")], SETTINGS),
            ([(0, SETTINGS, "a"), (1, other, "a"), (2, SETTINGS, "a")], None),
            ([(0, SETTINGS, "a"), (2, other, "a")], None),
            ([(0, SETTINGS, "a"), (2, SETTINGS, "b")], None),
            ([(0, SETTINGS, "a"), (1, None, "a"), (2, SETTINGS, "a")], SETTINGS),
            ([(0, None, "a"), (2, SETTINGS, "a")], None),
            # It may have been changed and put back before the second try.
            ([(0, SETTINGS, "a"), (2, None, "a"), (2, SETTINGS, "a")], None),
        ):
            with self.subTest(notes=notes):
                self.assertEqual(self._checked_with(*notes), want or CheckSettings())

    def test_settings_before_a_step_done_over_dont_cover_it(self) -> None:
        self.assertEqual(
            self._checked_with((0, SETTINGS, "a"), (5, SETTINGS, "a"), steps=5), SETTINGS
        )
        self.check.again(0)
        self._do()
        self.assertEqual(self.check.record("left").settings, CheckSettings())
        self._ask(SETTINGS)
        self.assertEqual(self.check.record("left").settings, SETTINGS)

    def test_one_side_done_over_leaves_the_other_as_it_was(self) -> None:
        both = ("left", "right")
        self.check.start()
        self._ask(SETTINGS, sides=both)
        for _ in STEPS:
            self._do()
        self._ask(SETTINGS, sides=both)
        left, right = self.check.record("left"), self.check.record("right")
        self.assertEqual(right.settings, SETTINGS)
        self.check._utc_now = lambda: datetime(2027, 1, 1, 12, 5, tzinfo=timezone.utc)
        self.check.again(2)
        self._do()
        self.assertEqual(self.check.record("right"), right)
        self.assertEqual(
            self.check.record("left"),
            replace(left, measured_at_utc="2027-01-01T12:05:00Z", settings=CheckSettings()),
        )
        # Another answer now is about the left one only.
        self._ask(replace(SETTINGS, step_size=9), sides=both)
        self.assertEqual(self.check.record("right"), right)
        self.assertEqual(self.check.record("left").settings, CheckSettings())

    def test_doing_one_side_over_does_not_tell_what_the_other_was_measured_with(self) -> None:
        both = ("left", "right")
        self.check.start()
        self._ask(SETTINGS, sides=both)
        for _ in STEPS[:3]:
            self._do()
        self.check.skip()
        self.check.skip()
        self._ask()  # No answer. It had been changed, and now it's put back.
        left = self.check.record("left")
        self.assertEqual(left.settings, CheckSettings())
        self.check.again(3)
        self._do()
        self._ask(SETTINGS, sides=both)
        self.assertEqual(self.check.record("left"), left)
        self.assertEqual(self.check.record("right").settings, SETTINGS)

    def test_settings_asked_after_the_last_step_count_for_both_sides(self) -> None:
        self.check.start()
        self._ask(SETTINGS)
        for step in STEPS:
            if step.key in ("right_circle", "triggers"):
                self.check.skip() if step.key == "triggers" else self._do()
            else:
                self._do()
        # The left one's last figures came before the right one's.
        self._ask(SETTINGS)
        self.assertEqual(self.check.record("left").settings, SETTINGS)

    def test_a_moment_unplugged_ends_an_unfinished_check(self) -> None:
        for done in (1, len(STEPS)):
            with self.subTest(done=done):
                self.pads.slots = (0,)
                self.check.start()
                for _ in range(done):
                    self._do()
                if done == len(STEPS):
                    self.check.again(1)
                self._tick(check_module.LOOK_AROUND_S)
                self.assertIs(self.check.phase, Phase.READY)
                self.pads.slots = (1,)  # Seen only by the look around.
                self._tick(check_module.LOOK_AROUND_S)
                self.assertIs(self.check.phase, Phase.LOST if done == 1 else Phase.DONE)
                self.assertIsNone(self.check.slot)

    def test_a_second_controller_makes_the_settings_unsure(self) -> None:
        self.check.start()
        self._ask(SETTINGS)
        self._do()
        self.pads.slots = (0, 1)  # Only for a moment.
        self._tick(check_module.LOOK_AROUND_S)
        self.pads.slots = (0,)
        for _ in STEPS[1:]:
            self._do()
        self._ask(SETTINGS)
        self.assertEqual(self.check.record("left").settings, CheckSettings())

    def test_a_second_controller_once_its_done_changes_nothing(self) -> None:
        self._checked_with((0, SETTINGS, "a"), (5, SETTINGS, "a"), steps=5)
        self.pads.slots = (0, 1)
        self._tick(check_module.LOOK_AROUND_S)
        self.assertEqual(self.check.record("left").settings, SETTINGS)

    def test_it_does_not_look_for_others_every_frame(self) -> None:
        self.check.start()
        with unittest.mock.patch.object(self.pads, "connected", return_value=(0,)) as looked:
            for _frame in range(60):
                self._tick(1 / 60)
        self.assertLessEqual(looked.call_count, 1)


class SampleCollectorTests(unittest.TestCase):
    def _collect(self, answers):
        answers = iter(answers)
        done = threading.Event()

        def read():
            answer = next(answers, None)
            if answer is None:
                done.set()
            return answer

        collector = SampleCollector(read)
        collector.start()
        self.assertTrue(done.wait(5))
        return collector.stop()

    def test_it_keeps_readings_evenly_in_time(self) -> None:
        kept = self._collect([Sample(1_000_000 + i * 10_000) for i in range(1000)])
        self.assertEqual(len(kept), 80)
        gaps = {b.time_ns - a.time_ns for a, b in zip(kept, kept[1:])}
        self.assertLessEqual(max(gaps) - min(gaps), 10_000)

    def test_it_does_not_catch_up_after_a_pause(self) -> None:
        late = 1_000_000_000
        kept = self._collect([Sample(1)] + [Sample(late + i * 10_000) for i in range(26)])
        # 250 microseconds after the pause: one at the start, and two more.
        self.assertEqual([s.time_ns - late for s in kept[1:]], [0, 130_000, 250_000])

    def test_it_ends_when_the_controller_is_gone(self) -> None:
        collector = SampleCollector(lambda: Sample(5, connected=False))
        collector.start()
        collector._thread.join(5)
        self.assertEqual([s.connected for s in collector.stop()], [False])

    def test_a_read_that_hangs_does_not_hold_up_the_window(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)
        collector = SampleCollector(lambda: release.wait(10) and None)
        collector.start()
        started = time.monotonic()
        self.assertEqual(collector.stop(), [])
        self.assertLess(time.monotonic() - started, 5)

    def test_a_read_that_raises_ends_it(self) -> None:
        def read():
            raise OSError("gone")

        collector = SampleCollector(read)
        with self.assertLogs("zd_app.services.stick_check.sampling", "ERROR"):
            collector.start()
            collector._thread.join(5)
        self.assertEqual(collector.stop(), [])


class XInputPadsTests(unittest.TestCase):
    def _pads(self, answers):
        def get_state(slot, pointer):
            pad = pointer._obj.Gamepad
            pad.sThumbLX, pad.sThumbRY, pad.bRightTrigger = -32768, 5, 200
            pad.wButtons = 0x1000 if slot == 2 else 0
            return answers.get(slot, 1167)

        return XInputPads(dll_loader=lambda: SimpleNamespace(XInputGetState=get_state))

    def test_it_reads_the_slot_it_was_asked_for(self) -> None:
        pads = self._pads({1: 0, 2: 0})
        self.assertEqual(pads.connected(), (1, 2))
        self.assertEqual((pads.pressed(1), pads.pressed(2), pads.pressed(3)), (False, True, False))
        before = time.perf_counter_ns()
        sample = pads.reader(1)()
        self.assertGreaterEqual(sample.time_ns, before)
        self.assertEqual(
            (sample.left_x, sample.right_y, sample.right_trigger, sample.connected),
            (-32768, 5, 200, True),
        )
        self.assertFalse(pads.reader(0)().connected)

    def test_another_error_is_not_a_disconnect(self) -> None:
        self.assertIsNone(self._pads({0: 5}).reader(0)())

    def test_without_xinput(self) -> None:
        pads = XInputPads(dll_loader=lambda: None)
        self.assertFalse(pads.available)
        self.assertEqual(pads.connected(), ())


class StickRecordTests(unittest.TestCase):
    def test_it_comes_back_the_same(self) -> None:
        for record in (RECORD, StickRecord("2027-01-01T12:00:00Z")):
            saved = json.loads(json.dumps(record.to_dict()))
            self.assertEqual(StickRecord.from_dict(saved), record)
        self.assertTrue(record.empty)
        self.assertFalse(RECORD.empty)

    def test_it_refuses_what_it_could_not_have_written(self) -> None:
        for part, key, value in (
            ("rest", "jitter", "0.1"), ("rest", "jitter", None), ("rest", "jitter", float("nan")),
            ("rest", "jitter", True), ("rest", "hidden", 1), ("releases", "count", 1.5),
            ("circle", "outline", [1.0] * 71), ("circle", "outline", "x" * 72),
            ("settings", "polling_hz", "8000"),
        ):
            with self.subTest(part=part, key=key, value=value):
                saved = RECORD.to_dict()
                saved[part][key] = value
                with self.assertRaises(ValueError):
                    StickRecord.from_dict(saved)
        for broken in ({}, {**RECORD.to_dict(), "rest": [1]}, {"measured_at_utc": 5}):
            with self.assertRaises(ValueError):
                StickRecord.from_dict(broken)


class SavedCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.service = ModulePassportService(base_dir=Path(folder.name))

    def _file(self):
        return json.loads(self.service.path_for("left").read_text("utf-8"))

    def test_a_check_is_saved_with_the_module_in_that_side(self) -> None:
        self.assertIsNone(self.service.append_check("left", RECORD))
        self.service.assign("left", "JS13 Pro", notes="new")
        self.assertEqual(self._file()["schema_version"], 1)
        self.assertNotIn("checks", self._file())
        self.assertIsNone(self.service.append_check("left", StickRecord("now")))
        later = replace(RECORD, measured_at_utc="2027-02-01T12:00:00Z")
        self.service.append_check("left", RECORD)
        self.service.append_check("left", later)
        self.assertEqual(self._file()["schema_version"], 2)
        saved = self.service.get("left")
        self.assertEqual(saved.checks, (RECORD, later))
        self.assertEqual((saved.module_id, saved.notes), ("JS13 Pro", "new"))
        self.assertIsNone(self.service.get("right"))

    def test_checks_stay_with_their_module(self) -> None:
        self.service.assign("left", "ALPS")
        self.service.append_check("left", RECORD)
        self.assertEqual(self.service.update_details("left", " ALPS\nold ", "").module_id, "ALPS old")
        self.assertIsNone(self.service.update_details("left", "  ", ""))
        self.assertIsNone(self.service.update_details("right", "Hall", ""))
        self.assertEqual(self.service.get("left").checks, (RECORD,))
        self.assertEqual(self.service.list_archive(), [])
        self.service.assign("left", "TMR")
        self.assertEqual(self.service.get("left").checks, ())
        (before,) = self.service.list_archive("left")
        self.assertEqual((before.module_id, before.checks), ("ALPS old", (RECORD,)))

    def test_the_name_and_notes_are_saved_together_or_not_at_all(self) -> None:
        ledger = unittest.mock.Mock()
        self.service._wear_ledger = ledger
        self.service.assign("left", "ALPS", notes="old")
        ledger.reset_mock()
        with unittest.mock.patch.object(
            self.service, "_persist", side_effect=[False, True]
        ) as persist:
            self.assertIsNone(self.service.update_details("left", "TMR", "new"))
            self.assertEqual(self.service.update_details("left", "ALPS", "old").notes, "old")
            self.assertEqual(persist.call_count, 1)
        ledger.append.assert_not_called()
        saved = self.service.get("left")
        self.assertEqual((saved.module_id, saved.notes), ("ALPS", "old"))
        self.service.update_details("left", "TMR", "old")
        ledger.append.assert_not_called()
        self.service.update_details("left", "TMR", "new")
        self.assertEqual(ledger.append.call_count, 1)
        saved = self.service.get("left")
        self.assertEqual((saved.module_id, saved.notes), ("TMR", "new"))

    def test_a_record_for_the_other_side_is_left_as_it_is(self) -> None:
        self.service.assign("right", "Right one")
        left, right = (self.service.path_for(side) for side in ("left", "right"))
        text = right.read_bytes()
        left.write_bytes(text)
        with self.assertLogs("zd_app.services.module_passport.service", "ERROR"):
            self.assertIsNone(self.service.get("left"))
            self.assertIsNone(self.service.append_check("left", RECORD))
            self.assertIsNone(self.service.update_details("left", "x", ""))
            self.assertEqual((left.read_bytes(), right.read_bytes()), (text, text))
            # Naming one for that side keeps a copy.
            self.service.assign("left", "Left one")
        (kept,) = self.service.archive_dir.glob("left_unreadable_*")
        self.assertEqual((kept.read_bytes(), right.read_bytes()), (text, text))

    def test_a_damaged_check_does_not_get_replaced(self) -> None:
        self.service.assign("left", "ALPS")
        self.service.append_check("left", RECORD)
        saved = self._file()
        for broken in ("x", [5], [{}]):
            with self.subTest(broken=broken):
                text = json.dumps({**saved, "checks": broken})
                self.service.path_for("left").write_text(text, "utf-8")
                with self.assertLogs("zd_app.services.module_passport.service", "ERROR"):
                    self.assertIsNone(self.service.append_check("left", RECORD))
                self.assertEqual(self.service.path_for("left").read_text("utf-8"), text)

    def test_an_older_record_still_opens(self) -> None:
        old = {"schema_version": 1, "side": "left", "module_id": "test", "notes": "n",
               "assigned_at_utc": "2026-05-26T18:42:11Z", "fingerprints": []}
        self.assertEqual(ModulePassport.from_dict(old).to_dict(), old)


if __name__ == "__main__":
    unittest.main()
