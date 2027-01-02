"""Lets only one LegendCTL run for a data folder.

Two copies would answer each other's questions to the controller, and each would
save its own idea of the settings over the other's. So a second one asks the first
to come to the front, and closes.

Versions up to 2.6.8 don't take part in this, and a copy with its own data folder
(``ZDUL_DATA_DIR``) counts as another one.
"""

from __future__ import annotations

import ctypes as c
import hashlib
import logging
import mmap
import os
import time
import uuid
from ctypes import wintypes as w
from pathlib import Path
from typing import Callable, Literal, Optional

from zd_app.system_dll import load_system_dll


logger = logging.getLogger(__name__)

Claim = Literal["ours", "shown", "no_answer", "as_admin", "cannot_tell"]

# The first one may still be starting, reading the controller or closing.
ANSWER_WAIT_S = 15.0
# So a window that can't come to the front doesn't try it with every frame.
SHOW_AGAIN_S = 0.25

_WAIT_OBJECT_0 = 0x000
_WAIT_ABANDONED = 0x080
_ERROR_ACCESS_DENIED = 5
_ASFW_ANY = 0xFFFFFFFF
_EVENT_MODIFY_STATE = 0x0002
_ID_SIZE = 16
_HWND_TOPMOST = w.HWND(-1)
_HWND_NOTOPMOST = w.HWND(-2)


class SingleCopy:
    """One per process. Claim it on the main thread, which has to keep it.

    Whoever holds the first mutex runs. The second one is for asking it to show
    itself, one copy at a time. Each one that asks leaves its own number and waits
    for an answer with that number, so it can't get one that was for another.
    """

    def __init__(self, data_dir: Path) -> None:
        folder = os.path.normcase(os.path.realpath(data_dir))
        digest = hashlib.sha256(folder.encode("utf-8", "surrogatepass")).hexdigest()[:16]
        # "Local" is this sign-in session, so other people on this PC aren't affected.
        self._name = f"Local\\LegendCTL-{digest}"
        self._kernel32 = load_system_dll("kernel32", use_last_error=True)
        for name, result, arguments in (
            ("CreateMutexW", w.HANDLE, (c.c_void_p, w.BOOL, w.LPCWSTR)),
            ("CreateEventW", w.HANDLE, (c.c_void_p, w.BOOL, w.BOOL, w.LPCWSTR)),
            ("WaitForSingleObject", w.DWORD, (w.HANDLE, w.DWORD)),
            ("SetEvent", w.BOOL, (w.HANDLE,)),
            ("OpenEventW", w.HANDLE, (w.DWORD, w.BOOL, w.LPCWSTR)),
            ("ReleaseMutex", w.BOOL, (w.HANDLE,)),
            ("CloseHandle", w.BOOL, (w.HANDLE,)),
        ):
            function = getattr(self._kernel32, name)
            function.restype = result
            function.argtypes = arguments
        self._running: Optional[int] = None
        self._asking: Optional[int] = None
        self._show: Optional[int] = None
        self._who_asks: Optional[mmap.mmap] = None
        self._ours = False
        self._asked_by: Optional[str] = None
        self._next_try = 0.0

    def claim(self, wait_s: float = ANSWER_WAIT_S) -> Claim:
        """Become the running copy, or ask the one that is to show itself."""

        create_mutex, create_event = self._kernel32.CreateMutexW, self._kernel32.CreateEventW
        self._running = create_mutex(None, False, self._name)
        if not self._running:
            error = c.get_last_error()
            if error == _ERROR_ACCESS_DENIED:
                return "as_admin"  # The other one is, and this one isn't.
            logger.warning("could not check for another running copy (%d)", error)
            return "cannot_tell"  # Two would be worse than none.
        self._asking = create_mutex(None, False, f"{self._name}-asking")
        # A wait that sees this also clears it.
        self._show = create_event(None, False, False, f"{self._name}-show")
        try:
            self._who_asks = mmap.mmap(-1, _ID_SIZE, tagname=f"{self._name}-who")
        except OSError:
            logger.warning("could not share who is asking", exc_info=True)
        if self._take():
            return "ours"
        number = uuid.uuid4()
        shown = create_event(None, False, False, self._answer_to(number.hex))
        can_ask = bool(self._asking and self._show and self._who_asks and shown)
        if not can_ask:
            logger.warning("could not ask the other copy to show itself")
        until = time.monotonic() + wait_s
        our_turn = False
        try:
            while time.monotonic() < until:
                if not can_ask:
                    time.sleep(0.05)
                elif not our_turn:
                    our_turn = self._got(self._asking, 50)
                    if our_turn:
                        _let_others_come_to_the_front()
                        self._who_asks[:] = number.bytes
                        self._kernel32.SetEvent(self._show)
                elif self._got(shown, 50):
                    return "shown"
                if self._take():
                    return "ours"  # It was closing.
            return "no_answer"
        finally:
            # Without it, the other one knows that nobody is waiting any more.
            if shown:
                self._kernel32.CloseHandle(shown)
            if our_turn:
                self._kernel32.ReleaseMutex(self._asking)

    def show_if_asked(self, show: Callable[[], bool]) -> None:
        """Call ``show`` if another copy asks, until it worked or that one is gone."""

        if not self._ours or not self._show or not self._who_asks:
            return
        if self._got(self._show, 0):
            self._asked_by = self._who_asks[:].hex()
            self._next_try = 0.0
        if self._asked_by is None or time.monotonic() < self._next_try:
            return
        answer = self._kernel32.OpenEventW(
            _EVENT_MODIFY_STATE, False, self._answer_to(self._asked_by)
        )
        if not answer:
            self._asked_by = None
            return
        try:
            if show():
                self._asked_by = None
                self._kernel32.SetEvent(answer)
            else:
                self._next_try = time.monotonic() + SHOW_AGAIN_S
        finally:
            self._kernel32.CloseHandle(answer)

    def close(self) -> None:
        if self._ours:
            self._kernel32.ReleaseMutex(self._running)
            self._ours = False
        for handle in (self._running, self._asking, self._show):
            if handle:
                self._kernel32.CloseHandle(handle)
        self._running = self._asking = self._show = None
        if self._who_asks is not None:
            self._who_asks.close()
            self._who_asks = None

    def _answer_to(self, number: str) -> str:
        return f"{self._name}-shown-{number}"

    def _take(self) -> bool:
        self._ours = self._got(self._running, 0)
        return self._ours

    def _got(self, handle: int, wait_ms: int) -> bool:
        # Abandoned means that the one holding it crashed. Then it's free as well.
        return self._kernel32.WaitForSingleObject(handle, wait_ms) in (
            _WAIT_OBJECT_0, _WAIT_ABANDONED,
        )


