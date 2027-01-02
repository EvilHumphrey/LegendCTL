"""The switch between light and dark, at the top right like the website's."""

from __future__ import annotations

import math

import dearpygui.dearpygui as dpg

from zd_app.i18n import t
from zd_app.ui import themes
from zd_app.ui.themes import COLORS

TAG = "dark_switch"
TRACK_TAG = "dark_switch_track"
KNOB_TAG = "dark_switch_knob"
CLICK_TAG = "dark_switch_click"
WIDTH, HEIGHT = 96, 24


def build(shell) -> None:
    line = {"color": COLORS["text.secondary"], "thickness": 1.5}
    with dpg.group(tag=TAG), dpg.drawlist(width=WIDTH, height=HEIGHT):
        sun = (10, 12)
        dpg.draw_circle(sun, 3.4, **line)
        for eighth in range(8):
            x, y = math.cos(eighth * math.pi / 4), math.sin(eighth * math.pi / 4)
            dpg.draw_line(
                (sun[0] + 5.8 * x, sun[1] + 5.8 * y), (sun[0] + 7.8 * x, sun[1] + 7.8 * y), **line
            )
        dpg.draw_rectangle((28, 0), (68, 24), rounding=12, color=(0, 0, 0, 0), tag=TRACK_TAG)
        dpg.draw_circle(
            (0, 12), 10, color=(0, 0, 0, 0), fill=COLORS["on.accent"], tag=KNOB_TAG
        )
        dpg.draw_polyline(_moon(85, 12, 7), closed=True, **line)
    if dpg.does_item_exist(CLICK_TAG):
        dpg.delete_item(CLICK_TAG)
    with dpg.item_handler_registry(tag=CLICK_TAG):
        dpg.add_item_clicked_handler(
            dpg.mvMouseButton_Left, callback=lambda *_args: shell.flip_dark()
        )
    dpg.bind_item_handler_registry(TAG, CLICK_TAG)
    with dpg.tooltip(TAG):
        dpg.add_text(t("colors.dark_mode"))
    refresh()


def refresh() -> None:
    """Put the knob where the colors on screen are."""

    if not dpg.does_item_exist(TAG):
        return
    dark = themes.is_dark()
    dpg.configure_item(KNOB_TAG, center=(56 if dark else 40, 12))
    dpg.configure_item(
        TRACK_TAG, fill=COLORS["accent.primary" if dark else "border.strong"]
    )


def _moon(x: float, y: float, r: float) -> list[tuple[float, float]]:
    """A crescent: most of a circle, and back along a circle moved up and right."""

    shift, inner = r * 0.55, r * 0.95
    outside = [
        (x + r * math.cos(a), y + r * math.sin(a))
        for a in (math.radians(20 + 230 * step / 24) for step in range(25))
    ]
    cut = (x + shift, y - shift)
    first, last = (
        math.atan2(end[1] - cut[1], end[0] - cut[0]) for end in (outside[-1], outside[0])
    )
    if first < last:
        first += 2 * math.pi
    inside = [
        (cut[0] + inner * math.cos(a), cut[1] + inner * math.sin(a))
        for a in (first + (last - first) * step / 16 for step in range(1, 16))
    ]
    return outside + inside
