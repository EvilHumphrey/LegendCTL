"""Reads one controller through XInput, as fast as it will go, for a Stick Check.

Windows can answer over 200,000 times a second. That would be a lot of the same
value, so at most one reading per ``KEEP_EVERY_NS`` (8,000 a second) is kept,
evenly in time.
"""

from __future__ import annotations

import ctypes
import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

from zd_app.services.xinput_poll_service import (
    _ERROR_DEVICE_NOT_CONNECTED,
    _ERROR_SUCCESS,
    _XINPUT_STATE,
    _XUSER_MAX_COUNT,
    _load_dll,
)


logger = logging.getLogger(__name__)

KEEP_EVERY_NS = 125_000
# A step that waits for the person ends well before this.
MAX_SAMPLES = 600_000


@dataclass(frozen=True, slots=True)
class Sample:
    """One XInput answer: sticks from -32768 to 32767, triggers from 0 to 255."""

    time_ns: int
    left_x: int = 0
    left_y: int = 0
    right_x: int = 0
    right_y: int = 0
    left_trigger: int = 0
    right_trigger: int = 0
    connected: bool = True


Reader = Callable[[], Optional[Sample]]
"""Gives one reading, or ``None`` if Windows gave no usable answer."""


class SampleCollector:
    """Reads on its own thread from :meth:`start` to :meth:`stop`. Made for one step."""

    def __init__(self, read: Reader) -> None:
        self._read = read
        self._stop = threading.Event()
        self._samples: list[Sample] = []
        self._thread = threading.Thread(
            target=self._run, name="stick-check", daemon=True
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self, *, join_timeout_s: float = 0.05) -> list[Sample]:
        """What was read. The window waits for this, so it doesn't wait for a read that hangs."""

        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=join_timeout_s)
        # A copy: such a read may still add one later.
        return list(self._samples)

    @property
    def latest(self) -> Optional[Sample]:
        return self._samples[-1] if self._samples else None

    def _run(self) -> None:
        samples = self._samples
        due = 0
        while not self._stop.is_set() and len(samples) < MAX_SAMPLES:
            try:
                sample = self._read()
            except Exception:  # noqa: BLE001 - the step then has too little to go by
                logger.exception("Stick Check: reading the controller failed")
                return
            if sample is None:
                # Don't spin on an error that may last.
                self._stop.wait(0.001)
                continue
            if not sample.connected:
                samples.append(sample)
                return  # The check ends here anyway.
            if sample.time_ns < due:
                continue
            # After a slow moment, carry on from now instead of catching up.
            on_time = sample.time_ns - due < KEEP_EVERY_NS
            due = (due if on_time else sample.time_ns) + KEEP_EVERY_NS
            samples.append(sample)


class XInputPads:
    """The controllers Windows gives to games, numbered 0 to 3."""

    def __init__(self, *, dll_loader: Callable[[], object] = _load_dll) -> None:
        self._dll = dll_loader()

    @property
    def available(self) -> bool:
        return self._dll is not None

    def connected(self) -> tuple[int, ...]:
        return tuple(
            slot for slot in range(_XUSER_MAX_COUNT) if self._ask(slot, _XINPUT_STATE()) == _ERROR_SUCCESS
        )

    def pressed(self, slot: int) -> bool:
        """Whether any of its buttons is down."""

        state = _XINPUT_STATE()
        return self._ask(slot, state) == _ERROR_SUCCESS and bool(state.Gamepad.wButtons)

    def reader(self, slot: int) -> Reader:
        state = _XINPUT_STATE()
        pad = state.Gamepad

        def read() -> Optional[Sample]:
            answer = self._ask(slot, state)
            now = time.perf_counter_ns()
            if answer == _ERROR_DEVICE_NOT_CONNECTED:
                return Sample(now, connected=False)
            if answer != _ERROR_SUCCESS:
                return None
            return Sample(
                now, pad.sThumbLX, pad.sThumbLY, pad.sThumbRX, pad.sThumbRY,
                pad.bLeftTrigger, pad.bRightTrigger,
            )

        return read

    def _ask(self, slot: int, state: _XINPUT_STATE) -> Optional[int]:
        if self._dll is None:
            return None
        try:
            return self._dll.XInputGetState(slot, ctypes.byref(state))
        except OSError:
            logger.debug("XInputGetState failed", exc_info=True)
            return None


__all__ = ["KEEP_EVERY_NS", "Reader", "Sample", "SampleCollector", "XInputPads"]
