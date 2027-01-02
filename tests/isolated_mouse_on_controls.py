"""Real-window check that the mouse reaches every control.

Runs outside unittest discovery (no ``test_`` prefix), in a process of its own,
from ``test_pages``. The other tests call what a control does without the mouse,
so they can't see that something drawn under or over it takes the click.

The mouse is only told to this window. The real one stays where it is.
"""

from __future__ import annotations

import ctypes
import os
import unittest
from ctypes import wintypes

import dearpygui.dearpygui as dpg

from tests.test_pages import _PagesTestCase
from zd_app.ui import themes
from zd_app.ui.app_shell import AppShell
from zd_app.ui.fonts import bind_default_font, register_fonts
from zd_app.ui.widgets import dark_switch

MOVE, DOWN, UP = 0x0200, 0x0201, 0x0202
# The real mouse over the title bar, and leaving that or the window.
ELSEWHERE = (0x00A0, 0x02A2, 0x02A3)
CONTROLS = (
    "mvButton", "mvCheckbox", "mvColorEdit", "mvCombo", "mvInputInt", "mvInputText", "mvSliderInt",
)
SIZE = (1280, 800)
MIDDLE = 520  # Halfway between the picture and the Apply bar.
user32 = ctypes.WinDLL("user32")
_PROC = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
)
user32.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
user32.SetWindowLongPtrW.argtypes = (wintypes.HWND, ctypes.c_int, ctypes.c_void_p)
user32.SetWindowLongPtrW.restype = ctypes.c_void_p
user32.CallWindowProcW.argtypes = (ctypes.c_void_p, *_PROC._argtypes_)
user32.CallWindowProcW.restype = ctypes.c_ssize_t


