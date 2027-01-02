"""Rows and controls for the pages. Each control shows and edits one value of the draft.

Nothing here talks to the controller. An edit goes into the :class:`Draft`, and
:meth:`Page.sync` then brings every control in line with it.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any

import dearpygui.dearpygui as dpg

from zd_app.i18n import t
from zd_app.ui.draft import Draft
from zd_app.ui.themes import COLORS
from zd_app.ui.typography import helper_text, section_title

CONTROL_WIDTH = 400
SLIDER_WIDTH = 336
_KNOB = 12  # From the end of a slider to the middle of its knob.
_CLEAR = (0, 0, 0, 0)


@dataclass(frozen=True)
class Value:
    """A setting, or with ``part`` one field of it."""

    field: str
    part: str | None = None
    slot: Any = None

    def get(self, draft: Draft) -> Any:
        whole = draft.get(self.field, self.slot)
        return whole if whole is None or self.part is None else getattr(whole, self.part)

    def put(self, draft: Draft, value: Any) -> None:
        if self.part is not None:
            whole = draft.get(self.field, self.slot)
            if whole is None:
                return
            value = replace(whole, **{self.part: value})
        draft.put(self.field, value, self.slot)


class Page:
    """The controls of one page. ``edited`` is called after each edit."""

    def __init__(self, draft: Draft, edited: Callable[[], None]) -> None:
        self.draft = draft
        self._edited = edited
        self._syncs: list[Callable[[], None]] = []

    def sync(self) -> None:
        for sync in self._syncs:
            sync()

    def keep_in_line(self, sync: Callable[[], None]) -> None:
        self._syncs.append(sync)
        sync()

    def edit(self, value: Value, new: Any) -> None:
        value.put(self.draft, new)
        self.edited()

    def edited(self) -> None:
        self.sync()
        self._edited()

    # -- layout --------------------------------------------------------------

    @contextmanager
    def rows(self):
        with dpg.table(header_row=False, borders_innerH=True, pad_outerX=False) as table:
            dpg.bind_item_theme(table, _theme("rows"))
            dpg.add_table_column()
            dpg.add_table_column(width_fixed=True, init_width_or_weight=CONTROL_WIDTH)
            yield

    @contextmanager
    def row(self, name: str, about: str = ""):
        """A name on the left, and on the right what's added inside."""

        with dpg.table_row():
            with dpg.group() as names:
                dpg.bind_item_theme(names, _theme("lines"))
                dpg.add_text(name, wrap=0)
                if about:
                    helper_text(about, wrap=0)
            with dpg.group():
                if about:
                    dpg.add_spacer(height=4)
                yield

    def heading(self, text: str) -> None:
        dpg.add_spacer(height=10)
        section_title(text)

    # -- controls ------------------------------------------------------------

    def slider(
        self,
        name: str,
        about: str,
        value: Value,
        *,
        low: int = 0,
        high: int = 100,
        says: Callable[[int], str] = "{}%".format,
        edit: Callable[[int], None] | None = None,
    ) -> None:
        with self.row(name, about):
            if value.get(self.draft) is None:
                return _unread()
            put = edit or (lambda new: self.edit(value, new))
            with dpg.group(horizontal=True, horizontal_spacing=14) as line:
                dpg.bind_item_theme(line, _theme("slider.line"))
                with dpg.child_window(
                    width=SLIDER_WIDTH, height=24, border=False, no_scrollbar=True,
                    no_scroll_with_mouse=True,
                ) as box:
                    dpg.bind_item_theme(box, _theme("slider"))
                    slider = dpg.add_slider_int(
                        pos=(0, 0), width=SLIDER_WIDTH, min_value=low, max_value=high,
                        clamped=True, format="", callback=lambda _s, new: put(new),
                    )
                    # After it: of two things in one place, the first one gets the mouse.
                    with dpg.group(pos=(0, 0)), dpg.drawlist(width=SLIDER_WIDTH, height=24):
                        _bar(SLIDER_WIDTH, "border.strong")
                        filled = _bar(SLIDER_WIDTH, "accent.primary")
                        # The slider's own knob is as high as the font wants it.
                        knob = [
                            dpg.draw_circle((_KNOB, 12), radius, color=_CLEAR, fill=fill)
                            for radius, fill in ((11, (0, 0, 0, 90)), (10, COLORS["on.accent"]))
                        ]
                shown = dpg.add_text("")

            def sync() -> None:
                now = value.get(self.draft)
                dpg.set_value(slider, now)
                dpg.set_value(shown, says(now))
                x = _KNOB + (SLIDER_WIDTH - 2 * _KNOB) * (now - low) / (high - low)
                dpg.configure_item(filled, pmax=(x, 14))
                for circle in knob:
                    dpg.configure_item(circle, center=(x, 12))

            self.keep_in_line(sync)

    def choice(
        self, name: str, about: str, value: Value, options: Sequence[tuple[Any, str]], *,
        segments: bool = False,
    ) -> None:
        with self.row(name, about):
            if value.get(self.draft) is None:
                return _unread()
            if segments:
                self.segments(
                    options, lambda: value.get(self.draft), lambda new: self.edit(value, new)
                )
            else:
                self.combo(value, options, width=CONTROL_WIDTH)

    def combo(
        self, value: Value, options: Sequence[tuple[Any, str]], *, width: int,
        edit: Callable[[Any], None] | None = None,
    ) -> int:
        put = edit or (lambda new: self.edit(value, new))
        labels = {option: label for option, label in options}
        by_label = {label: option for option, label in options}
        item = dpg.add_combo(
            items=list(by_label), width=width, callback=lambda _s, label: put(by_label[label])
        )

        def sync() -> None:
            now = value.get(self.draft)
            dpg.set_value(item, labels.get(now, str(now)))

        self.keep_in_line(sync)
        return item

    def segments(
        self, options: Sequence[tuple[Any, str]], now: Callable[[], Any],
        pick: Callable[[Any], None], *, width: int = CONTROL_WIDTH,
    ) -> None:
        self.keep_in_line(segments(options, now, pick, width=width))

    def number(
        self, name: str, width: int, low: int, high: int, put: Callable[[int], None]
    ) -> int:
        """A box to type a number in. ``put`` gets it once the user is done there.

        With a callback and ``on_enter`` that would only be after Enter, and a
        click on Apply would send the number from before.
        """

        box = dpg.add_input_int(
            width=width, step=0, min_value=low, max_value=high, min_clamped=True,
            max_clamped=True, user_data=put, tag=f"number.{name}",
        )
        with _handlers(f"page_kit.number.{name}", box):
            dpg.add_item_deactivated_after_edit_handler(
                callback=lambda *_args: put(dpg.get_value(box))
            )
        return box

    def toggle(self, name: str, about: str, value: Value) -> None:
        with self.row(name, about):
            if value.get(self.draft) is None:
                return _unread()
            with dpg.group() as box, dpg.drawlist(width=40, height=24):
                track = dpg.draw_rectangle((0, 0), (40, 24), rounding=12, color=_CLEAR)
                knob = dpg.draw_circle((12, 12), 10, color=_CLEAR, fill=COLORS["on.accent"])
            with _handlers(f"page_kit.toggle.{value.field}.{value.part}", box):
                dpg.add_item_clicked_handler(
                    dpg.mvMouseButton_Left,
                    callback=lambda *_args: self.edit(value, not value.get(self.draft)),
                )

            def sync() -> None:
                on = value.get(self.draft)
                dpg.configure_item(knob, center=(28 if on else 12, 12))
                dpg.configure_item(
                    track, fill=COLORS["accent.primary" if on else "border.strong"]
                )

            self.keep_in_line(sync)


