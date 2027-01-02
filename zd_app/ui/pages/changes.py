"""What Apply would change: each setting as it was last read, and what it becomes."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import fields, is_dataclass
from typing import Any, NamedTuple

import dearpygui.dearpygui as dpg

from zd_app.i18n import t
from zd_app.services.restore_field_formatting import describe_macro, format_field_value
from zd_app.services.settings_service import (
    BackPaddleBinding,
    ButtonMapping,
    ControllerButtonTarget,
    LightingSettings,
    TriggerMode,
)
from zd_app.ui.curves import PRESETS, PRESETS_8POINT
from zd_app.ui.draft import Change, Draft
from zd_app.ui.pages.kit import _theme
from zd_app.ui.themes import COLORS
from zd_app.ui.typography import helper_text
from zd_app.ui.verification_details import verification_field_label

CHANGES_MODAL = "changes_modal"
_WIDTH, _ROWS_HEIGHT = 760, 400
_AROUND_THE_ROWS = 180
_ROW_HEIGHT = 58  # With Korean or Chinese letters, which are the highest.
# The pages' names for the parts of a setting.
_PARTS = {
    "center": "page.sticks.center", "outer": "page.sticks.outer",
    "x_inverted": "page.sticks.flip_x", "y_inverted": "page.sticks.flip_y",
    "range_min": "page.triggers.start", "range_max": "page.triggers.full",
    "left_grip_strength": "page.rumble.left_grip", "right_grip_strength": "page.rumble.right_grip",
    "left_trigger_motor_strength": "page.rumble.left_trigger_motor",
    "right_trigger_motor_strength": "page.rumble.right_trigger_motor",
    "color": "page.lights.color", "brightness_byte": "page.lights.brightness",
}


class Row(NamedTuple):
    name: str
    was: str
    now: str


def rows(draft: Draft) -> list[Row]:
    """A row for everything that was edited. Of a setting with parts, only for those parts."""

    return [row for change in draft.changes() for row in _rows(draft, change)]


def _rows(draft: Draft, change: Change) -> Iterator[Row]:
    was, now = draft.was(*change), draft.get(*change)
    if was is None:
        yield Row(_name(change), t("page.unread"), _says(now))
        return
    parts = []
    if is_dataclass(now) and not isinstance(now, (ButtonMapping, BackPaddleBinding)):
        light = isinstance(now, LightingSettings)
        for name in (f.name for f in fields(now)):
            before, after = getattr(was, name), getattr(now, name)
            if before != after and not (light and name in ("mode", "light_on")):
                parts.append(Row(_part(change, name), *_apart(name, before, after)))
        if light and (was.light_on, was.mode) != (now.light_on, now.mode):
            parts.insert(0, Row(_in(_name(change), t("page.lights.effect")), *_effects(was, now)))
    if parts:
        yield from parts
    else:  # It has no parts, or it's on its way and this sets it back.
        before, after = _says(was), _says(now)
        if before == after and isinstance(now, BackPaddleBinding) and now.macro is None:
            before, after = (  # The same button with other times, which the controller keeps, too.
                t("restore_field.paddle.timing", target=before, press=one.press_ms, gap=one.gap_ms)
                for one in (was, now)
            )
        yield Row(_name(change), before, after)


def _in(whole: str, part: str) -> str:
    return t("changes.part", whole=whole, part=part)


def _name(change: Change) -> str:
    field, slot = change
    if field.startswith("sensitivity"):
        return _in(t(f"changes.stick.{field.split('_')[1]}"), t("page.sticks.curve"))
    if field == "step_size":
        return t("page.sticks.step")
    if field == "lighting_zones":
        return t(f"page.lights.{slot.name.removesuffix('_LIGHT').lower()}")
    if field == "button_bindings":
        return _in(t("page.buttons"), t(f"controller.back_paddles.target.{slot.name}"))
    if field == "back_paddle_bindings":
        return _in(t("page.extra"), slot.name)
    return verification_field_label(field)


def _part(change: Change, name: str) -> str:
    field = change.field
    if field == "deadzones":
        side, _, name = name.partition("_")
        whole = t(f"changes.stick.{side}")
    elif field.startswith("axis_inversion"):
        whole = t(f"changes.stick.{field.rsplit('_', 1)[1]}")
    elif field == "vibration":
        whole = t("page.rumble")
    else:
        whole = _name(change)
    if name == "mode":
        return _in(whole, t("page.rumble.mode" if field == "vibration" else "page.triggers.travel"))
    return _in(whole, t(_PARTS[name]))


def _apart(name: str, was: Any, now: Any) -> tuple[str, str]:
    """Both values, more exactly if they'd read the same."""

    def says(value: Any) -> str:
        if isinstance(value, bool):
            return t(f"restore_field.lighting.{'on' if value else 'off'}")
        if isinstance(value, TriggerMode):
            return t(f"controller.choice.trigger_mode.{value.name.lower()}")
        if name == "brightness_byte":
            return f"{round(value / 2.55)}%"
        return f"{value}%" if isinstance(value, int) and name != "mode" else _says(value)

    texts = says(was), says(now)
    # Only a light's brightness is rounded.
    return texts if texts[0] != texts[1] else (f"{was}/255", f"{now}/255")


