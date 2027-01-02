"""Sticks, Triggers, Buttons, Rumble, Lights and Connection."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Any

import dearpygui.dearpygui as dpg

from zd_app.i18n import t
from zd_app.services.button_binding_formatting import button_says
from zd_app.services.restore_field_formatting import describe_macro
from zd_app.services.settings_service import (
    PADDLE_TARGETS,
    STEP_SIZE_VALUE_MAX,
    STEP_SIZE_VALUE_MIN,
    BackPaddleBinding,
    ButtonMapping,
    ButtonSlot,
    ControllerButtonTarget,
    FrontAction,
    LightingMode,
    LightingZone,
    MacroSlot,
    PollingRate,
    RgbColor,
    SensitivityAnchor,
    TriggerMode,
    TriggerVibrationMode,
)
from zd_app.ui.curves import PRESETS, PRESETS_8POINT, move_point
from zd_app.ui.pages.kit import CONTROL_WIDTH, Page, Value, _theme, _unread
from zd_app.ui.themes import COLORS
from zd_app.ui.typography import helper_text

_FITS = 11  # How many letters always fit in a front button's list.
_MACRO = object()  # What an extra button's list shows while a macro is on it.


def sticks(page: Page, side: str) -> None:
    with page.rows():
        for part, low in (("center", 0), ("outer", 0)):
            page.slider(
                t(f"page.sticks.{part}"), t(f"page.sticks.{part}.about"),
                Value("deadzones", f"{side}_{part}"), low=low,
            )
        page.slider(
            t("page.sticks.step"), t("page.sticks.step.about"), Value("step_size"),
            low=STEP_SIZE_VALUE_MIN, high=STEP_SIZE_VALUE_MAX, says=str,
        )
        _curve(page, side)
        for axis in "xy":
            page.toggle(
                t(f"page.sticks.flip_{axis}"), "", Value(f"axis_inversion_{side}", f"{axis}_inverted")
            )


def _curve(page: Page, side: str) -> None:
    draft = page.draft
    eight = draft.get(f"sensitivity_{side}_8point") is not None
    value = Value(f"sensitivity_{side}" + ("_8point" if eight else ""))
    with page.row(t("page.sticks.curve"), t("page.sticks.curve.about")):
        points = value.get(draft)
        if points is None:
            return _unread()
        count, chosen = len(points), [0]

        def move(i: int, x: int, y: int) -> None:
            chosen[0] = i
            page.edit(value, move_point(value.get(draft), i, x, y))

        drags: list[int] = []
        with dpg.plot(
            width=CONTROL_WIDTH, height=180, no_title=True, no_mouse_pos=True, no_menus=True,
            no_box_select=True, pan_button=-1,
        ) as plot:
            dpg.bind_item_theme(plot, _plot_theme())
            for axis in (dpg.mvXAxis, dpg.mvYAxis):
                item = dpg.add_plot_axis(
                    axis, no_tick_labels=True, no_tick_marks=True, no_gridlines=True,
                    no_highlight=True,
                )
                dpg.set_axis_limits(item, -4, 104)
            dpg.bind_item_theme(
                dpg.add_line_series([0, 100], [0, 100], parent=item), _line_theme("guide")
            )
            line = dpg.add_line_series([], [], parent=item)
            dpg.bind_item_theme(line, _line_theme("curve"))
            for i in range(count):
                drags.append(
                    dpg.add_drag_point(
                        color=COLORS["accent.primary"], thickness=6, clamped=True, no_cursor=True,
                        show_label=False, user_data=i,
                        callback=lambda sender, _a, i: move(
                            i, *(round(part) for part in dpg.get_value(sender)[:2])
                        ),
                    )
                )

        def sync_line() -> None:
            now = value.get(draft)
            # A curve of three points starts at the corner.
            shown = now if eight else (SensitivityAnchor(0, 0), *now)
            dpg.set_value(line, [[float(p.x) for p in shown], [float(p.y) for p in shown]])
            for drag, point in zip(drags, now):
                dpg.set_value(drag, (float(point.x), float(point.y)))

        page.keep_in_line(sync_line)
        presets = PRESETS_8POINT if eight else PRESETS
        group = "preset_8point" if eight else "preset"
        names = {name: t(f"controller.sticks.{group}.{key}") for name, key in (
            (name, name.lower().replace(" ", "_")) for name in presets
        )}
        page.segments(
            list(names.items()),
            lambda: next((n for n in presets if presets[n] == value.get(draft)), None),
            lambda name: page.edit(value, presets[name]),
        )
        _exact_point(value, draft, page, chosen, move, count)


def _exact_point(value, draft, page, chosen, move, count) -> None:
    """One point in numbers: the one that was moved last, or one that's picked."""

    def pick(label: str) -> None:
        chosen[0] = labels.index(label)
        page.sync()

    labels = [t("page.sticks.point", number=i + 1) for i in range(count)]
    with dpg.group(horizontal=True):
        which = dpg.add_combo(labels, width=104, callback=lambda _s, label: pick(label))
        boxes = []
        for part, key in (("x", "push"), ("y", "gives")):
            helper_text(t(f"page.sticks.point.{key}"))
            boxes.append(page.number(
                f"point.{part}", 52, 0, 100,
                lambda _new: move(chosen[0], *(dpg.get_value(b) for b in boxes)),
            ))

    def sync() -> None:
        point = value.get(draft)[chosen[0]]
        dpg.set_value(which, labels[chosen[0]])
        for box, number in zip(boxes, (point.x, point.y)):
            dpg.set_value(box, number)

    page.keep_in_line(sync)