@contextmanager
def _handlers(tag: str, item: int | str):
    """What to do when something happens to ``item``."""

    if dpg.does_item_exist(tag):  # From when the page was built before.
        dpg.delete_item(tag)
    with dpg.item_handler_registry(tag=tag):
        yield
    dpg.bind_item_handler_registry(item, tag)


def segments(
    options: Sequence[tuple[Any, str]], now: Callable[[], Any], pick: Callable[[Any], None], *,
    width: int = CONTROL_WIDTH, **where,
) -> Callable[[], None]:
    """Buttons in a row, of which one is on. Returns what shows which one that is."""

    buttons: dict[Any, int] = {}
    with dpg.child_window(
        width=width, height=34, border=False, no_scrollbar=True, no_scroll_with_mouse=True, **where
    ) as box:
        dpg.bind_item_theme(box, _theme("segments"))
        with dpg.group(horizontal=True, horizontal_spacing=0):
            for option, label in options:
                buttons[option] = dpg.add_button(
                    label=label, width=(width - 4) // len(options), height=30,
                    user_data=option, callback=lambda _s, _a, option: pick(option),
                )

    def sync() -> None:
        for option, button in buttons.items():
            dpg.bind_item_theme(
                button, _theme("segment.on" if option == now() else "segment.off")
            )

    return sync


def _unread() -> None:
    helper_text(t("page.unread"))


def _bar(width: int, role: str) -> int:
    return dpg.draw_rectangle(
        (0, 10), (width, 14), rounding=2, color=_CLEAR, fill=COLORS[role]
    )


