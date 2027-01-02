"""The app's window in a real viewport, at several sizes.

Not found by unittest itself: ``test_app_shell_layout`` runs it in its own
process, because one process can only have one Dear PyGui window.
"""

from __future__ import annotations

import ctypes
import unittest
from ctypes import wintypes
from unittest.mock import MagicMock, patch

import dearpygui.dearpygui as dpg

from tests.r2_shell_test_helpers import make_shell
from tests.test_apply_changes import start
from zd_app.ui.fonts import bind_default_font, register_fonts
from zd_app.ui.pages import frame

_SIZES = ((1180, 760), (1480, 1040), (1920, 1040), (1180, 760))
_ONE_LINE = "1 change for profile 1."
_TWO_LINES = f"The last change didn't arrive.\n{_ONE_LINE}"


def _rect(item) -> tuple[int, int, int, int]:
    """Left, top, width and height, as they came out."""

    return (*map(round, dpg.get_item_pos(item)), *map(round, dpg.get_item_rect_size(item)))


class IsolatedAppShellLayoutTest(unittest.TestCase):
    def setUp(self) -> None:
        dpg.create_context()
        self.addCleanup(dpg.destroy_context)
        self.shell = shell = make_shell(settings_service=MagicMock())
        register_fonts()
        shell._setup_theme()
        bind_default_font("en")
        dpg.create_viewport(title="layout", width=1180, height=760)
        dpg.setup_dearpygui()
        shell._build_ui()
        shell._bind_viewport_resize_callback()
        shell.device_service.state.connection_state = "connected"
        shell._take_read(start(), shell.device_service.state.stable_identifier)
        dpg.show_viewport()

    def settle(self) -> None:
        """What the app does every frame, as far as it's about the layout."""

        for _ in range(3):
            for _ in range(3):
                dpg.render_dearpygui_frame()
                self.shell._drain_resize_shell_layout()
            self.shell.refresh_shell()

    def assert_it_fills_the_window(self) -> int:
        """Returns how high the Apply bar is."""

        width, height = dpg.get_viewport_client_width(), dpg.get_viewport_client_height()
        menu = frame.MENU_WIDTH
        bar = _rect(frame.BAR_TAG)[3]
        self.assertEqual(_rect("main_window"), (0, 0, width, height))
        self.assertEqual(_rect(frame.MENU_TAG), (0, 0, menu, height))
        self.assertEqual(_rect("content_region"), (menu, 0, width - menu, height - bar))
        self.assertEqual(_rect(frame.BAR_TAG), (menu, height - bar, width - menu, bar))
        for window in ("main_window", "content_region", frame.MENU_TAG):
            self.assert_it_cannot_scroll(window)
        return bar

    def assert_it_cannot_scroll(self, window: str) -> None:
        """Nothing in it is further than it reaches, or the mouse wheel does nothing there."""

        if not dpg.get_item_configuration(window)["no_scroll_with_mouse"]:
            self.assertLessEqual(dpg.get_x_scroll_max(window), 0.5, window)
            self.assertLessEqual(dpg.get_y_scroll_max(window), 0.5, window)
        self.assertEqual((dpg.get_x_scroll(window), dpg.get_y_scroll(window)), (0, 0), window)

    def page_width(self) -> int:
        if self.shell.open_page is None:
            return _rect(frame.BODY_TAG)[2] - frame._SCROLLBAR
        (column,) = dpg.get_item_children("page_scroll", 1)
        return _rect(column)[2]

    def test_it_fills_the_window_at_every_size(self) -> None:
        widths = set()
        for width, height in _SIZES:
            dpg.set_viewport_width(width)
            dpg.set_viewport_height(height)
            for page in ("sticks", "diagnostics"):
                with self.subTest(size=(width, height), page=page):
                    self.shell.switch_screen(page)
                    bars = []
                    for note in (_ONE_LINE, _TWO_LINES, _ONE_LINE):
                        with patch.object(self.shell, "note", return_value=(note, True)):
                            self.settle()
                            bars.append(self.assert_it_fills_the_window())
                    self.assertGreaterEqual(bars[1] - bars[0], 10)
                    self.assertEqual(bars[2], bars[0])
                    there = dpg.get_viewport_client_width() - frame.MENU_WIDTH
                    self.assertLessEqual(self.page_width(), frame.PAGE_WIDTH)
                    self.assertEqual(self.page_width(), frame.column_width(there))
                    widths.add(self.page_width())
        self.assertIn(frame.PAGE_WIDTH, widths)
        self.assertGreater(len(widths), 1, "the window never changed its size")

    def test_the_apply_bar_does_not_scroll(self) -> None:
        """Its buttons would go out of sight."""

        self.shell.switch_screen("sticks")
        self.settle()
        self.assert_it_cannot_scroll(frame.BAR_TAG)

    def test_a_typed_number_counts_without_enter(self) -> None:
        """A click somewhere else is enough, also if that's on Apply."""

        dpg.configure_app(manual_callback_management=True)
        self.shell.switch_screen("sticks")
        self.settle()
        box = "number.point.y"
        dpg.focus_item(box)
        self.settle()
        self.assertTrue(dpg.is_item_active(box))
        self.assertNotEqual(dpg.get_value(box), 12)
        user32 = ctypes.WinDLL("user32")
        user32.FindWindowW.restype = wintypes.HWND
        user32.PostMessageW.argtypes = (
            wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
        )
        window = user32.FindWindowW(None, "layout")
        for digit in "12":  # All of what was there is selected.
            user32.PostMessageW(window, 0x0102, ord(digit), 0)  # WM_CHAR
            self.settle()
        self.shell._run_clicks()
        self.assertEqual(self.shell.draft.changes(), [])
        dpg.focus_item(frame.READ_TAG)
        self.settle()
        self.shell._run_clicks()
        self.assertEqual(len(self.shell.draft.changes()), 1)
        self.assertEqual(dpg.get_value(box), 12)


if __name__ == "__main__":
    unittest.main()
