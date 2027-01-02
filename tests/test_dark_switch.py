"""Light and dark: the switch at the top, the setting behind it, and Windows' own."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

import dearpygui.dearpygui as dpg

from tests.r2_shell_test_helpers import make_shell
from zd_app.i18n import t
from zd_app.models import AppSettings
from zd_app.services import window_colors
from zd_app.ui import themes
from zd_app.ui.screens import preferences
from zd_app.ui.widgets import dark_switch


class DarkSwitchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.addCleanup(themes.use_palette, "dark")
        themes.use_palette("dark")
        self.windows = self._patch("zd_app.ui.app_shell.windows_is_dark", return_value=True)
        self.title_bar = self._patch("zd_app.ui.app_shell.set_title_bar")
        dpg.create_context()
        self.addCleanup(dpg.destroy_context)
        self.shell = make_shell(settings_service=MagicMock())
        self.shell._setup_theme()
        self.shell._build_ui()

    def _patch(self, target: str, **options) -> MagicMock:
        patcher = patch(target, **options)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def knob(self) -> float:
        return dpg.get_item_configuration(dark_switch.KNOB_TAG)["center"][0]

    def flip(self) -> None:
        handler = dpg.get_item_children(dark_switch.CLICK_TAG, 1)[0]
        dpg.get_item_configuration(handler)["callback"]()

    def test_it_flips_saves_and_leaves_the_page_alone(self) -> None:
        self.shell.switch_screen("settings")
        page = dpg.get_item_children("content_region", 1)
        right = self.knob()
        for picked, dark in (("light", False), ("dark", True)):
            self.flip()
            self.assertEqual(themes.is_dark(), dark)
            self.assertEqual(self.shell.settings.colors, picked)
            self.shell.settings_store.save.assert_called_with(self.shell.settings)
            self.title_bar.assert_called_with(dark)
            self.assertEqual(self.knob() == right, dark)
            self.assertEqual(
                dpg.get_value(preferences.COLORS_TAG), t(f"settings.app.colors.{picked}")
            )
            self.assertEqual(dpg.get_item_children("content_region", 1), page)

    def test_it_is_like_windows_until_one_is_picked(self) -> None:
        self.shell.device_service.refresh_state = MagicMock()
        now = [1000.0]
        self._patch("zd_app.ui.app_shell.time.time", side_effect=lambda: now[0])

        def later() -> None:
            now[0] += 3
            self.shell._tick()

        self.windows.return_value = False
        later()
        self.assertFalse(themes.is_dark())
        self.shell.update_colors("dark")
        later()
        self.assertTrue(themes.is_dark())
        self.shell.update_colors("system")
        self.assertFalse(themes.is_dark())

    def test_restoring_the_defaults_shows_them(self) -> None:
        self.flip()
        self.assertFalse(themes.is_dark())
        self.shell.restore_app_defaults()
        self.assertEqual(self.shell.settings.colors, "system")
        self.assertTrue(themes.is_dark())


class TheSettingTests(unittest.TestCase):
    def test_it_is_kept_and_nonsense_is_not(self) -> None:
        for saved, read in (
            ("light", "light"), ("dark", "dark"), ("system", "system"), ("pink", "system"),
            (None, "system"), (["dark"], "system"),
        ):
            with self.subTest(saved=saved):
                self.assertEqual(AppSettings.from_dict({"colors": saved}).colors, read)
        self.assertEqual(AppSettings.from_dict({}).colors, "system")
        self.assertEqual(AppSettings(colors="light").to_dict()["colors"], "light")


class WindowsTests(unittest.TestCase):
    def test_what_windows_says(self) -> None:
        for value, dark in ((0, True), (1, False)):
            with (
                patch.object(window_colors.winreg, "OpenKey"),
                patch.object(window_colors.winreg, "QueryValueEx", return_value=(value, 4)),
            ):
                self.assertEqual(window_colors.windows_is_dark(), dark)
        with patch.object(window_colors.winreg, "OpenKey", side_effect=FileNotFoundError):
            self.assertFalse(window_colors.windows_is_dark())

    def test_the_title_bar_of_every_window_is_asked_for(self) -> None:
        user32, dwmapi = MagicMock(), MagicMock()
        seen = []
        dwmapi.DwmSetWindowAttribute.side_effect = lambda hwnd, what, value, size: seen.append(
            (hwnd, what, value._obj.value, size)
        )
        with (
            patch.object(
                window_colors, "load_system_dll",
                side_effect={"user32": user32, "dwmapi": dwmapi}.__getitem__,
            ),
            patch.object(window_colors, "own_windows", return_value=[7, 8]),
        ):
            window_colors.set_title_bar(True)
            window_colors.set_title_bar(False)
        self.assertEqual(seen, [(7, 20, 1, 4), (8, 20, 1, 4), (7, 20, 0, 4), (8, 20, 0, 4)])
        with patch.object(window_colors, "load_system_dll", side_effect=OSError):
            window_colors.set_title_bar(True)


if __name__ == "__main__":
    unittest.main()
