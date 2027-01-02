"""Profiles: the four on the controller, and the ones saved on this PC."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

import dearpygui.dearpygui as dpg

from zd_app.i18n import get_locale, t
from zd_app.services.settings_service import CONTROLLER_PROFILES
from zd_app.ui.fonts import font_for
from zd_app.ui.pages.kit import Page, _theme
from zd_app.ui.themes import COLORS
from zd_app.ui.typography import helper_text

CARD_HEIGHT = 136
_GAP = 10
NAME_TAG = "save_profile_name"
SAVE_TAG = "save_profile"
USE_TAG = "use_profile"
_MENU = "saved_profile_menu_"


def profiles(page: Page, shell, width: int) -> Callable[[], None]:
    """Returns what brings the cards in line with the controller."""

    page.heading(t("page.profiles.on_controller"))
    dpg.add_spacer(height=2)
    refresh = _cards(shell, width)
    for item in dpg.get_windows():  # A page that's made again doesn't take its menus along.
        if str(dpg.get_item_alias(item)).startswith(_MENU):
            dpg.delete_item(item)
    asking: list[int | str] = []  # Buttons that lead to a window of their own.
    page.heading(t("page.profiles.on_pc"))
    with page.rows():
        if shell.draft is not None:
            _save_row(page, shell)
        for place, profile in enumerate(shell.list_wrapper_profiles()):
            asking.append(_saved(page, shell, profile, f"{_MENU}{place}"))
        with page.row(t("page.profiles.import"), t("page.profiles.import.about")):
            asking.append(dpg.add_button(
                label=t("page.profiles.choose"), height=32, callback=lambda: shell.open_safe_import()
            ))
    if skipped := shell.wrapper_profiles_skipped_count():
        helper_text(t("page.profiles.skipped", count=skipped), wrap=0)

    def refresh_all() -> None:
        refresh()
        # Apply may have to ask something at the end, and only one window fits.
        for button in asking:
            dpg.configure_item(button, enabled=not shell.hid_busy)

    refresh_all()
    return refresh_all


def _cards(shell, width: int) -> Callable[[], None]:
    wide = (width - (CONTROLLER_PROFILES - 1) * _GAP) // CONTROLLER_PROFILES
    cards: list[tuple[int, int, int, list[int]]] = []
    semibold = font_for("h2", get_locale())
    with dpg.child_window(width=width, height=CARD_HEIGHT, border=False, no_scrollbar=True) as box:
        dpg.bind_item_theme(box, _theme("flush"))
        for number in range(1, CONTROLLER_PROFILES + 1):
            x = (number - 1) * (wide + _GAP)
            card = dpg.add_button(
                label="", tag=f"profile_card_{number}", pos=(x, 0), width=wide, height=CARD_HEIGHT,
                user_data=number, callback=lambda _s, _a, n: shell.edit_controller_profile(n),
            )
            dot = dpg.add_text("●", pos=(x + 14, 9), color=COLORS["success"])
            used = dpg.add_text("", pos=(x + 32, 9))
            name = dpg.add_text(t("status.config.slot", slot=number), pos=(x + 14, 33))
            if semibold is not None and dpg.does_item_exist(semibold):
                dpg.bind_item_font(name, semibold)
            lines = [helper_text("", pos=(x + 14, 58 + 22 * line)) for line in range(3)]
            cards.append((card, dot, used, lines))
    dpg.add_spacer(height=4)
    with dpg.group(horizontal=True, horizontal_spacing=14):
        use = dpg.add_button(
            tag=USE_TAG, label="", height=32, user_data=shell.edited_profile,
            # The one on the button, also if another was picked meanwhile.
            callback=lambda _s, _a, shown: shell.use_controller_profile(shown),
        )
        dpg.bind_item_theme(use, _theme("go"))
        with dpg.group():
            dpg.add_spacer(height=0)
            says = helper_text("")

    def refresh() -> None:
        shown, in_use, busy = shell.edited_profile, shell.profile_in_use, shell.hid_busy
        for number, (card, dot, used, lines) in enumerate(cards, start=1):
            dpg.bind_item_theme(card, _theme("card.on" if number == shown else "card"))
            dpg.configure_item(card, enabled=not busy)
            dpg.configure_item(dot, show=number == in_use)
            dpg.set_value(used, t("page.profiles.using") if number == in_use else "")
            for line, text in zip(lines, summary(shell.glance(number))):
                dpg.set_value(line, text)
        if in_use is None:
            which = "unchecked" if shell.will_ask_about_the_profile_in_use else "unknown"
        else:
            which = "same" if in_use == shown else "other"
        dpg.set_value(
            says, t(f"controller_profiles.status.{which}", used=in_use, edited=shown)
            if shell.has_controller else "",
        )
        dpg.configure_item(
            use, label=t("controller_profiles.use", number=shown), user_data=shown,
            show=in_use != shown and shell.has_controller, enabled=not busy,
        )

    refresh()
    return refresh


def summary(read) -> tuple[str, str, str]:
    """What a card says about a profile: three settings that tell them apart."""

    if read is None:
        return "", "", ""
    zones, rate = read.deadzones, read.polling_rate
    return (
        "" if read.step_size is None else t("page.profiles.step", step=read.step_size),
        "" if zones is None else t(
            "page.profiles.deadzones",
            left=f"{zones.left_center}/{zones.left_outer}%",
            right=f"{zones.right_center}/{zones.right_outer}%",
        ),
        "" if rate is None else f"{rate.name.removeprefix('HZ_')} Hz",
    )


def _save_row(page: Page, shell) -> None:
    def save() -> None:
        shell.save_draft_as(dpg.get_value(NAME_TAG))

    with page.row(
        t("page.profiles.save", number=shell.edited_profile), t("page.profiles.save.about")
    ):
        with dpg.group(horizontal=True, horizontal_spacing=10):
            dpg.add_input_text(
                tag=NAME_TAG, width=230, hint=t("page.profiles.name"), on_enter=True,
                callback=lambda: save(),
            )
            dpg.add_button(
                tag=SAVE_TAG, label=t("page.profiles.save_button"), height=32,
                callback=lambda: save(),
            )


def _saved(page: Page, shell, profile, menu: str) -> int | str:
    """Returns the button that opens its menu."""

    with page.row(profile.name, _when(profile)):
        with dpg.group(horizontal=True, horizontal_spacing=10):
            if shell.draft is not None:
                dpg.add_button(
                    label=t("page.profiles.load", number=shell.edited_profile), height=32,
                    user_data=profile.name,
                    callback=lambda _s, _a, name: shell.load_saved_profile(name),
                )
            more = dpg.add_button(
                label=t("page.profiles.more"), height=32, user_data=menu,
                callback=lambda _s, _a, menu: dpg.configure_item(menu, show=True),
            )
            with dpg.window(popup=True, show=False, autosize=True, min_size=(10, 10), tag=menu):
                if shell.draft is not None:
                    dpg.add_menu_item(
                        label=t("page.profiles.replace", number=shell.edited_profile),
                        user_data=profile.name,
                        callback=lambda _s, _a, name: shell.save_draft_as(name),
                    )
                dpg.add_menu_item(
                    label=t("footer.delete"), user_data=profile.name,
                    callback=lambda _s, _a, name: shell.confirm_delete_named_wrapper_profile(name),
                )
    return more


def _when(profile) -> str:
    try:
        when = datetime.fromisoformat(str(profile.last_modified_at or profile.created_at).replace("Z", "+00:00")).astimezone()
    except ValueError:
        return ""
    return t("page.profiles.saved", when=when.strftime("%Y-%m-%d %H:%M"))
