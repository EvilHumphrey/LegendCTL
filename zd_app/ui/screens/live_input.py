"""What Windows gets from the controller right now: sticks, triggers and buttons.

It only reads what every game can read (XInput), and nothing is kept.
"""

from __future__ import annotations

import dearpygui.dearpygui as dpg

from zd_app.i18n import t
from zd_app.services.xinput_poll_service import XInputSnapshot
from zd_app.ui.components import card
from zd_app.ui.pages.settings import BUTTON_ORDER
from zd_app.ui.themes import COLORS
from zd_app.ui.typography import helper_text, screen_title, section_title

ROOT = "live_input_root"
STATE_TAG = "live_input_state"
PLAYER_TAG = "live_input_player"
SIDES = ("left", "right")
# XInput gives the triggers as an amount, and they have bars of their own.
BUTTONS = tuple(button for button in BUTTON_ORDER if button.name not in ("LT", "RT"))

_SLOTS = 4
_BOX, _REACH = 200, 92  # A stick's drawing, and how far its dot goes.
_MIDDLE = _BOX // 2
_TRIGGER_WIDTH, _TRIGGER_HEIGHT = 220, 10
_CHIP_WIDTH, _CHIP_HEIGHT, _CHIP_GAP, _CHIPS_IN_A_ROW = 104, 34, 8, 7
_CLEAR = (0, 0, 0, 0)


def build(shell, parent: int | str) -> None:
    service = shell.xinput_poll_service
    service.start()
    with dpg.child_window(
        parent=parent, tag=ROOT, autosize_x=True, autosize_y=True, border=False
    ):
        screen_title(t("nav.live_input"))
        helper_text(t("live_input.about"), wrap=0)
        dpg.add_spacer(height=8)
        with dpg.group(horizontal=True, horizontal_spacing=12):
            names = [t("live_input.auto")] + [
                t("live_input.player", number=slot + 1) for slot in range(_SLOTS)
            ]
            picked = service.active_slot if service.selection_mode == "manual" else None
            dpg.add_combo(
                tag=PLAYER_TAG, items=names, width=170,
                default_value=names[0 if picked is None else picked + 1],
                callback=lambda _s, name: _pick(service, names.index(name)),
            )
            dpg.add_text("", tag=STATE_TAG)
        dpg.add_spacer(height=10)
        with card(fit=True), dpg.table(
            header_row=False, policy=dpg.mvTable_SizingStretchSame
        ):
            for _ in SIDES:
                dpg.add_table_column()
            with dpg.table_row():
                for side in SIDES:
                    with dpg.group():
                        _build_side(side)
        dpg.add_spacer(height=10)
        with card(fit=True):
            section_title(t("page.buttons"))
            dpg.add_spacer(height=4)
            _build_buttons()
    _show(service.get_snapshot())


def refresh(shell) -> None:
    """Called every frame. Stops reading once the page is gone."""

    service = shell.started_xinput_poll_service
    if service is None:
        return
    if dpg.does_item_exist(ROOT):
        _show(service.get_snapshot())
    else:
        service.stop()


def _pick(service, entry: int) -> None:
    if entry:
        service.select_slot(entry - 1)
    else:
        service.select_auto()


def _tag(name: str, part: str) -> str:
    return f"live_input_{name}_{part}"


