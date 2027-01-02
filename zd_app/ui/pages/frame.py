"""What's around a page: the menu, the picture with the title, and the Apply bar.

It looks like the website's. Everything here only shows the shell's state and
calls it back.
"""

from __future__ import annotations

from collections.abc import Callable

import dearpygui.dearpygui as dpg

from zd_app.i18n import get_locale, t
from zd_app.services.settings_service import CONTROLLER_PROFILES
from zd_app.ui import themes
from zd_app.ui.fonts import font_for
from zd_app.ui.pages.kit import _theme, segments
from zd_app.ui.pictures import picture
from zd_app.ui.themes import COLORS
from zd_app.ui.widgets import dark_switch

MENU_WIDTH = 208
MARGIN = 32  # Left and right of a page.
PAGE_WIDTH = 1184  # What's on a page doesn't get wider than this.
_SCROLLBAR = 14
TABS_HEIGHT = 52
MENU_TAG = "menu"
HERO_TAG = "hero"
BAR_TAG = "apply_bar"
NOTE_TAG = "apply_bar_note"
APPLY_TAG = "apply_bar_apply"
DISCARD_TAG = "apply_bar_discard"
READ_TAG = "apply_bar_read"
DETAILS_TAG = "apply_bar_details"
CHANGES_TAG = "apply_bar_changes"
PROFILE_TAG = "hero_profile"
BODY_TAG = "page_body"

_NAMES = {
    "test": "nav.stick_check", "backups": "nav.backups", "settings": "nav.settings",
    "help": "nav.help",
}
_ENTRY_HEIGHT = 36
_BAR_HEIGHT = 54
_PICKER_WIDTH = 190
_WIDEST = 8000  # Wider than any window.
_BAR_ROW = "apply_bar_row"
_PLAIN_SWITCH = "plain_page_switch"
# Of a picture of the controller.
_PICTURE_WIDTH, _PICTURE_HEIGHT = 1072, 300


def _use_font(item: int | str, purpose: str) -> None:
    font = font_for(purpose, get_locale())
    if font is not None and dpg.does_item_exist(font):
        dpg.bind_item_font(item, font)


# -- menu ---------------------------------------------------------------------


def column_width(width: int) -> int:
    """How wide what's on a page is, when there's ``width`` next to the menu."""

    return max(min(PAGE_WIDTH, width - 2 * MARGIN - _SCROLLBAR), 1)


def section_name(section: str) -> str:
    return t(_NAMES.get(section, f"page.{section}"))


def build_menu(shell) -> None:
    with dpg.child_window(
        tag=MENU_TAG, width=MENU_WIDTH, height=-1, border=False, no_scrollbar=True
    ):
        dpg.bind_item_theme(MENU_TAG, _theme("menu"))
        _use_font(dpg.add_text(t("status.app_name"), pos=(20, 13)), "h2")
        y = 50
        for group in shell.MENU:
            if group is not shell.MENU[0]:
                with dpg.group(pos=(20, y + 8)), dpg.drawlist(width=MENU_WIDTH - 40, height=1):
                    dpg.draw_line((0, 0), (MENU_WIDTH - 40, 0), color=COLORS["border.subtle"])
                y += 18
            for section in group:
                dpg.add_button(
                    tag=f"nav_{section}",
                    label=section_name(section),
                    pos=(10, y),
                    width=MENU_WIDTH - 20,
                    height=_ENTRY_HEIGHT - 2,
                    user_data=section,
                    callback=shell._open_section_callback,
                )
                if (icon := picture(f"i-{section}")) is not None:
                    dpg.add_image(
                        icon, tag=f"nav_icon_{section}", pos=(20, y + 8), width=18, height=18
                    )
                y += _ENTRY_HEIGHT
        with dpg.group(horizontal=True, horizontal_spacing=8, pos=(20, y + 14)):
            dpg.add_text("●", tag="connection_dot", color=COLORS["text.muted"])
            dpg.add_text("", tag="connection_text", wrap=MENU_WIDTH - 30)


def refresh_menu(shell, active: str) -> None:
    for section in (section for group in shell.MENU for section in group):
        if not dpg.does_item_exist(f"nav_{section}"):
            continue
        on = section == active
        dpg.bind_item_theme(f"nav_{section}", _theme("menu.on" if on else "menu.off"))
        if dpg.does_item_exist(f"nav_icon_{section}"):
            dpg.configure_item(
                f"nav_icon_{section}", tint_color=COLORS["on.accent" if on else "text.primary"]
            )


# -- picture ------------------------------------------------------------------