def triggers(page: Page, side: str) -> None:
    field = f"trigger_{side}"

    def reach(part: str, other: str, limit: Callable[[int, int], int]) -> Callable[[int], None]:
        # The start can't be past the end.
        def edit(new: int) -> None:
            now = page.draft.get(field)
            if now is not None:
                page.edit(
                    Value(field), replace(now, **{part: new, other: limit(getattr(now, other), new)})
                )
        return edit

    with page.rows():
        page.choice(
            t("page.triggers.travel"), t("page.triggers.travel.about"), Value(field, "mode"),
            [
                (TriggerMode.SHORT, t("controller.choice.trigger_mode.short")),
                (TriggerMode.LONG, t("controller.choice.trigger_mode.long")),
            ],
            segments=True,
        )
        page.slider(
            t("page.triggers.start"), t("page.triggers.start.about"), Value(field, "range_min"),
            edit=reach("range_min", "range_max", max),
        )
        page.slider(
            t("page.triggers.full"), t("page.triggers.full.about"), Value(field, "range_max"),
            edit=reach("range_max", "range_min", min),
        )


def _target(target: ControllerButtonTarget | FrontAction) -> tuple[Any, str]:
    return target, t(f"controller.back_paddles.target.{target.name}")


def _slot_name(slot: ButtonSlot) -> str:
    return t(f"controller.back_paddles.target.{slot.name}")


def buttons(page: Page, width: int) -> None:
    draft, columns = page.draft, 4 if width >= 1120 else 3 if width >= 840 else 2
    page.heading(t("page.buttons"))
    options = [
        (ButtonMapping.controller_button(target), label)
        for target, label in map(_target, BUTTON_ORDER)
    ]
    with dpg.table(header_row=False, borders_innerH=True, pad_outerX=False) as table:
        dpg.bind_item_theme(table, _theme("rows"))
        for _ in range(columns):
            dpg.add_table_column()
        slots = list(ButtonSlot)
        for first in range(0, len(slots), columns):
            with dpg.table_row():
                for slot in slots[first:first + columns]:
                    with dpg.group():
                        _front_button(page, slot, options)
    page.heading(t("page.extra"))
    helper_text(t("page.extra.about"), wrap=0)
    with dpg.table(header_row=False, borders_innerH=True, pad_outerX=False) as table:
        dpg.bind_item_theme(table, _theme("rows"))
        dpg.add_table_column()
        dpg.add_table_column(width_fixed=True, init_width_or_weight=200)
        for slot in MacroSlot:
            with dpg.table_row():
                _extra_button(page, slot)
    helper_text(t("page.extra.zd_app"), wrap=0)


