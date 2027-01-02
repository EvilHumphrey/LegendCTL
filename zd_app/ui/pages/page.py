"""One of the controller's pages on screen: the picture, and below it the settings.

Without settings to show, it says why. Nothing here talks to the controller.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager

import dearpygui.dearpygui as dpg

from zd_app.i18n import t
from zd_app.ui.pages import frame, settings
from zd_app.ui.pages.kit import Page, _theme
from zd_app.ui.pages.profiles import NAME_TAG, profiles
from zd_app.ui.typography import section_title

SECTIONS = ("profiles", "sticks", "triggers", "buttons", "rumble", "lights", "connection")
WITH_SIDES = ("sticks", "triggers")


class ControllerPage:
    """Built into ``parent``, which shows nothing else."""

    def __init__(self, shell, section: str, parent: int | str, size: tuple[int, int]) -> None:
        self._shell, self.section = shell, section
        self._width = 0
        self._shape: object = None
        self._page: Page | None = None
        self._refresh: Callable[[], None] | None = None
        with _inside(parent):
            self._hero = frame.Hero(
                shell, section, frame.section_name(section),
                sides=section in WITH_SIDES, profiles=section != "profiles",
            )
            with dpg.child_window(
                tag="page_scroll", width=-1, height=-1, border=False, always_use_window_padding=True
            ) as scroll:
                dpg.bind_item_theme(scroll, _theme("page"))
                self._column = dpg.add_child_window(width=100, border=False, auto_resize_y=True)
                dpg.bind_item_theme(self._column, _theme("normal"))
        self.resize(*size)

    def resize(self, width: int, window_height: int) -> None:
        self._hero.resize(width, window_height)
        wide = frame.column_width(width)
        if wide != self._width:
            self._width = wide
            dpg.configure_item(self._column, width=wide)
            self._fill()

    def refresh(self) -> None:
        """Show what the shell knows now. Called several times a second."""

        self._hero.refresh()
        if self._shape != self._shape_now():
            self._fill()
        elif self._refresh is not None:
            self._refresh()

    def sync(self) -> None:
        """Bring the controls in line with the draft, which changed elsewhere."""

        if self._shape != self._shape_now():
            self._fill()
        elif self._page is not None:
            self._page.sync()

    def show_colors(self) -> None:
        self._hero.draw()

    def _shape_now(self) -> object:
        draft = self._shell.draft
        if draft is None:
            return self._shell.edited_profile, self._shell.why_nothing()
        # A list of saved profiles doesn't depend on which settings were read.
        rows = self.section != "profiles" and draft.shape()
        return self._shell.edited_profile, self._shell.side, id(draft), rows

    def _fill(self) -> None:
        shell, draft = self._shell, self._shell.draft
        self._shape = self._shape_now()
        name = dpg.get_value(NAME_TAG) if dpg.does_item_exist(NAME_TAG) else ""
        dpg.delete_item(self._column, children_only=True)
        self._page = self._refresh = None
        with _inside(self._column):
            if draft is None:
                _say_why(shell)
                if self.section != "profiles":
                    return
            page = Page(draft, lambda: frame.refresh_bar(shell))
            if self.section == "profiles":
                self._refresh = profiles(page, shell, self._width)
                if dpg.does_item_exist(NAME_TAG):
                    dpg.set_value(NAME_TAG, name)
                return
            self._page = page
            build = getattr(settings, self.section)
            if self.section in WITH_SIDES:
                build(page, shell.side)
            elif self.section == "buttons":
                build(page, self._width)
            elif self.section == "connection":
                build(page, firmware=shell.firmware)
            else:
                build(page)


def _say_why(shell) -> None:
    title, about, can_read = shell.why_nothing()
    dpg.add_spacer(height=8)
    section_title(title)
    if about:
        dpg.add_text(about, wrap=0)
    if can_read:
        dpg.add_spacer(height=4)
        read = dpg.add_button(
            label=t("bar.read"), height=32, callback=lambda: shell.read_current_connection()
        )
        dpg.bind_item_theme(read, _theme("go"))
    dpg.add_spacer(height=8)


@contextmanager
def _inside(item: int | str):
    dpg.push_container_stack(item)
    try:
        yield
    finally:
        dpg.pop_container_stack()
