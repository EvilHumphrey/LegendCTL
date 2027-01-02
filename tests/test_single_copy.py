"""Only one LegendCTL runs for a data folder, and a second one shows the first."""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from ctypes import wintypes as w
from pathlib import Path
from unittest.mock import MagicMock, patch

import main_zd
from zd_app.i18n import set_locale, t
from zd_app.services import single_copy
from zd_app.services.single_copy import SingleCopy
from zd_app.storage.settings_store import saved_language
from zd_app.ui.app_shell import _DPG_SAFE_WINDOW_TITLE, AppShell


_ROOT = Path(__file__).resolve().parent.parent


class SingleCopyTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        patcher = patch.object(single_copy, "_let_others_come_to_the_front")
        self.let_others = patcher.start()
        self.addCleanup(patcher.stop)

    def _copy(self, folder: Path | None = None) -> SingleCopy:
        copy = SingleCopy(folder or self.folder)
        self.addCleanup(copy.close)
        return copy

    def _second(self, wait_s: float = 5.0):
        """Windows counts per thread who has it, so another copy needs its own."""

        answer: list[str] = []

        def claim() -> None:
            second = SingleCopy(self.folder)
            try:
                answer.append(second.claim(wait_s))
            finally:
                second.close()

        thread = threading.Thread(target=claim)
        thread.start()
        self.addCleanup(thread.join, 10.0)
        return thread, answer

    def _times_asked(self, copy: SingleCopy, *, works: bool = True) -> int:
        """How often it has to show itself now."""

        show = MagicMock(return_value=works)
        copy.show_if_asked(show)
        return show.call_count

    def _until_asked(self, copy: SingleCopy, *, works: bool = True) -> None:
        until = time.monotonic() + 5.0
        while not self._times_asked(copy, works=works):
            self.assertLess(time.monotonic(), until)
            time.sleep(0.005)

    def test_a_second_one_shows_the_first_and_closes(self) -> None:
        first = self._copy()
        self.assertEqual(first.claim(), "ours")
        self.assertEqual(self._times_asked(first), 0)

        thread, answer = self._second()
        self._until_asked(first)
        thread.join(5.0)

        self.assertEqual(answer, ["shown"])
        self.assertEqual(self._times_asked(first), 0)  # Once is enough.
        self.let_others.assert_called_once_with()

    def test_it_is_only_shown_when_the_first_one_says_so(self) -> None:
        first = self._copy()
        first.claim()
        thread, answer = self._second()
        self._until_asked(first, works=False)
        time.sleep(0.2)
        self.assertEqual(answer, [])
        self._until_asked(first)  # It tries again by itself.
        thread.join(5.0)
        self.assertEqual(answer, ["shown"])

    def test_one_that_gave_up_does_not_answer_for_the_next(self) -> None:
        first = self._copy()
        first.claim()
        early, gave_up = self._second(wait_s=0.3)
        time.sleep(0.1)
        late, waiting = self._second(wait_s=5.0)
        early.join(5.0)
        self.assertEqual(gave_up, ["no_answer"])
        time.sleep(0.2)
        self.assertEqual(waiting, [])
        self._until_asked(first)
        late.join(5.0)
        self.assertEqual(waiting, ["shown"])

    def test_an_answer_that_came_too_late_is_not_for_the_next(self) -> None:
        # The first one is slow: it shows itself for one that gave up meanwhile,
        # and by then the next one is asking.
        first = self._copy()
        first.claim()
        early, gave_up = self._second(wait_s=0.5)
        late: list = []

        def slow() -> bool:
            early.join(5.0)
            late.extend(self._second(wait_s=5.0))
            time.sleep(0.3)
            return True

        until = time.monotonic() + 5.0
        while not late:
            self.assertLess(time.monotonic(), until)
            first.show_if_asked(slow)
            time.sleep(0.005)
        time.sleep(0.3)
        self.assertEqual(gave_up, ["no_answer"])
        self.assertEqual(late[1], [])
        self._until_asked(first)  # This one is asked for itself.
        late[0].join(5.0)
        self.assertEqual(late[1], ["shown"])

    def test_it_stops_trying_when_nobody_waits_any_more(self) -> None:
        first = self._copy()
        first.claim()
        thread, answer = self._second(wait_s=0.5)
        self._until_asked(first, works=False)
        self.assertEqual(self._times_asked(first), 0)  # Not with every frame.
        thread.join(5.0)
        self.assertEqual(answer, ["no_answer"])
        time.sleep(single_copy.SHOW_AGAIN_S)
        self.assertEqual(self._times_asked(first), 0)

    def test_several_at_once_all_get_an_answer(self) -> None:
        first = self._copy()
        first.claim()
        others = [self._second(wait_s=8.0) for _ in range(4)]
        until = time.monotonic() + 8.0
        while any(thread.is_alive() for thread, _answer in others):
            self.assertLess(time.monotonic(), until)
            first.show_if_asked(lambda: True)
            time.sleep(0.005)
        self.assertEqual([answer for _thread, answer in others], [["shown"]] * 4)

    def test_asking_while_the_first_one_starts_is_not_lost(self) -> None:
        first = self._copy()
        first.claim()
        thread, answer = self._second()
        time.sleep(0.3)  # It asked, and the window is only ready now.
        self.assertEqual(answer, [])
        self.assertEqual(self._times_asked(first), 1)
        thread.join(5.0)
        self.assertEqual(answer, ["shown"])

    def test_without_a_way_to_ask_it_still_does_not_run_twice(self) -> None:
        first = self._copy()
        first.claim()
        for broken in ("CreateEventW", "SetEvent"):
            with self.subTest(broken):
                found: list[str] = []

                def claim(broken=broken, found=found) -> None:
                    second = SingleCopy(self.folder)
                    second._kernel32 = MagicMock(wraps=second._kernel32)
                    setattr(second._kernel32, broken, MagicMock(return_value=0))
                    found.append(second.claim(0.2))
                    second.close()

                thread = threading.Thread(target=claim)
                thread.start()
                thread.join(5.0)
                self.assertEqual(found, ["no_answer"])

    def test_it_takes_over_from_one_that_is_closing(self) -> None:
        first = self._copy()
        first.claim()
        thread, answer = self._second()
        time.sleep(0.1)
        self.assertEqual(answer, [])
        first.close()
        thread.join(5.0)
        self.assertEqual(answer, ["ours"])

    def test_one_that_does_not_answer(self) -> None:
        first = self._copy()
        first.claim()
        thread, answer = self._second(wait_s=0.2)
        thread.join(5.0)
        self.assertEqual(answer, ["no_answer"])
        self.assertEqual(self._times_asked(first), 0)  # Not a minute later.

    def test_a_crashed_one_is_not_in_the_way(self) -> None:
        # As if this one was already waiting for it.
        waiting = self._copy()
        waiting._running = waiting._kernel32.CreateMutexW(None, False, waiting._name)
        crashed = subprocess.run(
            [
                sys.executable, "-c",
                "import os, sys; from zd_app.services.single_copy import SingleCopy; "
                "ours = SingleCopy(sys.argv[1]).claim() == 'ours'; os._exit(7 if ours else 1)",
                str(self.folder),
            ],
            cwd=_ROOT, timeout=60,
        )
        self.assertEqual(crashed.returncode, 7)
        self.assertEqual(self._copy().claim(wait_s=0), "ours")

    def test_the_same_folder_by_another_name_and_another_folder(self) -> None:
        self._copy().claim()
        for folder, answer in (
            (Path(str(self.folder).upper()) / "x" / "..", "no_answer"),
            (self.folder / "other", "ours"),
        ):
            with self.subTest(folder=folder):
                found: list[str] = []
                thread = threading.Thread(
                    target=lambda: found.append(self._copy(folder).claim(wait_s=0))
                )
                thread.start()
                thread.join(5.0)
                self.assertEqual(found, [answer])

    def test_one_that_runs_as_administrator_or_cannot_be_checked(self) -> None:
        copy = self._copy()
        copy._kernel32 = MagicMock()
        copy._kernel32.CreateMutexW.return_value = None
        for error, answer in ((5, "as_admin"), (8, "cannot_tell")):
            with (
                self.subTest(error=error),
                patch.object(single_copy.c, "get_last_error", return_value=error),
            ):
                self.assertEqual(copy.claim(), answer)
        self.assertEqual(self._times_asked(copy), 0)