def _effects(was: LightingSettings, now: LightingSettings) -> tuple[str, str]:
    def says(light: LightingSettings) -> str:
        mode = light.mode if light.light_on else type(light.mode).OFF
        return t(f"controller.choice.lighting_mode.{mode.name.lower()}")

    texts = says(was), says(now)
    if texts[0] != texts[1]:
        return texts
    # Off in two ways. The pages don't tell them apart.
    return tuple(
        f"{t('restore_field.lighting.on' if light.light_on else 'restore_field.lighting.off')}, "
        f"{t(f'controller.choice.lighting_mode.{light.mode.name.lower()}')}"
        for light in (was, now)
    )


def _says(value: Any) -> str:
    if isinstance(value, ButtonMapping):
        if not value.is_writable:
            return t("page.buttons.other")
        return t(f"controller.back_paddles.target.{ControllerButtonTarget(value.target_value).name}")
    if isinstance(value, BackPaddleBinding) and value.macro is not None:
        return describe_macro(value.macro)
    if isinstance(value, tuple):
        for group, presets in (("preset", PRESETS), ("preset_8point", PRESETS_8POINT)):
            for name, points in presets.items():
                if tuple(points) == value:
                    return t(f"controller.sticks.{group}.{name.lower().replace(' ', '_')}")
        return "  ".join(f"{point.x}/{point.y}" for point in value)
    return format_field_value("", value).removeprefix("→")


def open_changes(
    draft: Draft, number: int, close: Callable[[], None], window: tuple[int, int]
) -> None:
    """The window with the list. It doesn't change along, so nothing else can be done meanwhile."""

    wide, high = window
    top = 40
    with dpg.window(
        tag=CHANGES_MODAL, label=t("changes.title", number=number), modal=True, no_resize=True,
        width=_WIDTH, autosize=True, on_close=close,
        pos=(max(0, (wide - _WIDTH) // 2), top),
    ):
        helper_text(t("changes.about"), wrap=_WIDTH - 40)
        dpg.add_spacer(height=6)
        listed = rows(draft)
        most = max(3 * _ROW_HEIGHT, min(_ROWS_HEIGHT, high - 2 * top - _AROUND_THE_ROWS))
        with dpg.child_window(
            width=_WIDTH - 30, height=min(most, _ROW_HEIGHT * (1 + len(listed))), border=False
        ):
            with dpg.table(header_row=False, borders_innerH=True, pad_outerX=False) as table:
                dpg.bind_item_theme(table, _theme("rows"))
                for part in (5, 4, 4):
                    dpg.add_table_column(init_width_or_weight=part, width_stretch=True)
                with dpg.table_row():
                    for heading in ("setting", "was", "now"):
                        helper_text(t(f"changes.{heading}"), wrap=0)
                for row in listed:
                    with dpg.table_row():
                        dpg.add_text(row.name, wrap=0)
                        dpg.add_text(row.was, wrap=0, color=COLORS["text.secondary"])
                        dpg.add_text(row.now, wrap=0)
        dpg.add_spacer(height=6)
        dpg.add_button(label=t("changes.close"), width=110, height=32, callback=lambda: close())