def hero_height(window_height: int) -> int:
    return max(170, min(_PICTURE_HEIGHT, round(window_height * 0.36)))


class Hero:
    """The controller, turned to what the page is about, with the page's title on it."""

    def __init__(self, shell, view: str, title: str, *, sides: bool, profiles: bool) -> None:
        self._shell, self._view, self._sides = shell, view, sides
        self._syncs: list[Callable[[], None]] = []
        self.size = (0, 0)
        self._shown_side = shell.side
        with dpg.child_window(
            tag=HERO_TAG, width=-1, height=_PICTURE_HEIGHT, border=False, no_scrollbar=True,
            no_scroll_with_mouse=True,
        ):
            dpg.bind_item_theme(HERO_TAG, _theme("flush"))
            self._picture = dpg.add_group()
            with dpg.group(horizontal=True, horizontal_spacing=20) as self._title_row:
                _use_font(dpg.add_text(title, tag="hero_title"), "title")
                if sides:
                    with dpg.group():
                        dpg.add_spacer(height=0)
                        self._syncs.append(
                            segments(
                                [("left", t("page.left")), ("right", t("page.right"))],
                                lambda: shell.side, shell.pick_side, width=150,
                            )
                        )
            self._profiles = None
            if profiles:
                self._profiles = dpg.add_combo(
                    tag=PROFILE_TAG, width=_PICKER_WIDTH,
                    callback=lambda _s, label: shell.edit_controller_profile(
                        profile_names(shell).index(label) + 1
                    ),
                )
            with dpg.group() as self._switch:
                dark_switch.build(shell)
        self.refresh()

    def resize(self, width: int, window_height: int) -> None:
        size = (max(width, 1), hero_height(window_height))
        if size == self.size:
            return
        self.size = size
        width, height = size
        dpg.configure_item(HERO_TAG, height=height)
        dpg.set_item_pos(self._title_row, (MARGIN, height - 54))
        dpg.set_item_pos(self._switch, (width - MARGIN - dark_switch.WIDTH, 14))
        if self._profiles is not None:
            dpg.set_item_pos(
                self._profiles, (MARGIN + column_width(width) - _PICKER_WIDTH, height - 48)
            )
        self.draw()

    def draw(self) -> None:
        """Images and not a drawlist, which would take the clicks on what's over it."""

        dpg.delete_item(self._picture, children_only=True)
        self._shown_side = self._shell.side
        view = f"sticks-{self._shell.side}" if self._view == "sticks" else self._view
        drawn = picture(f"{'dark' if themes.is_dark() else 'light'}-{view}")
        if drawn is None:
            return
        width, height = self.size
        wide = round(_PICTURE_WIDTH * height / _PICTURE_HEIGHT)
        edge = 1 / _PICTURE_WIDTH
        if width <= wide:  # The left of it is cut off.
            parts = [(0, width, 1 - width / wide, 1)]
        else:  # The background goes on to both sides.
            left = (width - wide) // 2
            right = left + wide
            parts = [(0, left, 0, edge), (left, wide, 0, 1), (right, width - right, 1 - edge, 1)]
        for x, part, start, end in parts:
            if part > 0:
                dpg.add_image(
                    drawn, pos=(x, 0), width=part, height=height, uv_min=(start, 0),
                    uv_max=(end, 1), parent=self._picture,
                )

    def refresh(self) -> None:
        for sync in self._syncs:
            sync()
        if self._sides and self._shown_side != self._shell.side:
            self.draw()
        if self._profiles is not None:
            names = profile_names(self._shell)
            dpg.configure_item(self._profiles, items=names, enabled=not self._shell.hid_busy)
            dpg.set_value(self._profiles, names[self._shell.edited_profile - 1])


def profile_names(shell) -> list[str]:
    used = shell.profile_in_use
    return [
        t("page.profiles.in_use", number=number)
        if number == used
        else t("status.config.slot", slot=number)
        for number in range(1, CONTROLLER_PROFILES + 1)
    ]


# -- Apply bar ----------------------------------------------------------------