def _let_others_come_to_the_front() -> None:
    """Windows lets only the program someone just used put a window in front."""

    try:
        allow = load_system_dll("user32").AllowSetForegroundWindow
        allow.argtypes = [w.DWORD]
        allow.restype = w.BOOL
        allow(_ASFW_ANY)
    except OSError:
        logger.debug("could not let the other copy come to the front", exc_info=True)


def own_windows(user32, *, hidden: bool = False) -> list[int]:
    """The top-level windows of this process, and with ``hidden`` the hidden ones too."""

    found: list[int] = []
    user32.GetWindowThreadProcessId.argtypes = [w.HWND, c.POINTER(w.DWORD)]
    user32.GetWindowThreadProcessId.restype = w.DWORD
    user32.IsWindowVisible.argtypes = [w.HWND]
    user32.IsWindowVisible.restype = w.BOOL

    @c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def callback(hwnd, _lparam):
        pid = w.DWORD()
        user32.GetWindowThreadProcessId(hwnd, c.byref(pid))
        if pid.value == os.getpid() and (hidden or user32.IsWindowVisible(hwnd)):
            found.append(hwnd)
        return True

    user32.EnumWindows(callback, 0)
    return found


def this_app_is_in_front() -> bool:
    """Whether the window the user works in right now is one of this process."""

    try:
        user32 = load_system_dll("user32")
    except OSError:
        return False
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = w.HWND
    user32.GetWindowThreadProcessId.argtypes = [w.HWND, c.POINTER(w.DWORD)]
    user32.GetWindowThreadProcessId.restype = w.DWORD
    pid = w.DWORD()
    user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), c.byref(pid))
    return pid.value == os.getpid()


class _MonitorInfo(c.Structure):
    _fields_ = [
        ("cbSize", w.DWORD), ("rcMonitor", w.RECT), ("rcWork", w.RECT), ("dwFlags", w.DWORD),
    ]


def _title_bar(user32, hwnd: int) -> w.RECT:
    area = w.RECT()
    user32.GetWindowRect(hwnd, c.byref(area))
    area.bottom = min(area.bottom, area.top + 30)
    return area