def _build_side(side: str) -> None:
    section_title(t(f"live_input.{side}_stick"))
    with dpg.group(horizontal=True, horizontal_spacing=20):
        with dpg.drawlist(width=_BOX, height=_BOX):
            center, line = (_MIDDLE, _MIDDLE), COLORS["border.subtle"]
            dpg.draw_circle(center, _REACH, color=COLORS["border.strong"], thickness=1.5)
            dpg.draw_circle(center, _REACH / 2, color=line)
            dpg.draw_line((_MIDDLE - _REACH, _MIDDLE), (_MIDDLE + _REACH, _MIDDLE), color=line)
            dpg.draw_line((_MIDDLE, _MIDDLE - _REACH), (_MIDDLE, _MIDDLE + _REACH), color=line)
            dpg.draw_line(
                center, center, tag=_tag(side, "line"), color=COLORS["accent.primary"], thickness=2
            )
            dpg.draw_circle(
                center, 7, tag=_tag(side, "dot"), color=_CLEAR, fill=COLORS["accent.primary"]
            )
        with dpg.group():
            dpg.add_spacer(height=24)
            dpg.add_text("", tag=_tag(side, "values"))
            dpg.add_spacer(height=24)
            dpg.add_text(t(f"page.rumble.{side}_trigger_motor"))
            with dpg.drawlist(width=_TRIGGER_WIDTH, height=_TRIGGER_HEIGHT):
                whole = (_TRIGGER_WIDTH, _TRIGGER_HEIGHT)
                dpg.draw_rectangle((0, 0), whole, rounding=5, color=_CLEAR, fill=COLORS["border.subtle"])
                dpg.draw_rectangle(
                    (0, 0), whole, tag=_tag(side, "pull"), rounding=5, color=_CLEAR,
                    fill=COLORS["accent.primary"],
                )
            dpg.add_text("", tag=_tag(side, "pulled"))


def _build_buttons() -> None:
    step = _CHIP_WIDTH + _CHIP_GAP
    for first in range(0, len(BUTTONS), _CHIPS_IN_A_ROW):
        with dpg.drawlist(width=step * _CHIPS_IN_A_ROW, height=_CHIP_HEIGHT + 2):
            for place, button in enumerate(BUTTONS[first : first + _CHIPS_IN_A_ROW]):
                x = place * step + 1
                box = (x, 1), (x + _CHIP_WIDTH, _CHIP_HEIGHT)
                dpg.draw_rectangle(*box, rounding=8, color=COLORS["border.subtle"])
                dpg.draw_rectangle(
                    *box, tag=_tag(button.name, "pressed"), rounding=8, color=_CLEAR,
                    fill=COLORS["accent.primary"], show=False,
                )
                for pressed, role in ((False, "text.primary"), (True, "on.accent")):
                    dpg.draw_text(
                        (x + 12, 9), t(f"controller.back_paddles.target.{button.name}"),
                        tag=_tag(button.name, f"name_{pressed}"), size=16, color=COLORS[role],
                        show=not pressed,
                    )


def _show(now: XInputSnapshot) -> None:
    dpg.set_value(STATE_TAG, _state(now))
    for side in SIDES:
        x, y = getattr(now, f"{side}_stick_normalized")
        dot = (_MIDDLE + x * _REACH, _MIDDLE - y * _REACH)
        dpg.configure_item(_tag(side, "line"), p2=dot)
        dpg.configure_item(_tag(side, "dot"), center=dot)
        dpg.set_value(
            _tag(side, "values"),
            t("live_input.stick", x=f"{100 * x:+.1f}", y=f"{100 * y:+.1f}") if now.connected else "",
        )
        pulled = getattr(now, f"{side}_trigger") / 255
        dpg.configure_item(
            _tag(side, "pull"), pmax=(_TRIGGER_WIDTH * pulled, _TRIGGER_HEIGHT), show=pulled > 0
        )
        dpg.set_value(_tag(side, "pulled"), f"{round(100 * pulled)}%" if now.connected else "")
    for button in BUTTONS:
        pressed = button in now.buttons
        dpg.configure_item(_tag(button.name, "pressed"), show=pressed)
        dpg.configure_item(_tag(button.name, "name_True"), show=pressed)
        dpg.configure_item(_tag(button.name, "name_False"), show=not pressed)


def _state(now: XInputSnapshot) -> str:
    if not now.dll_available:
        return t("live_input.unavailable")
    if not now.connected or now.slot is None:
        return t("live_input.none")
    return t("live_input.reading", number=now.slot + 1)