def _front_button(page: Page, slot: ButtonSlot, options: list[tuple[Any, str]]) -> None:
    value, draft = Value("button_bindings", slot=slot), page.draft
    with dpg.table(header_row=False, pad_outerX=False, no_pad_innerX=True):
        dpg.add_table_column()
        dpg.add_table_column(width_fixed=True, init_width_or_weight=176)
        with dpg.table_row():
            dpg.add_text(_slot_name(slot))
            if value.get(draft) is None:
                _unread()
                return
            which = dpg.add_combo(width=152, callback=lambda _s, label: pick(label))
    said = helper_text("", wrap=0)
    loaded: list[ButtonMapping] = []  # A key or combo that came from a saved profile.

    def labels() -> dict[ButtonMapping, str]:
        was = draft.was("button_bindings", slot)
        kept = [one for one in (was, *loaded) if one is not None and not one.is_plain]
        # There's no way to make those here, only to keep one.
        return dict(options) | {one: button_says(one) for one in kept}

    def pick(label: str) -> None:
        page.edit(value, next(one for one, name in labels().items() if name == label))

    def sync() -> None:
        now = value.get(draft)
        if not now.is_plain:
            loaded[:] = [now]
        names = labels()
        dpg.configure_item(which, items=list(names.values()))
        dpg.set_value(which, names[now])
        long = not now.is_plain and len(names[now]) > _FITS
        dpg.set_value(said, names[now] if long else "")
        dpg.configure_item(said, show=long)

    page.keep_in_line(sync)


def _extra_button(page: Page, slot: MacroSlot) -> None:
    value, draft = Value("back_paddle_bindings", slot=slot), page.draft
    with dpg.group():
        with dpg.group(horizontal=True):
            dpg.add_text(slot.name)
            helper_text(t(f"page.extra.{slot.name}"))
        said = helper_text("", wrap=0)
    if value.get(draft) is None:
        _unread()
        return
    loaded: list[BackPaddleBinding] = []  # A macro that came from a saved profile.

    def macro() -> BackPaddleBinding | None:
        was = draft.was("back_paddle_bindings", slot)
        return was if was is not None and was.macro is not None else next(iter(loaded), None)

    def pick(choice: Any) -> None:
        was = draft.was("back_paddle_bindings", slot)
        if choice is _MACRO:
            page.edit(value, macro())
        elif was is not None and was.macro is None and was.target is choice:
            page.edit(value, was)  # With the times it had, so it isn't a change.
        else:
            page.edit(value, BackPaddleBinding(choice))

    front = tuple(FrontAction) if slot in (MacroSlot.M3, MacroSlot.M4) else ()
    options = [(None, t("controller.back_paddles.unbound"))]
    options += [_target(target) for target in (*PADDLE_TARGET_ORDER, *front)]
    options.append((_MACRO, t("controller.back_paddles.macro")))
    by_label = {label: option for option, label in options}
    # An imported profile can put what only M3 and M4 do on any of them.
    labels = dict([*options, *map(_target, FrontAction)])
    which = dpg.add_combo(width=200, callback=lambda _s, label: pick(by_label[label]))

    def sync() -> None:
        now = value.get(draft)
        if now.macro is not None:
            loaded[:] = [now]
        # There's no way to make a macro, only to keep one.
        dpg.configure_item(which, items=list(by_label)[: None if macro() else -1])
        dpg.set_value(which, labels[_MACRO if now.macro is not None else now.target])
        dpg.set_value(said, describe_macro(now.macro) if now.macro is not None else "")
        dpg.configure_item(said, show=now.macro is not None)

    page.keep_in_line(sync)


def rumble(page: Page) -> None:
    with page.rows():
        for part in ("left_grip", "right_grip", "left_trigger_motor", "right_trigger_motor"):
            page.slider(
                t(f"page.rumble.{part}"), t(f"page.rumble.{part}.about"),
                Value("vibration", f"{part}_strength"),
            )
        page.choice(
            t("page.rumble.mode"), "", Value("vibration", "mode"),
            [
                (mode, t(f"controller.choice.vibration_mode.{key}"))
                for mode, key in (
                    (TriggerVibrationMode.NATIVE, "native_trigger_vibration"),
                    (TriggerVibrationMode.STEREO_RESONANCE, "stereo_resonance"),
                    (TriggerVibrationMode.TRIGGER_VIBRATION, "trigger_vibration"),
                )
            ],
        )