def _usable_title_bar(user32, hwnd: int) -> Optional[w.RECT]:
    """The part of its title bar on a screen, or nothing if that's too little.

    It's moved by that, and a third of it is more than the three buttons.
    """

    bar = _title_bar(user32, hwnd)
    screen = _MonitorInfo(cbSize=c.sizeof(_MonitorInfo))
    monitor = user32.MonitorFromRect(c.byref(bar), 0)  # The one with most of it.
    if not monitor or not user32.GetMonitorInfoW(monitor, c.byref(screen)):
        return None
    room = screen.rcWork  # Without the taskbar.
    part = w.RECT(
        max(bar.left, room.left), max(bar.top, room.top),
        min(bar.right, room.right), min(bar.bottom, room.bottom),
    )
    if part.right - part.left <= 0 or part.bottom - part.top <= 0:
        return None
    if user32.IsZoomed(hwnd):
        return part  # Windows puts those a bit past the edges itself.
    enough = (
        3 * (part.right - part.left) >= bar.right - bar.left
        and 3 * (part.bottom - part.top) >= 2 * (bar.bottom - bar.top)
    )
    return part if enough else None


def _can_be_seen(user32, hwnd: int) -> bool:
    """Whether its title bar is on a screen, with no other window over all of it."""

    if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
        return False
    bar = _usable_title_bar(user32, hwnd)
    if bar is None:
        return False
    middle = (bar.top + bar.bottom) // 2
    return any(
        user32.GetAncestor(
            user32.WindowFromPoint(w.POINT(bar.left + (bar.right - bar.left) * part // 4, middle)),
            2,  # GA_ROOT
        ) == hwnd
        for part in (1, 2, 3)
    )


def come_to_the_front(window_class: str) -> bool:
    """Put this process's window of that class in front, wherever it was.

    Windows can add small windows of its own to a process, so not just any of
    them. Returns whether it can be seen now, because Windows can refuse.
    """

    try:
        user32 = load_system_dll("user32")
    except OSError:
        return False
    for name, result, arguments in (
        ("IsIconic", w.BOOL, (w.HWND,)),
        ("IsZoomed", w.BOOL, (w.HWND,)),
        ("GetForegroundWindow", w.HWND, ()),
        ("WindowFromPoint", w.HWND, (w.POINT,)),
        ("GetAncestor", w.HWND, (w.HWND, w.UINT)),
        ("SetForegroundWindow", w.BOOL, (w.HWND,)),
        ("ShowWindow", w.BOOL, (w.HWND, c.c_int)),
        ("GetClassNameW", c.c_int, (w.HWND, w.LPWSTR, c.c_int)),
        ("GetWindowRect", w.BOOL, (w.HWND, c.POINTER(w.RECT))),
        ("MonitorFromRect", w.HMONITOR, (c.POINTER(w.RECT), w.DWORD)),
        ("GetMonitorInfoW", w.BOOL, (w.HMONITOR, c.POINTER(_MonitorInfo))),
        ("SetWindowPos", w.BOOL, (w.HWND, w.HWND, c.c_int, c.c_int, c.c_int, c.c_int, w.UINT)),
    ):
        function = getattr(user32, name)
        function.restype = result
        function.argtypes = arguments
    seen = False
    for hwnd in own_windows(user32, hidden=True):
        name = c.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, name, 256)
        if name.value != window_class:
            continue
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        elif not user32.IsWindowVisible(hwnd):
            user32.ShowWindow(hwnd, 5)  # SW_SHOW
        if _usable_title_bar(user32, hwnd) is None:  # That screen was unplugged, for example.
            screen = _MonitorInfo(cbSize=c.sizeof(_MonitorInfo))
            nearest = user32.MonitorFromRect(c.byref(_title_bar(user32, hwnd)), 2)
            if user32.GetMonitorInfoW(nearest, c.byref(screen)):
                user32.SetWindowPos(hwnd, None, screen.rcWork.left, screen.rcWork.top, 0, 0, 0x15)
        user32.SetForegroundWindow(hwnd)
        if user32.GetForegroundWindow() != hwnd:
            # It may still go above the others, just without the keyboard: above all
            # and then no longer, without moving, resizing or activating it.
            user32.SetWindowPos(hwnd, _HWND_TOPMOST, 0, 0, 0, 0, 0x13)
            if not user32.SetWindowPos(hwnd, _HWND_NOTOPMOST, 0, 0, 0, 0, 0x13):
                continue  # Not done until it's out of the way of others again.
        seen = seen or _can_be_seen(user32, hwnd)
    return seen


def say_it_does_not_answer(text: str, title: str) -> None:
    """A plain Windows message, because this copy has no window of its own."""

    try:
        box = load_system_dll("user32").MessageBoxW
    except OSError:
        return
    box.argtypes = [w.HWND, w.LPCWSTR, w.LPCWSTR, w.UINT]
    box(None, text, title, 0x10040)  # Information, and in front.
