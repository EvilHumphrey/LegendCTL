"""Runs a Stick Check: one controller, a few short steps, each started by the person.

Everything happens in :meth:`StickCheck.tick`, which the app calls every frame on
the window's thread. Reading the controller and working out the figures have
threads of their own.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Callable, Optional, Sequence

from zd_app.services.stick_check.measure import (
    measure_circle,
    measure_releases,
    measure_rest,
    measure_trigger,
)
from zd_app.services.stick_check.sampling import Sample, SampleCollector, XInputPads
from zd_app.storage.stick_check_models import CheckSettings, StickRecord


logger = logging.getLogger(__name__)

SIDES = ("left", "right")
# Long enough to take the hand off the mouse and the desk to settle.
HANDS_OFF_S = 2.0
# How long a step waits for the first movement before it gives up.
WAIT_S = 30.0
LOOK_AGAIN_S = 0.25
# How often it looks for a second controller. Its settings could be the other one's.
LOOK_AROUND_S = 1.0


class Phase(str, Enum):
    IDLE = "idle"
    NO_XINPUT = "no_xinput"
    NO_CONTROLLER = "no_controller"
    CHOOSE = "choose"  # More than one controller: waiting for a button press.
    READY = "ready"  # Waiting for the person to start the step.
    WAITING = "waiting"  # Waiting for the first movement, or for hands to be off.
    RECORDING = "recording"
    MEASURING = "measuring"
    DONE = "done"
    LOST = "lost"  # Disconnected. Another one may come back, so nothing is kept.


@dataclass(frozen=True)
class Step:
    key: str
    seconds: float
    part: str
    sides: tuple[str, ...]
    measure: Callable[[Sequence[Sample], str], object]


STEPS = (
    Step("rest", 5.0, "rest", SIDES, measure_rest),
    Step("releases", 12.0, "releases", SIDES, measure_releases),
    Step("left_circle", 8.0, "circle", ("left",), measure_circle),
    Step("right_circle", 8.0, "circle", ("right",), measure_circle),
    Step("triggers", 8.0, "trigger", SIDES, measure_trigger),
)


def _ends_unplugged(samples: Sequence[Sample]) -> bool:
    return bool(samples) and not samples[-1].connected


def _moved(step: Step, sample: Sample) -> bool:
    if step.part == "trigger":
        return max(sample.left_trigger, sample.right_trigger) > 25
    sticks = {
        "left": (sample.left_x, sample.left_y),
        "right": (sample.right_x, sample.right_y),
    }
    return any(x * x + y * y > 16384**2 for x, y in map(sticks.get, step.sides))


@dataclass(eq=False)
class SettingsAsk:
    """One time the controller was asked what it's set to, answered or not."""

    after: int  # How many times a step had given figures by then.
    answer: Optional[dict[str, CheckSettings]] = None
    source: object = None
    alone: bool = False  # Answered, and this was the only controller until then.