def lights(page: Page) -> None:
    for zone, name in (
        (LightingZone.HOME, "home"),
        (LightingZone.LEFT_LIGHT, "left"),
        (LightingZone.RIGHT_LIGHT, "right"),
    ):
        page.heading(t(f"page.lights.{name}"))
        with page.rows():
            _light(page, zone)


def _light(page: Page, zone: LightingZone) -> None:
    whole, draft = Value("lighting_zones", slot=zone), page.draft
    modes = [(mode, t(f"controller.choice.lighting_mode.{mode.name.lower()}")) for mode in LightingMode]

    def shown() -> LightingMode:
        now = whole.get(draft)
        return now.mode if now.light_on else LightingMode.OFF

    def pick(mode: LightingMode) -> None:
        now = whole.get(draft)
        on = now.light_on or mode is not LightingMode.OFF
        page.edit(whole, replace(now, mode=mode, light_on=on))

    with page.row(t("page.lights.effect")):
        if whole.get(draft) is None:
            return _unread()
        page.segments(modes, shown, pick)
    with page.row(t("page.lights.color")):

        def paint(_sender, color) -> None:
            page.edit(
                Value("lighting_zones", "color", zone),
                RgbColor(*(round(part * 255) for part in color[:3])),
            )

        box = dpg.add_color_edit(no_alpha=True, width=CONTROL_WIDTH, callback=paint)

        def sync() -> None:
            color = whole.get(draft).color
            dpg.set_value(box, (color.r, color.g, color.b, 255))

        page.keep_in_line(sync)
    page.slider(
        t("page.lights.brightness"), "", Value("lighting_zones", "brightness_byte", zone),
        high=255, says=lambda byte: f"{round(byte / 2.55)}%",
    )


def connection(page: Page, *, firmware: str | None) -> None:
    with page.rows():
        page.choice(
            t("page.connection.rate"), t("page.connection.rate.about"), Value("polling_rate"),
            [(rate, f"{rate.name.removeprefix('HZ_')} Hz") for rate in PollingRate],
        )
        with page.row(t("page.connection.firmware")):
            if firmware:
                dpg.add_text(firmware)
            else:
                _unread()


BUTTON_ORDER = (
    ControllerButtonTarget.A, ControllerButtonTarget.B, ControllerButtonTarget.X,
    ControllerButtonTarget.Y, ControllerButtonTarget.LB, ControllerButtonTarget.RB,
    ControllerButtonTarget.LT, ControllerButtonTarget.RT, ControllerButtonTarget.LS,
    ControllerButtonTarget.RS, ControllerButtonTarget.UP, ControllerButtonTarget.DOWN,
    ControllerButtonTarget.LEFT, ControllerButtonTarget.RIGHT, ControllerButtonTarget.BACK,
    ControllerButtonTarget.START,
)
PADDLE_TARGET_ORDER = tuple(
    target for target in BUTTON_ORDER if target in set(PADDLE_TARGETS.values())
)


def _plot_theme() -> str:
    tag = "page_kit.plot"
    if not dpg.does_item_exist(tag):
        with dpg.theme(tag=tag), dpg.theme_component(dpg.mvAll):
            for target in (dpg.mvPlotCol_FrameBg, dpg.mvPlotCol_PlotBg, dpg.mvPlotCol_PlotBorder):
                dpg.add_theme_color(target, (0, 0, 0, 0), category=dpg.mvThemeCat_Plots)
            dpg.add_theme_style(dpg.mvPlotStyleVar_PlotPadding, 0, 0, category=dpg.mvThemeCat_Plots)
    return tag


def _line_theme(name: str) -> str:
    tag = f"page_kit.line.{name}"
    if not dpg.does_item_exist(tag):
        role, weight = {"curve": ("accent.primary", 3), "guide": ("border.strong", 1)}[name]
        with dpg.theme(tag=tag), dpg.theme_component(dpg.mvLineSeries):
            dpg.add_theme_color(dpg.mvPlotCol_Line, COLORS[role], category=dpg.mvThemeCat_Plots)
            dpg.add_theme_style(
                dpg.mvPlotStyleVar_LineWeight, weight, category=dpg.mvThemeCat_Plots
            )
    return tag
