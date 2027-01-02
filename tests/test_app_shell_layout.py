"""The app's window: the menu, the page next to it, and the Apply bar under that."""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import dearpygui.dearpygui as dpg

from tests.r2_shell_test_helpers import make_shell
from zd_app.i18n import set_locale, t
from zd_app.ui import app_shell as app_shell_module
from zd_app.ui.app_shell import AppShell
from zd_app.ui.pages import frame
from zd_app.ui.pages.kit import _theme
from zd_app.ui.pages.page import SECTIONS

_PARTS = (frame.MENU_TAG, "content_region", frame.BAR_TAG)


class _WindowTestCase(unittest.TestCase):
    def setUp(self) -> None:
        set_locale("en")
        dpg.create_context()
        self.addCleanup(dpg.destroy_context)
        self.shell = make_shell(settings_service=MagicMock())
        self.shell._setup_theme()
        self.shell._build_ui()

    def click(self, item: int | str) -> None:
        dpg.get_item_callback(item)(item, None, dpg.get_item_user_data(item))

    def lit(self) -> list[str]:
        """The menu entries that are shown as open."""

        return [
            section for section in AppShell.NAV_SECTIONS
            if dpg.get_item_alias(dpg.get_item_theme(f"nav_{section}")) == _theme("menu.on")
        ]

    def tabs(self) -> dict[str, int]:
        """The buttons above a page that has others next to it, by page."""

        found, left = {}, [*dpg.get_item_children("content_region", 1)]
        while left:
            item = left.pop(0)
            if dpg.get_item_user_data(item) in AppShell.SCREEN_BUILDERS:
                found[dpg.get_item_user_data(item)] = item
            left += dpg.get_item_children(item, 1)
        return found


class MenuTests(_WindowTestCase):
    def test_every_page_is_behind_one_menu_entry(self) -> None:
        pages = [page for pages in AppShell.NAV_SECTIONS.values() for page in pages]
        self.assertEqual(sorted(pages), sorted([*SECTIONS, *AppShell.SCREEN_BUILDERS]))
        entries = [section for group in AppShell.MENU for section in group]
        self.assertEqual(entries, list(AppShell.NAV_SECTIONS))
        for section in entries:
            self.assertTrue(dpg.does_item_exist(f"nav_{section}"), section)

    def test_the_entry_of_the_open_page_is_lit(self) -> None:
        for section, pages in AppShell.NAV_SECTIONS.items():
            for page in pages:
                self.shell.switch_screen(page)
                self.assertEqual(self.lit(), [section], page)

    def test_pages_behind_one_entry_have_tabs(self) -> None:
        def on() -> list[str]:
            return [
                page for page, tab in self.tabs().items()
                if dpg.get_item_alias(dpg.get_item_theme(tab)) == _theme("segment.on")
            ]

        for section, pages in AppShell.NAV_SECTIONS.items():
            self.click(f"nav_{section}")
            self.assertEqual(self.shell.current_screen, pages[0])
            self.assertEqual(list(self.tabs()), list(pages) if len(pages) > 1 else [], section)
            self.assertEqual(on(), [pages[0]] if len(pages) > 1 else [], section)
        tab = self.tabs()["diagnostics"]
        self.assertEqual(dpg.get_item_label(tab), t("nav.diagnostics"))
        self.click(tab)
        self.assertEqual(self.shell.current_screen, "diagnostics")
        self.assertEqual(on(), ["diagnostics"])

    def test_an_entry_opens_the_page_that_was_open_last(self) -> None:
        self.shell.switch_screen("diagnostics")  # As a link does.
        self.click("nav_sticks")
        self.click("nav_help")
        self.assertEqual(self.shell.current_screen, "diagnostics")

    def test_the_open_page_isnt_made_again(self) -> None:
        for page in ("sticks", "diagnostics"):
            self.shell.switch_screen(page)
            with patch.object(self.shell, "rebuild_current_screen") as rebuild:
                self.click(f"nav_{self.shell._section(page)}")
                rebuild.assert_not_called()
                self.click("nav_lights")
                rebuild.assert_called_once()


class WindowTests(_WindowTestCase):
    def assert_only_the_page_can_scroll(self) -> None:
        for window in ("main_window", "content_region"):
            config = dpg.get_item_configuration(window)
            self.assertTrue(config["no_scrollbar"], window)
            self.assertTrue(config["no_scroll_with_mouse"], window)

    def test_its_parts_stay_when_another_page_opens(self) -> None:
        parts = [dpg.get_alias_id(part) for part in _PARTS]
        for page in ("sticks", "diagnostics", "about", "profiles"):
            self.shell.switch_screen(page)
            self.assertEqual([dpg.get_alias_id(part) for part in _PARTS], parts, page)
            self.assert_only_the_page_can_scroll()
            # Nothing of the page before is left.
            self.assertEqual(dpg.does_item_exist(frame.HERO_TAG), page in SECTIONS, page)
            self.assertEqual(dpg.does_item_exist(frame.BODY_TAG), page not in SECTIONS, page)

    def test_everything_can_be_made_again(self) -> None:
        before = dpg.get_alias_id("main_window")
        self.shell.switch_screen("about")
        self.shell.rebuild_full_ui()
        self.assertNotEqual(dpg.get_alias_id("main_window"), before)
        for part in _PARTS:
            self.assertEqual(
                dpg.get_item_alias(dpg.get_item_parent(part)), "main_window", part
            )
        self.assertEqual(self.lit(), ["help"])
        self.assert_only_the_page_can_scroll()

    def test_resizing_waits_for_the_next_frame(self) -> None:
        """The callback comes on another thread."""

        with patch.object(app_shell_module.dpg, "set_viewport_resize_callback") as bind:
            self.shell._bind_viewport_resize_callback()
        with patch.object(self.shell, "_resize_shell_layout") as resize:
            bind.call_args.args[0]("sender", None)
            resize.assert_not_called()
            self.shell._drain_resize_shell_layout()
            self.shell._drain_resize_shell_layout()
            resize.assert_called_once_with()


class RenderedLayoutTests(unittest.TestCase):
    def run_alone(self, test: str) -> None:
        done = subprocess.run(
            [
                sys.executable, "-m", "unittest",
                f"tests.isolated_app_shell_layout.IsolatedAppShellLayoutTest.{test}",
            ],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(done.returncode, 0, f"{done.stdout}\n{done.stderr}")

    def test_it_fills_the_window_at_every_size(self) -> None:
        """Also with a second line in the Apply bar, and nothing around the page scrolls."""

        self.run_alone("test_it_fills_the_window_at_every_size")

    def test_a_typed_number_counts_without_enter(self) -> None:
        self.run_alone("test_a_typed_number_counts_without_enter")

    def test_the_apply_bar_does_not_scroll(self) -> None:
        self.run_alone("test_the_apply_bar_does_not_scroll")


if __name__ == "__main__":
    unittest.main()