def _theme(name: str) -> int | str:
    """One of this module's themes, made when it's first needed."""

    tag = f"page_kit.{name}"
    if dpg.does_item_exist(tag):
        return tag
    col, style = dpg, dpg
    accent = COLORS["accent.primary"]
    menu = {style.mvStyleVar_ButtonTextAlign: (0, 0.5), style.mvStyleVar_FramePadding: (39, 4)}
    parts = {
        "menu": (
            {col.mvThemeCol_ChildBg: COLORS["bg.card"]},
            {style.mvStyleVar_WindowPadding: (10, 14), style.mvStyleVar_ChildRounding: (0,)},
        ),
        "menu.on": (
            {
                col.mvThemeCol_Button: accent,
                col.mvThemeCol_ButtonHovered: accent,
                col.mvThemeCol_ButtonActive: accent,
                col.mvThemeCol_Text: COLORS["on.accent"],
            },
            menu,
        ),
        "menu.off": (
            {
                col.mvThemeCol_Button: _CLEAR,
                col.mvThemeCol_ButtonHovered: COLORS["bg.hover"],
                col.mvThemeCol_ButtonActive: COLORS["bg.hover"],
            },
            menu,
        ),
        "flush": ({}, {style.mvStyleVar_WindowPadding: (0, 0), style.mvStyleVar_ChildRounding: (0,)}),
        "page": ({}, {style.mvStyleVar_WindowPadding: (32, 12), style.mvStyleVar_ChildRounding: (0,)}),
        "normal": ({}, {style.mvStyleVar_WindowPadding: (18, 18), style.mvStyleVar_ChildRounding: (7,)}),
        "bar": (
            {},
            {
                style.mvStyleVar_WindowPadding: (32, 11), style.mvStyleVar_ChildRounding: (0,),
                style.mvStyleVar_CellPadding: (0, 0),
            },
        ),
        "go": (
            {
                col.mvThemeCol_Button: accent,
                col.mvThemeCol_ButtonHovered: accent,
                col.mvThemeCol_ButtonActive: accent,
                col.mvThemeCol_Text: COLORS["on.accent"],
            },
            {},
        ),
        "card": (
            {
                col.mvThemeCol_Button: COLORS["bg.card"],
                col.mvThemeCol_ButtonHovered: COLORS["bg.raised"],
                col.mvThemeCol_ButtonActive: COLORS["bg.raised"],
            },
            {style.mvStyleVar_FrameRounding: (10,)},
        ),
        "card.on": (
            {
                col.mvThemeCol_Button: COLORS["bg.card"],
                col.mvThemeCol_ButtonHovered: COLORS["bg.card"],
                col.mvThemeCol_ButtonActive: COLORS["bg.card"],
                col.mvThemeCol_Border: accent,
            },
            {style.mvStyleVar_FrameRounding: (10,), style.mvStyleVar_FrameBorderSize: (2,)},
        ),
        "rows": (
            {col.mvThemeCol_TableBorderLight: COLORS["border.subtle"]},
            {style.mvStyleVar_CellPadding: (0, 11), style.mvStyleVar_ItemSpacing: (8, 3)},
        ),
        # Text keeps as far from what's above it as the text on a button does.
        "lines": ({}, {style.mvStyleVar_FramePadding: (0, 0), style.mvStyleVar_ItemSpacing: (8, 3)}),
        "slider.line": ({}, {style.mvStyleVar_FramePadding: (10, 3)}),
        "slider": (
            {
                col.mvThemeCol_ChildBg: _CLEAR,
                col.mvThemeCol_FrameBg: _CLEAR,
                col.mvThemeCol_FrameBgHovered: _CLEAR,
                col.mvThemeCol_FrameBgActive: _CLEAR,
                col.mvThemeCol_Border: _CLEAR,
                col.mvThemeCol_SliderGrab: _CLEAR,
                col.mvThemeCol_SliderGrabActive: _CLEAR,
            },
            {
                style.mvStyleVar_WindowPadding: (0, 0),
                style.mvStyleVar_GrabMinSize: (20,),
                style.mvStyleVar_FramePadding: (0, 3),
            },
        ),
        "segments": (
            {col.mvThemeCol_ChildBg: COLORS["bg.raised"]},
            {style.mvStyleVar_WindowPadding: (2, 2), style.mvStyleVar_ChildRounding: (8,)},
        ),
        "segment.on": (
            {
                col.mvThemeCol_Button: COLORS["bg.lift"],
                col.mvThemeCol_ButtonHovered: COLORS["bg.lift"],
                col.mvThemeCol_ButtonActive: COLORS["bg.lift"],
            },
            {style.mvStyleVar_FrameRounding: (6,), style.mvStyleVar_FramePadding: (4, 4)},
        ),
        "segment.off": (
            {
                col.mvThemeCol_Button: _CLEAR,
                col.mvThemeCol_ButtonHovered: COLORS["bg.hover"],
                col.mvThemeCol_ButtonActive: COLORS["bg.hover"],
            },
            {style.mvStyleVar_FrameRounding: (6,), style.mvStyleVar_FramePadding: (4, 4)},
        ),
    }
    colors, styles = parts[name]
    with dpg.theme(tag=tag), dpg.theme_component(dpg.mvAll):
        for target, color in colors.items():
            dpg.add_theme_color(target, color)
        for target, value in styles.items():
            dpg.add_theme_style(target, *value)
    return tag