def build_bar(shell) -> None:
    with dpg.child_window(tag=BAR_TAG, auto_resize_y=True, border=False, no_scrollbar=True,
        no_scroll_with_mouse=True, always_use_window_padding=True,
    ):
        dpg.bind_item_theme(BAR_TAG, _theme("bar"))
        with dpg.group(pos=(0, 0)), dpg.drawlist(width=_WIDEST, height=1):
            dpg.draw_line((0, 0), (_WIDEST, 0), color=COLORS["border.subtle"])
        with dpg.table(tag=_BAR_ROW, header_row=False, policy=dpg.mvTable_SizingFixedFit):
            dpg.add_table_column(width_stretch=True)
            dpg.add_table_column(width_fixed=True)
            with dpg.table_row():
                with dpg.group():
                    dpg.add_spacer(height=0)
                    dpg.add_text("", tag=NOTE_TAG, wrap=0)
                with dpg.group(horizontal=True, horizontal_spacing=10):
                    dpg.add_spacer(width=6)
                    for tag, label, act in (
                        (DETAILS_TAG, t("apply.readback.details_action"), shell.show_apply_details),
                        (READ_TAG, t("bar.read"), shell.read_current_connection),
                        (CHANGES_TAG, t("bar.show"), shell.show_changes),
                        (DISCARD_TAG, t("bar.discard"), shell.discard_changes),
                        (APPLY_TAG, t("bar.apply"), shell.apply_changes),
                    ):
                        dpg.add_button(
                            tag=tag, label=label, height=32, callback=lambda _s, _a, act: act(),
                            user_data=act,
                        )
        dpg.bind_item_theme(APPLY_TAG, _theme("go"))


def refresh_bar(shell) -> None:
    if not dpg.does_item_exist(BAR_TAG):
        return
    draft, busy = shell.draft, shell.hid_busy
    changes = len(draft.changes()) if draft is not None else 0
    note, strong = shell.note()
    dpg.configure_item(NOTE_TAG, color=COLORS["text.primary" if strong else "text.secondary"])
    dpg.set_value(NOTE_TAG, note)
    dpg.configure_item(DETAILS_TAG, show=shell.has_apply_details())
    dpg.configure_item(READ_TAG, show=not changes, enabled=not busy)
    for tag in (CHANGES_TAG, DISCARD_TAG, APPLY_TAG):
        dpg.configure_item(tag, show=bool(changes), enabled=not busy)


def resize_bar(width: int) -> None:
    dpg.configure_item(BAR_TAG, width=width)
    dpg.configure_item(_BAR_ROW, width=column_width(width))


def bar_height() -> int:
    """How high the bar came out. It's only known once it was on screen."""

    height = dpg.get_item_rect_size(BAR_TAG)[1] if dpg.does_item_exist(BAR_TAG) else 0
    return height or _BAR_HEIGHT


# -- connection ---------------------------------------------------------------

_STATUS = {
    "Disconnected": ("status.state.disconnected", "text.muted"),
    "Connected": ("status.state.connected", "success"),
    "Ready": ("status.state.ready", "success"),
    "Read Failed": ("status.state.read_failed", "warning"),
    "Apply Failed": ("status.state.apply_failed", "warning"),
    "Apply Unclear": ("status.state.apply_unclear", "warning"),
}


def refresh_connection(shell) -> None:
    if not dpg.does_item_exist("connection_text"):
        return
    status = shell.device_service.state.sync_status
    key, role = _STATUS.get(status, ("", "text.muted"))
    dpg.configure_item("connection_dot", color=COLORS[role])
    dpg.set_value("connection_text", t(key) if key else status)


# -- other pages --------------------------------------------------------------


def build_plain_page(shell, pages: tuple[str, ...], builders: dict[str, Callable]) -> None:
    """A page without the picture. Those behind the same menu entry are tabs at the top."""

    with dpg.child_window(
        parent="content_region", width=-1, height=TABS_HEIGHT, border=False, no_scrollbar=True
    ) as top:
        dpg.bind_item_theme(top, _theme("flush"))
        if len(pages) > 1:
            segments(
                [(page, t(f"nav.{page}")) for page in pages], lambda: shell.current_screen,
                shell.switch_screen, width=170 * len(pages), pos=(MARGIN, 10),
            )()
        with dpg.group(tag=_PLAIN_SWITCH):
            dark_switch.build(shell)
    with dpg.child_window(
        parent="content_region", width=-1, height=-1, border=False, no_scrollbar=True,
        always_use_window_padding=True,
    ) as around:
        dpg.bind_item_theme(around, _theme("page"))
        with dpg.child_window(tag=BODY_TAG, width=-1, height=-1, border=False, no_scrollbar=True):
            dpg.bind_item_theme(BODY_TAG, _theme("normal"))
    builders[shell.current_screen](shell, BODY_TAG)
    resize_plain_page(shell._content_size()[0])


def resize_plain_page(width: int) -> None:
    if dpg.does_item_exist(_PLAIN_SWITCH):
        dpg.set_item_pos(_PLAIN_SWITCH, (width - MARGIN - dark_switch.WIDTH, 14))
        dpg.configure_item(BODY_TAG, width=column_width(width) + _SCROLLBAR)