class StartTests(unittest.TestCase):
    def _main(self, claim: str):
        with (
            patch.object(main_zd, "SingleCopy") as copy,
            patch.object(main_zd, "_run", return_value=3) as run,
            patch.object(main_zd, "saved_language", return_value="en"),
            patch.object(main_zd, "say_it_does_not_answer") as say,
            patch.object(main_zd, "initialize_user_data_dir") as initialize,
        ):
            copy.return_value.claim.return_value = claim
            code = main_zd.main()
            copy.return_value.close.assert_called_once_with()
            initialize.assert_not_called()
        return code, run, say

    def test_only_the_first_one_starts(self) -> None:
        code, run, say = self._main("ours")
        self.assertEqual(code, 3)
        run.assert_called_once()
        say.assert_not_called()

        code, run, say = self._main("shown")
        self.assertEqual(code, 0)
        run.assert_not_called()
        say.assert_not_called()

    def test_it_says_so_if_the_first_one_cannot_be_shown(self) -> None:
        for claim, says in (
            ("no_answer", "couldn't be brought to the front"),
            ("as_admin", "as administrator"),
            ("cannot_tell", "couldn't check"),
        ):
            with self.subTest(claim):
                code, run, say = self._main(claim)
                self.assertEqual(code, 0)
                run.assert_not_called()
                self.assertIn(says, say.call_args.args[0])

    def test_it_only_looks_up_the_language_in_the_data_folder(self) -> None:
        self.addCleanup(set_locale, "en")
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "settings.json").write_text('{"language": "ko"}', encoding="utf-8")
            before = {path: path.read_bytes() for path in Path(folder).iterdir()}
            with (
                patch.dict(os.environ, {"ZDUL_DATA_DIR": folder}),
                patch.object(main_zd, "SingleCopy") as copy,
                patch.object(main_zd, "say_it_does_not_answer") as say,
                patch("zd_app.storage.settings_store.initialize_user_data_dir") as initialize,
            ):
                copy.return_value.claim.return_value = "no_answer"
                main_zd.main()
            initialize.assert_not_called()
            set_locale("ko")
            self.assertEqual(say.call_args.args[0], t("single_copy.no_answer"))
            self.assertEqual({path: path.read_bytes() for path in Path(folder).iterdir()}, before)

    def test_the_language_without_a_usable_settings_file(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            missing = Path(folder, "not there", "settings.json")
            self.assertEqual(saved_language(missing), "en")
            self.assertFalse(missing.parent.exists())
            for text in ("", "[]", "null", '{"language": []}', '{"language": "xx"}'):
                with self.subTest(text):
                    Path(folder, "settings.json").write_text(text, encoding="utf-8")
                    self.assertEqual(saved_language(Path(folder, "settings.json")), "en")

    def test_the_running_one_comes_to_the_front(self) -> None:
        for works in (True, False):
            shell = MagicMock()
            answers: list[bool] = []
            shell._show_if_asked = lambda show, answers=answers: answers.append(show())
            shell._drain_deferred_ui_calls.side_effect = StopIteration
            with (
                self.subTest(works=works),
                patch("zd_app.ui.app_shell.come_to_the_front", return_value=works) as front,
            ):
                with self.assertRaises(StopIteration):
                    AppShell._tick(shell)
                front.assert_called_once_with(_DPG_SAFE_WINDOW_TITLE)
                self.assertEqual(answers, [works])


class OwnWindowTests(unittest.TestCase):
    """With a real window, on whatever desktop the tests run on."""

    CLASS = "LegendCTLSingleCopyTest"

    def setUp(self) -> None:
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.user32.DefWindowProcW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
        self.user32.DefWindowProcW.restype = ctypes.c_ssize_t
        procedure = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)

        class WindowClass(ctypes.Structure):
            _fields_ = [
                ("style", w.UINT), ("lpfnWndProc", procedure), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", w.HINSTANCE), ("hIcon", w.HICON),
                ("hCursor", w.HANDLE), ("hbrBackground", w.HBRUSH), ("lpszMenuName", w.LPCWSTR),
                ("lpszClassName", w.LPCWSTR),
            ]

        self.procedure = procedure(self.user32.DefWindowProcW)
        kind = WindowClass(lpfnWndProc=self.procedure, lpszClassName=self.CLASS)
        self.assertTrue(self.user32.RegisterClassW(ctypes.byref(kind)))
        self.addCleanup(self.user32.UnregisterClassW, ctypes.c_wchar_p(self.CLASS), None)
        create = self.user32.CreateWindowExW
        create.restype = w.HWND
        create.argtypes = [
            w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID,
        ]
        self.create = create
        self.window = self._new_window(0)
        self.user32.WindowFromPoint.argtypes = [w.POINT]
        self.user32.WindowFromPoint.restype = w.HWND

    def _new_window(self, extra: int) -> int:
        window = self.create(
            extra, self.CLASS, "x", 0x00CF0000, 50, 50, 300, 200, None, None, None, None
        )
        self.assertTrue(window)
        self.addCleanup(self.user32.DestroyWindow, w.HWND(window))
        return window

    def _place(self) -> tuple[int, int, int, int]:
        area = w.RECT()
        self.user32.GetWindowRect(w.HWND(self.window), ctypes.byref(area))
        return area.left, area.top, area.right - area.left, area.bottom - area.top

    def test_it_comes_back_from_hidden_minimized_and_off_every_screen(self) -> None:
        window = w.HWND(self.window)

        def move_away() -> None:
            self.user32.ShowWindow(window, 4)
            self.user32.SetWindowPos(window, None, -30000, -30000, 300, 200, 0x14)

        def above_the_screen() -> None:
            self.user32.ShowWindow(window, 4)
            self.user32.SetWindowPos(window, None, 50, -150, 300, 200, 0x14)

        def both() -> None:
            move_away()
            self.user32.ShowWindow(window, 0)

        def half_of_the_title_bar() -> None:
            self.user32.ShowWindow(window, 4)
            self.user32.SetWindowPos(window, None, 50, -15, 300, 200, 0x14)

        def only_a_corner() -> None:
            left = self.user32.GetSystemMetrics(76)  # Of the leftmost screen.
            self.user32.ShowWindow(window, 4)
            self.user32.SetWindowPos(window, None, left - 260, 50, 300, 200, 0x14)

        for state, moves in (
            (lambda: self.user32.ShowWindow(window, 4), False),
            (lambda: self.user32.ShowWindow(window, 0), False),
            (lambda: self.user32.ShowWindow(window, 7), False),
            (move_away, True),
            (above_the_screen, True),
            (both, True),
            (half_of_the_title_bar, True),
            (only_a_corner, True),
        ):
            with self.subTest(getattr(state, "__name__", "")):
                self.user32.SetWindowPos(window, None, 50, 50, 300, 200, 0x14)
                state()
                self.assertTrue(single_copy.come_to_the_front(self.CLASS))
                self.assertTrue(self.user32.IsWindowVisible(window))
                self.assertFalse(self.user32.IsIconic(window))
                left, top, width, height = self._place()
                self.assertEqual((width, height), (300, 200))
                self.assertTrue(self.user32.MonitorFromPoint(w.POINT(left + 20, top + 10), 0))
                if not moves:
                    self.assertEqual((left, top), (50, 50))

    def _covered_by(self, other: int) -> bool:
        left, top, width, _height = self._place()
        return self.user32.WindowFromPoint(w.POINT(left + width // 2, top + 15)) == other

    def test_it_goes_above_the_others_if_windows_refuses_the_front(self) -> None:
        window = w.HWND(self.window)
        self.user32.ShowWindow(window, 4)
        above = self._new_window(0)
        for always_on_top, seen in ((False, True), (True, False)):
            with self.subTest(always_on_top=always_on_top):
                self.user32.ShowWindow(w.HWND(above), 4)
                self.user32.SetWindowPos(
                    w.HWND(above), w.HWND(-1 if always_on_top else 0), 0, 0, 0, 0, 0x13
                )
                self.assertTrue(self._covered_by(above))
                library = MagicMock(wraps=self.user32)
                library.SetForegroundWindow = MagicMock(return_value=0)
                library.GetForegroundWindow = MagicMock(return_value=above)
                with (
                    patch.object(single_copy, "load_system_dll", return_value=library),
                    patch.object(single_copy, "own_windows", return_value=[self.window]),
                ):
                    self.assertEqual(single_copy.come_to_the_front(self.CLASS), seen)
                self.assertEqual(self._covered_by(above), not seen)
                # And it doesn't stay above everything for good.
                self.assertFalse(self.user32.GetWindowLongW(window, -20) & 0x8)

    def test_other_windows_are_left_alone(self) -> None:
        self.user32.ShowWindow(w.HWND(self.window), 0)
        self.assertFalse(single_copy.come_to_the_front("LegendCTL"))
        self.assertFalse(self.user32.IsWindowVisible(w.HWND(self.window)))


if __name__ == "__main__":
    unittest.main()