class IsolatedMouseOnControlsTest(_PagesTestCase):
    held = False  # The left button.
    at = None  # Where the mouse is, as Windows writes it.

    @classmethod
    def setUpClass(cls) -> None:
        """The window makes its own context."""

    def setUp(self) -> None:
        dpg.create_context()
        self.addCleanup(dpg.destroy_context)
        dpg.configure_app(manual_callback_management=True)
        super().setUp()
        register_fonts()
        self.shell._setup_theme()
        bind_default_font("en")
        self.shell._build_ui()
        dpg.create_viewport(title="Mouse on controls", width=SIZE[0], height=SIZE[1], vsync=False)
        dpg.setup_dearpygui()
        dpg.show_viewport()
        self.frames(5)
        self.window = self._find_window()
        # Windows also says where the real mouse is, which would move this one.
        self._proc = _PROC(
            lambda window, message, held, at: 0
            if message in ELSEWHERE or (message == MOVE and at != self.at)
            else user32.CallWindowProcW(before, window, message, held, at)
        )
        before = user32.SetWindowLongPtrW(
            self.window, -4, ctypes.cast(self._proc, ctypes.c_void_p)
        )
        self.addCleanup(user32.SetWindowLongPtrW, self.window, -4, before)
        self.shell._resize_shell_layout()
        self.frames(5)

    def _find_window(self) -> int:
        found = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def look(window, _):
            process, size = wintypes.DWORD(), wintypes.RECT()
            user32.GetWindowThreadProcessId(window, ctypes.byref(process))
            user32.GetClientRect(window, ctypes.byref(size))
            if process.value == os.getpid() and size.right > 400:
                found.append(window)
            return True

        user32.EnumWindows(look, 0)
        self.assertEqual(len(found), 1)
        return found[0]

    def frames(self, count: int) -> None:
        for _ in range(count):
            dpg.render_dearpygui_frame()
            self.shell._run_clicks()

    def mouse(self, message: int, at: tuple[float, float]) -> None:
        held = int(message == DOWN or (message == MOVE and self.held))
        self.held = bool(held)
        x, y = (int(part) for part in at)
        self.at = (y << 16) | x
        user32.PostMessageW(self.window, message, held, self.at)
        self.frames(2 if message == DOWN else 1)

    def click(self, at: tuple[float, float]) -> None:
        for message in (MOVE, DOWN, UP):
            self.mouse(message, at)

    def drag(self, start: tuple[float, float], end: tuple[float, float]) -> None:
        self.mouse(MOVE, start)
        self.mouse(DOWN, start)
        self.mouse(MOVE, end)
        self.mouse(UP, end)

    def place(self, item: int | str, across: float = 0.5) -> tuple[float, float]:
        (left, top), (right, bottom) = dpg.get_item_rect_min(item), dpg.get_item_rect_max(item)
        return left + (right - left) * across, (top + bottom) / 2

    def go_to(self, page: str) -> None:
        self.shell.switch_screen(page)
        self.frames(20)  # Boxes that fit what's in them take a few.

    def into_view(self, item: int | str) -> None:
        """Scroll until it isn't behind the picture or the Apply bar."""

        boxes, parent = [], dpg.get_item_parent(item)
        while parent:
            above, kind = dpg.get_item_parent(parent), dpg.get_item_type(parent)
            if kind == "mvAppItemType::mvTab" and dpg.get_value(above) != parent:
                dpg.set_value(above, parent)
                self.frames(4)
            if kind == "mvAppItemType::mvChildWindow":
                boxes.append(parent)
            parent = above
        for box in reversed(boxes):
            most, down = dpg.get_y_scroll_max(box), 0
            while not any(dpg.get_item_rect_size(item)) and down < most:  # Never on screen yet.
                down = min(down + 300, most)
                dpg.set_y_scroll(box, down)
                self.frames(3)
            if abs(away := self.place(item)[1] - MIDDLE) > 150:
                dpg.set_y_scroll(box, max(0, min(most, dpg.get_y_scroll(box) + away)))
                self.frames(3)

    def test_the_mouse(self) -> None:
        # One test, since a second real window in a process can crash Dear PyGui.
        for check in (
            self.a_slider_goes_where_it_is_pulled,
            self.a_point_of_the_curve_goes_where_it_is_pulled,
            self.the_switches_turn_with_a_click,
            self.every_control_gets_the_mouse,
            self.a_profile_can_be_picked_on_the_picture,
        ):
            with self.subTest(check.__name__):
                check()

    def every_control_gets_the_mouse(self) -> None:
        missed, tried = [], set()
        self.draft.put("step_size", 1)  # Or there's nothing to apply.
        for page in (page for pages in AppShell.NAV_SECTIONS.values() for page in pages):
            self.go_to(page)
            # The menu and the Apply bar stay, so once is enough for those.
            where = "content_region" if tried else "main_window"
            for kind in CONTROLS:
                for item in self.items(kind, where):
                    about = dpg.get_item_configuration(item)
                    if not (about["show"] and about["enabled"]):
                        continue
                    self.into_view(item)
                    at = self.place(item)
                    self.mouse(MOVE, at)
                    self.mouse(DOWN, at)
                    if dpg.is_item_active(item):
                        tried.add(kind)
                    else:
                        missed.append((page, kind, dpg.get_item_alias(item), about["label"], at))
                    # Let go somewhere else, so nothing is done.
                    self.mouse(MOVE, (2, 2))
                    self.mouse(UP, (2, 2))
        self.assertEqual(missed, [], "\n".join(map(str, missed)))
        self.assertEqual(tried, set(CONTROLS) - {"mvCheckbox"})

    def a_slider_goes_where_it_is_pulled(self) -> None:
        self.go_to("rumble")
        slider = self.items("mvSliderInt")[0]
        self.drag(self.place(slider, 0.5), self.place(slider, 0.98))
        self.assertEqual(dpg.get_value(slider), 100)
        self.assertEqual(self.draft.get("vibration").left_grip_strength, 100)

    def a_point_of_the_curve_goes_where_it_is_pulled(self) -> None:
        self.go_to("sticks")
        plot = self.items("mvPlot")[0]
        self.into_view(plot)
        before = self.draft.get("sensitivity_left_8point")
        (left, top), (right, bottom) = dpg.get_item_rect_min(plot), dpg.get_item_rect_max(plot)

        def on_screen(x: float, y: float) -> tuple[float, float]:
            # The axes go from -4 to 104, and there's some room around them.
            edge = 10
            return (
                left + edge + (right - left - 2 * edge) * (x + 4) / 108,
                bottom - edge - (bottom - top - 2 * edge) * (y + 4) / 108,
            )

        self.drag(on_screen(before[4].x, before[4].y), on_screen(before[4].x, before[4].y + 12))
        after = self.draft.get("sensitivity_left_8point")
        self.assertGreater(after[4].y, before[4].y + 5)
        self.assertEqual(after[:4] + after[5:], before[:4] + before[5:])

    def the_switches_turn_with_a_click(self) -> None:
        self.go_to("sticks")
        before = self.draft.get("axis_inversion_left")
        switch = next(
            box for box in self.items("mvGroup")
            if str(dpg.get_item_info(box)["handlers"] or "")
            and dpg.get_item_alias(box) != dark_switch.TAG
        )
        self.into_view(switch)
        self.click(self.place(switch))
        self.assertNotEqual(self.draft.get("axis_inversion_left"), before)
        dark = themes.is_dark()
        self.click(self.place(dark_switch.TAG))
        self.shell._show_wanted_colors()
        self.assertNotEqual(themes.is_dark(), dark)

    def a_profile_can_be_picked_on_the_picture(self) -> None:
        self.go_to("triggers")
        self.click(self.place("hero_profile"))
        self.frames(3)
        across, bottom = self.place("hero_profile", 0.3)[0], dpg.get_item_rect_max("hero_profile")[1]
        before = self.shell.edited_profile
        self.assertEqual(before, 1)
        self.click((across, bottom + 50))  # The second or third in the list.
        self.assertIn(self.shell.edited_profile, (2, 3))


if __name__ == "__main__":
    unittest.main()