class StickCheck:
    def __init__(
        self,
        pads: Optional[XInputPads] = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        utc_now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._pads = pads if pads is not None else XInputPads()
        self._clock = clock
        self._utc_now = utc_now
        self._collector: Optional[SampleCollector] = None
        self._reset(Phase.IDLE)

    def _reset(self, phase: Phase) -> None:
        self._stop_reading()
        self.phase = phase
        self.slot: Optional[int] = None
        self.only_controller = False
        self.step = 0
        # The sides that gave nothing, if the step that's up was just done.
        self.missed: tuple[str, ...] = ()
        self._got: set[str] = set()  # The sides it gave figures for since it came up.
        self._complete = False
        self._over: set[int] = set()  # Steps that are finished or were skipped.
        self._found: dict[tuple[str, str], object] = {}
        self._measured = 0  # How many times a step gave figures.
        # By side, when a step last gave figures for it: that count, and the time.
        self._last: dict[str, tuple[int, str]] = {}
        self._settings: list[SettingsAsk] = []
        self._choices: tuple[int, ...] = ()
        self._since = 0.0
        self._looked = 0.0
        self._looked_around = 0.0

    # ------------------------------------------------------------------
    # What the page shows
    # ------------------------------------------------------------------

    @property
    def current(self) -> Step:
        return STEPS[self.step]

    @property
    def sampling(self) -> bool:
        return self._collector is not None

    @property
    def latest(self) -> Optional[Sample]:
        return self._collector.latest if self._collector is not None else None

    @property
    def progress(self) -> float:
        """How much of the step is over, from 0 to 1."""

        if self.phase is not Phase.RECORDING:
            return 0.0
        return min(1.0, (self._clock() - self._since) / self.current.seconds)

    def skipped(self, index: int) -> bool:
        step = STEPS[index]
        return index in self._over and not any((side, step.part) in self._found for side in step.sides)

    def finished(self, index: int) -> bool:
        return index in self._over and not self.skipped(index)

    def record(self, side: str) -> StickRecord:
        return StickRecord(
            measured_at_utc=self._last.get(side, (0, ""))[1],
            settings=self._settings_for(side),
            **{part: value for (at, part), value in self._found.items() if at == side},  # type: ignore[arg-type]
        )

    @property
    def measured(self) -> int:
        """Goes up each time a step gave figures. Settings read before that don't cover them."""

        return self._measured

    def ask_settings(self) -> SettingsAsk:
        """Say that the settings are being asked for now, also if no answer comes.

        They only go with a side's figures if they were known before the first of them
        and the first time it was asked after the last, and never differed.
        """

        self._settings.append(SettingsAsk(after=self._measured))
        return self._settings[-1]

    def note_settings(
        self, ask: SettingsAsk, settings: dict[str, CheckSettings], *, source: object = None
    ) -> None:
        ask.answer, ask.source, ask.alone = settings, source, self.only_controller

    def _settings_for(self, side: str) -> CheckSettings:
        last, _ = self._last.get(side, (0, ""))
        # What was asked after that doesn't matter: only the other side was done over.
        end = next((i for i, ask in enumerate(self._settings) if ask.after >= last), None)
        if end is None or not self._settings[end].alone:
            return CheckSettings()
        asked = [ask for ask in self._settings[: end + 1] if ask.answer is not None]
        answers = {(ask.source, ask.answer.get(side, CheckSettings())) for ask in asked}
        if asked[0].after != 0 or len(answers) != 1:
            return CheckSettings()
        return answers.pop()[1]

    def look_around(self) -> None:
        """Notice a second controller, or that this one is gone, even for a moment."""

        self._looked_around = self._clock()
        connected = self._pads.connected()
        if self.slot is not None and self.slot not in connected:
            self._lose()
        elif len(connected) > 1:
            self.only_controller = False

    # ------------------------------------------------------------------
    # What the person can do
    # ------------------------------------------------------------------

    def start(self, slot: Optional[int] = None) -> None:
        """Begin with a fresh check. ``slot`` is the controller picked elsewhere."""

        self._reset(Phase.NO_CONTROLLER)
        if not self._pads.available:
            self.phase = Phase.NO_XINPUT
            return
        found = self._pads.connected()
        self.only_controller = len(found) == 1
        if slot is not None:
            found = tuple(s for s in found if s == slot)
        if len(found) == 1:
            self._use(found[0])
        elif found:
            self._choices = found
            self.phase = Phase.CHOOSE

    def begin(self) -> None:
        """Start the step that's up."""

        if self.phase is not Phase.READY or self.slot is None:
            return
        self._collector = SampleCollector(self._pads.reader(self.slot))
        self._collector.start()
        self._since = self._clock()
        self.phase = Phase.WAITING

    def skip(self) -> None:
        if self.phase in (Phase.READY, Phase.WAITING, Phase.RECORDING) and self._still_there():
            self._finish_step()

    def again(self, index: int) -> None:
        """Do one step over. What it found before stays until it's done."""

        if self.phase in (Phase.READY, Phase.DONE) and self.slot is not None:
            self._over.discard(index)
            self._go_to(index)

    def cancel(self) -> None:
        """Stop reading, and wait for the person to start this step again."""

        if self.sampling and self._still_there():
            self.phase = Phase.READY

    def close(self) -> None:
        self._reset(Phase.IDLE)

    # ------------------------------------------------------------------
    # Every frame
    # ------------------------------------------------------------------

    def tick(self) -> None:
        now = self._clock()
        # Once it's done, one that's plugged in doesn't change what was found.
        looking = self.slot is not None and self.phase is not Phase.DONE
        if looking and now - self._looked_around >= LOOK_AROUND_S:
            self.look_around()
        if self.phase is Phase.CHOOSE:
            for slot in self._choices:
                if self._pads.pressed(slot):
                    self._use(slot)
                    return
        elif self.phase in (Phase.READY, Phase.DONE):
            if self.slot is not None and now - self._looked >= LOOK_AGAIN_S:
                self._looked = now
                sample = self._pads.reader(self.slot)()
                if sample is not None and not sample.connected:
                    self._lose()
        elif self.phase in (Phase.WAITING, Phase.RECORDING):
            self._tick_reading(now)
        elif self.phase is Phase.MEASURING and not self._measuring.is_alive():
            self._take_results()

    def _tick_reading(self, now: float) -> None:
        sample = self.latest
        if sample is not None and not sample.connected:
            self._lose()
            return
        step = self.current
        if self.phase is Phase.WAITING:
            if step.part == "rest":
                started = now - self._since >= HANDS_OFF_S
            else:
                started = sample is not None and _moved(step, sample)
            if started:
                self._since = now
                self._from_ns = sample.time_ns if sample is not None else 0
                self.phase = Phase.RECORDING
            elif now - self._since > WAIT_S:
                self.cancel()
        elif now - self._since >= step.seconds:
            samples = [s for s in self._stop_reading() if s.time_ns >= self._from_ns]
            if _ends_unplugged(samples):
                self._lose()
                return
            self._results: dict[str, object] = {}
            self._measuring = threading.Thread(
                target=self._measure, args=(step, samples, self._results), daemon=True
            )
            self._measuring.start()
            self.phase = Phase.MEASURING

    @staticmethod
    def _measure(step: Step, samples: list[Sample], results: dict[str, object]) -> None:
        for side in step.sides:
            try:
                results[side] = step.measure(samples, side)
            except Exception:  # noqa: BLE001 - the page then offers the step again
                logger.exception("Stick Check: measuring %s failed", step.key)

    def _take_results(self) -> None:
        part = self.current.part
        # Another try is for the side that gave nothing. The other one's figure stays.
        found = {
            side: value
            for side, value in self._results.items()
            if value is not None and side not in self._got
        }
        self._found.update({(side, part): value for side, value in found.items()})
        if found:
            self._measured += 1
        now = self._utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")
        self._last.update(dict.fromkeys(found, (self._measured, now)))
        self._got.update(found)
        self.missed = tuple(side for side in self.current.sides if side not in self._got)
        if self.missed:
            self.phase = Phase.READY
        else:
            self._finish_step()

    # ------------------------------------------------------------------

    def _use(self, slot: int) -> None:
        self.slot = slot
        self._looked = self._clock()
        self._go_to(0)

    def _go_to(self, index: int) -> None:
        self.step = index
        self.missed = ()
        self._got = set()
        self.phase = Phase.READY

    def _finish_step(self) -> None:
        self._over.add(self.step)
        left = [i for i in range(len(STEPS)) if i not in self._over]
        if left:
            self._go_to(left[0])
        else:
            self.missed = ()
            self._complete = True
            self.phase = Phase.DONE

    def _lose(self) -> None:
        if not self._complete:
            self._reset(Phase.LOST)
            return
        # There are figures for every step, also while one is done over.
        self._stop_reading()
        self._over = set(range(len(STEPS)))
        self.slot = None
        self.missed = ()
        self.phase = Phase.DONE

    def _still_there(self) -> bool:
        """Stop reading, and drop the check if it was unplugged meanwhile."""

        if _ends_unplugged(self._stop_reading()):
            self._lose()
            return False
        return True

    def _stop_reading(self) -> list[Sample]:
        collector, self._collector = self._collector, None
        return collector.stop() if collector is not None else []


__all__ = ["Phase", "STEPS", "SIDES", "SettingsAsk", "Step", "StickCheck"]
