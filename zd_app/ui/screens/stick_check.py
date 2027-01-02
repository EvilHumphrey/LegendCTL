"""The Stick Check page: measure both sticks and triggers, and compare with earlier.

The steps are in :mod:`zd_app.services.stick_check.check`. The app calls
:func:`tick` every frame, which moves them on and keeps this page up to date.
There are no verdicts here: the figures, what they were measured with, and what
they were another time.
"""

from __future__ import annotations

import logging
import math
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Optional

import dearpygui.dearpygui as dpg

from zd_app.i18n import listed, t
from zd_app.services.settings_service import POLLING_RATE_HZ
from zd_app.services.stick_check.check import SIDES, STEPS, Phase, SettingsAsk, StickCheck
from zd_app.services.write_verification import read_setting
from zd_app.storage.module_passport_models import ModulePassport
from zd_app.storage.stick_check_models import DIRECTIONS, CheckSettings, StickRecord
from zd_app.ui.components import Column, card, table
from zd_app.ui.typography import helper_text, screen_title, section_title


logger = logging.getLogger(__name__)

ROOT = "stick_check_root"
START = "stick_check_start"
BEGIN = "stick_check_begin"
SKIP = "stick_check_skip"
STOP = "stick_check_stop"
PROGRESS = "stick_check_progress"
STATUS = "stick_check_status"

_WRAP = 860
_SIDE_WRAP = 400
_PAD = 170  # A live stick.
_PLOT = 230
_BUSY = (Phase.READY, Phase.WAITING, Phase.RECORDING, Phase.MEASURING)
_FIELDS = ("polling_rate", "step_size", "deadzones")
# Something else can be using the controller. The check goes on without them then.
_SETTINGS_WAIT_S = 5.0


def side_tag(name: str, side: str) -> str:
    return f"stick_check_{name}_{side}"


@dataclass
class _Page:
    shown: object = None  # What the page was built for.
    wants_settings: bool = False
    ask: Optional[SettingsAsk] = None  # The last time. An answer to an earlier one is late.
    asked_at: Optional[int] = None  # How far the check was, last time.
    reading: bool = False
    wait_until: float = 0.0
    place: float = 0.0  # Where to scroll to, once ``place_in`` more frames are drawn.
    place_in: int = 0
    said: dict[str, tuple[object, str]] = field(default_factory=dict)  # With what it's about.
    compare: dict[str, Optional[StickRecord]] = field(default_factory=dict)
    typed: dict[str, str] = field(default_factory=dict)  # Not saved yet, by field.

    @property
    def waiting(self) -> bool:
        return (self.wants_settings or self.reading) and time.monotonic() < self.wait_until

    def want_settings(self, check: StickCheck) -> None:
        self.wants_settings = True
        self.ask = check.ask_settings()
        self.asked_at = check.measured
        self.wait_until = time.monotonic() + _SETTINGS_WAIT_S


def _page(shell) -> _Page:
    page = getattr(shell, "stick_check_page", None)
    if page is None:
        page = shell.stick_check_page = _Page()
    return page


def _state(check: StickCheck, page: _Page) -> tuple:
    return check.phase, check.step, check.missed, check.slot, page.waiting


# ---------------------------------------------------------------------------
# Every frame
# ---------------------------------------------------------------------------


def tick(shell) -> None:
    """Move the check on, also while another page is open: unplugging still counts."""

    check, page = shell.stick_check, _page(shell)
    if page.place_in:
        page.place_in -= 1
        if not page.place_in and dpg.does_item_exist(ROOT):
            dpg.set_y_scroll(ROOT, page.place)
    if check.phase is Phase.IDLE:
        return
    check.tick()
    if check.phase is Phase.DONE and page.asked_at != check.measured:
        page.want_settings(check)
    _read_settings(shell, check, page)
    if shell.current_screen != "stick_check":
        return
    if page.shown != _state(check, page):
        shell.rebuild_current_screen()
    elif check.sampling:
        _show_live(check)


def _read_settings(shell, check: StickCheck, page: _Page) -> None:
    """Ask the controller what it's set to, on the worker, at the start and the end.

    No step can begin before the answer is there, or it's too late to count.
    """

    if not page.wants_settings:
        return
    if getattr(shell, "hid_busy", False):
        page.wants_settings = page.waiting
        return
    page.wants_settings = False
    service = shell.settings_service
    state = shell.device_service.state
    if (
        service is None
        # With another one connected, it could be the other one's settings.
        or not check.only_controller
        or state.connection_state != "connected"
        or state.device_class != "zd_ultimate_legend"
    ):
        return
    presence = (shell._controller_presence_key(), shell._controller_presence_generation)
    ask = page.ask

    def done(found) -> None:
        in_time = page.waiting and ask is page.ask
        page.reading = False
        page.shown = None
        if isinstance(found, BaseException):
            logger.error("Stick Check: reading the settings failed", exc_info=found)
        elif in_time and shell._controller_presence_token_is_current(*presence):
            check.look_around()
            if check.slot is not None:
                check.note_settings(ask, found, source=presence)

    page.reading = True
    if not shell._run_hid_job(lambda: _ask_settings(service), done):
        page.reading, page.wants_settings = False, True


def _ask_settings(service) -> dict[str, CheckSettings]:
    info = service.read_info()
    if info is None or info.profile_in_use != service.profile:
        # What's read are the settings of another profile than the sticks go by.
        return {side: CheckSettings() for side in SIDES}
    rate, step, deadzones = (read_setting(service, name) for name in _FIELDS)
    return {
        side: CheckSettings(
            polling_hz=POLLING_RATE_HZ.get(rate),
            step_size=step,
            center_deadzone=getattr(deadzones, f"{side}_center", None),
            outer_deadzone=getattr(deadzones, f"{side}_outer", None),
        )
        for side in SIDES
    }


def _show_live(check: StickCheck) -> None:
    sample = check.latest
    if sample is not None:
        for side, x, y, trigger in (
            ("left", sample.left_x, sample.left_y, sample.left_trigger),
            ("right", sample.right_x, sample.right_y, sample.right_trigger),
        ):
            dot, bar = side_tag("dot", side), side_tag("trigger", side)
            if dpg.does_item_exist(dot):
                dpg.configure_item(dot, center=_at(x / 32767, y / 32767, _PAD))
            if dpg.does_item_exist(bar):
                dpg.set_value(bar, trigger / 255)
                dpg.configure_item(bar, overlay=f"{trigger / 2.55:.0f}%")
    if dpg.does_item_exist(PROGRESS):
        dpg.set_value(PROGRESS, check.progress)


def _at(x: float, y: float, size: int) -> tuple[float, float]:
    """Where a stick position goes in a square drawing. Full travel leaves a margin."""

    radius = size / 2 * 0.82
    return size / 2 + x * radius, size / 2 - y * radius


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------


def build(shell, parent: str) -> None:
    check, page = shell.stick_check, _page(shell)
    page.shown = _state(check, page)
    with dpg.child_window(
        parent=parent, tag=ROOT, autosize_x=True, autosize_y=True, border=False
    ):
        screen_title(t("stick_check.title"))
        helper_text(t("stick_check.intro"), wrap=_WRAP)
        dpg.add_spacer(height=10)
        with card(fit=True):
            if check.phase in _BUSY:
                _build_step(shell, check, page)
            elif check.phase is Phase.DONE:
                _build_done(shell, check)
            else:
                _build_start(shell, check)
        if check.phase in _BUSY:
            return
        dpg.add_spacer(height=10)
        with dpg.table(header_row=False, policy=dpg.mvTable_SizingStretchSame):
            for _ in SIDES:
                dpg.add_table_column()
            with dpg.table_row():
                for side in SIDES:
                    with card(fit=True):
                        _build_side(shell, check, page, side)
        dpg.add_spacer(height=10)
        with card(fit=True):
            with dpg.tree_node(label=t("stick_check.help.title")):
                for key in ("jitter", "spikes", "let_go", "circle", "trigger", "settings"):
                    dpg.add_text(t(f"stick_check.help.{key}"), wrap=_WRAP, bullet=True)


def _build_start(shell, check: StickCheck) -> None:
    if check.phase is Phase.CHOOSE:
        dpg.add_text(t("stick_check.choose"), wrap=_WRAP)
        dpg.add_spacer(height=8)
        dpg.add_button(
            label=t("stick_check.stop"), tag=STOP, width=140,
            callback=lambda: _on_close(shell),
        )
        return
    key = {
        Phase.NO_CONTROLLER: "stick_check.no_controller",
        Phase.NO_XINPUT: "stick_check.no_xinput",
        Phase.LOST: "stick_check.lost",
    }.get(check.phase, "stick_check.ready")
    dpg.add_text(
        t(key), wrap=_WRAP,
        color=shell.COLORS["text" if check.phase is Phase.IDLE else "warn"],
    )
    dpg.add_spacer(height=8)
    _start_button(shell, "stick_check.start")


def _start_button(shell, label: str) -> None:
    dpg.add_button(
        label=t(label), tag=START, width=220, height=36, callback=lambda: _on_start(shell)
    )


def _build_step(shell, check: StickCheck, page: _Page) -> None:
    step = check.current
    with dpg.group(horizontal=True):
        with dpg.child_window(width=230, height=330, border=False):
            for i in range(len(STEPS)):
                _step_name(shell, check, i)
        with dpg.group():
            section_title(t(f"stick_check.step.{step.key}"))
            dpg.add_text(t(f"stick_check.step.{step.key}.how"), wrap=600)
            if check.missed:
                if len(check.missed) < len(step.sides):
                    what = "trigger" if step.part == "trigger" else "stick"
                    name = t(f"stick_check.{what}.{check.missed[0]}")
                    dpg.add_text(
                        t("stick_check.missed_one", name=name),
                        wrap=600, color=shell.COLORS["warn"],
                    )
                dpg.add_text(
                    t(f"stick_check.step.{step.key}.missed"),
                    wrap=600, color=shell.COLORS["warn"],
                )
            dpg.add_spacer(height=6)
            if step.part == "trigger":
                for side in SIDES:
                    dpg.add_text(t(f"stick_check.trigger.{side}"))
                    dpg.add_progress_bar(tag=side_tag("trigger", side), width=360, overlay="0%")
            else:
                with dpg.group(horizontal=True):
                    for side in step.sides:
                        _draw_stick(shell, side)
            dpg.add_spacer(height=6)
            if check.sampling:
                dpg.add_progress_bar(tag=PROGRESS, width=360)
            status = {
                Phase.READY: "stick_check.status.settings" if page.waiting else None,
                Phase.WAITING: "stick_check.status.hands_off"
                if step.part == "rest" else "stick_check.status.waiting",
                Phase.RECORDING: "stick_check.status.recording",
                Phase.MEASURING: "stick_check.status.measuring",
            }[check.phase]
            dpg.add_text(t(status) if status else "", tag=STATUS, color=shell.COLORS["muted"])
            dpg.add_spacer(height=4)
            with dpg.group(horizontal=True):
                if check.sampling:
                    dpg.add_button(
                        label=t("stick_check.stop"), tag=STOP, width=140,
                        callback=lambda: shell.stick_check.cancel(),
                    )
                elif check.phase is Phase.READY:
                    dpg.add_button(
                        label=t("stick_check.begin"), tag=BEGIN, width=180,
                        enabled=not page.waiting,
                        callback=lambda: shell.stick_check.begin(),
                    )
                if check.phase is not Phase.MEASURING:
                    dpg.add_button(
                        label=t("stick_check.skip"), tag=SKIP, width=140,
                        callback=lambda: shell.stick_check.skip(),
                    )


def _step_name(shell, check: StickCheck, index: int) -> None:
    now = check.phase in _BUSY and index == check.step
    name = t(f"stick_check.step.{STEPS[index].key}")
    mark, color = "-", "muted"
    if now:
        mark, color = ">", "accent"
    elif check.finished(index):
        mark, color = "OK", "good"
    elif check.skipped(index):
        name = t("stick_check.skipped", step=name)
    with dpg.group(horizontal=True):
        dpg.add_text(f"{mark:>2}", color=shell.COLORS[color])
        dpg.add_text(name, color=shell.COLORS["text" if now or color == "good" else "muted"])


def _build_done(shell, check: StickCheck) -> None:
    section_title(t("stick_check.done"))
    dpg.add_text(t("stick_check.done.how"), wrap=_WRAP)
    dpg.add_spacer(height=6)
    with dpg.table(header_row=False, policy=dpg.mvTable_SizingStretchSame):
        for _ in STEPS:
            dpg.add_table_column()
        with dpg.table_row():
            for i, step in enumerate(STEPS):
                with dpg.group():
                    _step_name(shell, check, i)
                    if check.slot is not None:  # It's still plugged in.
                        dpg.add_button(
                            label=t("stick_check.again"), tag=f"stick_check_again_{step.key}",
                            width=110, user_data=i,
                            callback=lambda _s, _a, index: shell.stick_check.again(index),
                        )
    dpg.add_spacer(height=8)
    _start_button(shell, "stick_check.start_over")


def _draw_stick(shell, side: str) -> None:
    c, muted = _PAD / 2, shell.COLORS["muted"]
    with dpg.group():
        dpg.add_text(t(f"stick_check.stick.{side}"), color=muted)
        with dpg.drawlist(width=_PAD, height=_PAD):
            dpg.draw_circle((c, c), _at(1, 0, _PAD)[0] - c, color=muted)
            dpg.draw_line(_at(-1, 0, _PAD), _at(1, 0, _PAD), color=muted)
            dpg.draw_line(_at(0, -1, _PAD), _at(0, 1, _PAD), color=muted)
            dpg.draw_circle(
                (c, c), 5, tag=side_tag("dot", side),
                color=shell.COLORS["accent"], fill=shell.COLORS["accent"],
            )


# ---------------------------------------------------------------------------
# One side's results
# ---------------------------------------------------------------------------


def _new(check: StickCheck, side: str) -> Optional[StickRecord]:
    """What this check found on that side, once it's done."""

    record = check.record(side) if check.phase is Phase.DONE else None
    return None if record is None or record.empty else record


def _module(passport: Optional[ModulePassport]) -> object:
    return passport and (passport.module_id, passport.assigned_at_utc)


def _build_side(shell, check: StickCheck, page: _Page, side: str) -> None:
    service = shell.module_passport_service
    passport = service.get(side)
    section_title(t(f"stick_check.side.{side}"))
    dpg.add_text(
        passport.module_id if passport else t("stick_check.module.none"),
        color=shell.COLORS["text" if passport else "muted"], wrap=_SIDE_WRAP,
    )
    new = _new(check, side)
    saved = passport.checks[-1] if passport and passport.checks else None
    record = new or saved
    if record is not None:
        when = _when(record.measured_at_utc)
        dpg.add_text(
            t("stick_check.just_now" if new else "stick_check.saved_at", when=when),
            color=shell.COLORS["muted"],
        )
    unsaved = new is not None and not (passport and new in passport.checks)
    if passport is None:
        _name_input(page, side)
    if unsaved:
        label = t("stick_check.save")
        if passport is not None:
            label = t("stick_check.save_with", module=passport.module_id[:40])
        dpg.add_button(
            label=label, tag=side_tag("save", side), width=-1, height=32,
            enabled=not page.waiting,
            callback=lambda: _on_save(shell, side, new),
        )
    elif passport is None:
        dpg.add_button(
            label=t("stick_check.module.save_name"), tag=side_tag("name_save", side),
            callback=lambda: _on_module(shell, side, other=True),
        )
    about, said = page.said.get(side, (None, ""))
    if said and about == (_module(passport), new):
        dpg.add_text(
            said, tag=side_tag("said", side),
            color=shell.COLORS["accent"], wrap=_SIDE_WRAP,
        )
    if record is None:
        dpg.add_text(t("stick_check.nothing_yet"), color=shell.COLORS["muted"], wrap=_SIDE_WRAP)
    else:
        _build_record(shell, page, side, record, passport)
    _build_module(shell, page, side, passport)


def _build_record(
    shell, page: _Page, side: str, record: StickRecord, passport: Optional[ModulePassport]
) -> None:
    others = _earlier(shell, side, passport, record)
    picked = next((label for label, one in others.items() if one == page.compare.get(side)), None)
    other = others.get(picked)
    if others:
        nothing = t("stick_check.compare.nothing")
        dpg.add_text(t("stick_check.compare"), color=shell.COLORS["muted"])
        dpg.add_combo(
            [nothing, *others], default_value=picked or nothing,
            tag=side_tag("compare", side), width=-1,
            callback=lambda _s, label: _on_compare(shell, side, others.get(label)),
        )
    _draw_outline(shell, record, other)
    columns = [Column("", weight=1.2), Column(t("stick_check.this") if other else "", weight=1.0)]
    if other:
        columns.append(Column(t("stick_check.other"), weight=1.0))
    with table(columns, header_row=bool(other), tag=side_tag("figures", side)):
        for key, show in _ROWS:
            with dpg.table_row():
                dpg.add_text(t(f"stick_check.row.{key}"), color=shell.COLORS["muted"])
                for one in (record, other):
                    if one is not None:
                        dpg.add_text(show(one), wrap=0)
    for note in _notes(record, other):
        dpg.add_text(note, color=shell.COLORS["warn"], wrap=_SIDE_WRAP)


def _part(name: str, show: Callable[[object], str]) -> Callable[[StickRecord], str]:
    def text(record: StickRecord) -> str:
        part = getattr(record, name)
        if part is None:
            return t("stick_check.value.none")
        if getattr(part, "hidden", False):
            return t("stick_check.value.hidden")
        return show(part)

    return text


def _settings(record: StickRecord) -> str:
    def shown(value, unit: str = "") -> str:
        return "?" if value is None else f"{value}{unit}"

    settings = record.settings
    if settings == CheckSettings():
        return t("stick_check.value.unknown")
    return t(
        "stick_check.value.settings",
        polling=shown(settings.polling_hz, " Hz"), step=shown(settings.step_size),
        center=shown(settings.center_deadzone, "%"), outer=shown(settings.outer_deadzone, "%"),
    )


def _spikes(rest) -> str:
    if not rest.spikes_per_second:
        return t("stick_check.value.no_spikes")
    return t(
        "stick_check.value.spikes",
        count=f"{rest.spikes_per_second:.1f}", size=f"{rest.largest_spike:.1f}",
    )


_ROWS: tuple[tuple[str, Callable[[StickRecord], str]], ...] = (
    ("jitter", _part("rest", lambda p: f"{p.jitter:.2f}%")),
    ("spikes", _part("rest", _spikes)),
    ("let_go", _part("releases", lambda p: f"{p.average_offset:.1f}%")),
    ("let_go_farthest", _part("releases", lambda p: f"{p.farthest_offset:.1f}%")),
    ("let_go_count", lambda r: str(r.releases.count) if r.releases else t("stick_check.value.none")),
    ("circle", _part("circle", lambda p: f"{p.average_error:.1f}%")),
    ("reach", _part("circle", lambda p: f"{p.shortest_reach:.0f}% - {p.farthest_reach:.0f}%")),
    ("trigger", _part("trigger", lambda p: f"{p.lowest:.0f}% - {p.highest:.0f}%")),
    ("settings", _settings),
)


def _notes(record: StickRecord, other: Optional[StickRecord]) -> list[str]:
    notes = []
    if any(
        getattr(part, "hidden", False)
        for one in (record, other) if one is not None
        for part in (one.rest, one.releases)
    ):
        notes.append(t("stick_check.note.hidden"))
    if any(one.circle and one.circle.missing for one in (record, other) if one is not None):
        notes.append(t("stick_check.note.circle_gap"))
    if other is not None:
        both = {
            name: (getattr(record.settings, name), getattr(other.settings, name))
            for name in CheckSettings.__annotations__
        }
        different = [
            t(f"stick_check.setting.{name}")
            for name, (mine, theirs) in both.items() if None not in (mine, theirs) and mine != theirs
        ]
        if different:
            notes.append(t("stick_check.note.settings_differ", settings=listed(different)))
        if any(None in pair for pair in both.values()):
            notes.append(t("stick_check.note.settings_unknown"))
    return notes


def _edge(outline: tuple[Optional[float], ...]) -> list[tuple]:
    """The lines around the edge. It stays open where the stick didn't get far enough."""

    points = [
        None if reach is None else _at(reach * math.cos(angle), reach * math.sin(angle), _PLOT)
        for reach, angle in (
            (reach, 2 * math.pi * (i + 0.5) / DIRECTIONS) for i, reach in enumerate(outline)
        )
    ]
    return [(a, b) for a, b in zip(points[-1:] + points[:-1], points) if a and b]


def _draw_outline(shell, record: StickRecord, other: Optional[StickRecord]) -> None:
    drawn = [
        (one.circle.outline, label, color)
        for one, label, color in (
            (other, "stick_check.other", "text"), (record, "stick_check.this", "accent")
        )
        if one is not None and one.circle is not None
    ]
    if not drawn:
        return
    c = _PLOT / 2
    with dpg.drawlist(width=_PLOT, height=_PLOT):
        dpg.draw_circle((c, c), _at(1, 0, _PLOT)[0] - c, color=shell.COLORS["muted"])
        dpg.draw_line(_at(-1, 0, _PLOT), _at(1, 0, _PLOT), color=shell.COLORS["muted"])
        dpg.draw_line(_at(0, -1, _PLOT), _at(0, 1, _PLOT), color=shell.COLORS["muted"])
        for outline, _label, color in drawn:
            for start, end in _edge(outline):
                dpg.draw_line(start, end, color=shell.COLORS[color], thickness=2)
    with dpg.group(horizontal=True):
        for _outline, label, color in reversed(drawn):
            dpg.add_text(t(label), color=shell.COLORS[color])
        dpg.add_text(t("stick_check.full_travel"), color=shell.COLORS["muted"])


def _earlier(
    shell, side: str, passport: Optional[ModulePassport], shown: StickRecord
) -> dict[str, StickRecord]:
    """Saved checks to compare with, newest first, under the name the menu shows."""

    archived = shell.module_passport_service.list_archive(side)
    earlier = [
        (module.module_id, record)
        for module in ([passport] if passport else []) + archived
        for record in reversed(module.checks)
        if record != shown
    ]

    def label(name: str, record: StickRecord, **kwargs) -> str:
        return f"{name}, {_when(record.measured_at_utc, **kwargs)}"

    same_minute = Counter(label(*one) for one in earlier)
    found: dict[str, StickRecord] = {}
    for one in earlier:
        text = label(*one, seconds=same_minute[label(*one)] > 1)
        again = 2
        while text in found:
            text = f"{text.removesuffix(f' ({again - 1})')} ({again})"
            again += 1
        found[text] = one[1]
    return found


# ---------------------------------------------------------------------------
# The module that's in
# ---------------------------------------------------------------------------


def _input(page: _Page, tag: str, saved: str = "", **kwargs) -> None:
    """A text field that keeps what was typed when the page is built again."""

    dpg.add_input_text(
        tag=tag, width=-1, default_value=page.typed.get(tag, saved),
        callback=lambda _s, text: page.typed.__setitem__(tag, text), **kwargs,
    )


def _name_input(page: _Page, side: str) -> None:
    dpg.add_text(t("stick_check.module.which"), wrap=_SIDE_WRAP)
    _input(page, side_tag("name", side), hint=t("stick_check.module.hint"))


def _build_module(shell, page: _Page, side: str, passport: Optional[ModulePassport]) -> None:
    archived = shell.module_passport_service.list_archive_entries(side)
    dpg.add_spacer(height=6)
    if passport is not None:
        with dpg.tree_node(label=t("stick_check.module.edit")):
            _input(page, side_tag("name", side), passport.module_id)
            _input(page, side_tag("notes", side), passport.notes, height=60, multiline=True)
            dpg.add_button(
                label=t("stick_check.module.save"), tag=side_tag("module_save", side),
                callback=lambda: _on_module(shell, side, other=False),
            )
            _build_old_tests(shell, passport)
        with dpg.tree_node(label=t("stick_check.module.other")):
            dpg.add_text(t("stick_check.module.other.how"), wrap=_SIDE_WRAP)
            _input(page, side_tag("other_name", side), hint=t("stick_check.module.hint"))
            dpg.add_button(
                label=t("stick_check.module.other.save"), tag=side_tag("other_save", side),
                callback=lambda: _on_module(shell, side, other=True),
            )
    if archived:
        with dpg.tree_node(label=t("stick_check.module.earlier", count=len(archived))):
            for module, until in archived:
                dpg.add_text(
                    f"{module.module_id}, {_when(module.assigned_at_utc)[:10]} - {_when(until)[:10]}",
                    wrap=_SIDE_WRAP,
                )
                if module.notes:
                    dpg.add_text(module.notes, color=shell.COLORS["muted"], wrap=_SIDE_WRAP)
                _build_old_tests(shell, module)


def _build_old_tests(shell, module: ModulePassport) -> None:
    """What the 60-second test found before there was a Stick Check."""

    if not module.fingerprints:
        return
    dpg.add_text(t("stick_check.old_tests"), color=shell.COLORS["muted"], wrap=_SIDE_WRAP)
    for old in reversed(module.fingerprints):
        dpg.add_text(
            t(
                "stick_check.old_test",
                when=_when(old.timestamp_utc),
                noise=f"{old.noise_floor_percent:.2f}",
                x=f"{old.centering_offset_x:+.4f}",
                y=f"{old.centering_offset_y:+.4f}",
            ),
            wrap=_SIDE_WRAP, bullet=True,
        )


def _when(utc: str, *, seconds: bool = False) -> str:
    """A saved UTC time as the person's own clock shows it."""

    try:
        return datetime.fromisoformat(utc).astimezone().strftime(
            "%Y-%m-%d %H:%M:%S" if seconds else "%Y-%m-%d %H:%M"
        )
    except (ValueError, OSError, OverflowError):
        return utc or "?"


# ---------------------------------------------------------------------------
# Clicks
# ---------------------------------------------------------------------------


def _again(shell) -> None:
    """Build the page again without losing the place on it."""

    _page(shell).place = dpg.get_y_scroll(ROOT) if dpg.does_item_exist(ROOT) else 0.0
    _page(shell).place_in = 3  # It can't scroll before it has been drawn.
    shell.rebuild_current_screen()


def _on_start(shell) -> None:
    page = _page(shell)
    page.said.clear()
    shell.stick_check.start(shell.selected_xinput_user_index())
    page.want_settings(shell.stick_check)
    shell.rebuild_current_screen()


def _on_close(shell) -> None:
    shell.stick_check.close()
    _page(shell).wants_settings = False
    shell.rebuild_current_screen()


def _on_compare(shell, side: str, record: Optional[StickRecord]) -> None:
    _page(shell).compare[side] = record
    _again(shell)


def _on_save(shell, side: str, record: StickRecord) -> None:
    service = shell.module_passport_service
    if service.get(side) is None and not _name_module(shell, side, side_tag("name", side)):
        return
    saved = service.append_check(side, record) is not None
    _say(shell, side, "stick_check.saved" if saved else "stick_check.save_failed")
    _again(shell)


def _on_module(shell, side: str, *, other: bool) -> None:
    """Save the module's name and notes, or start a record for another module."""

    page, service = _page(shell), shell.module_passport_service
    if other:
        tag = side_tag("other_name", side)
        if not _name_module(shell, side, tag if dpg.does_item_exist(tag) else side_tag("name", side)):
            return
        _say(shell, side, "stick_check.module.saved")
    else:
        name, notes = (dpg.get_value(side_tag(part, side)) for part in ("name", "notes"))
        if not name.strip():
            _say(shell, side, "stick_check.module.no_name")
        elif service.update_details(side, name, notes):
            _forget_typed(page, side)
            _say(shell, side, "stick_check.module.saved")
        else:
            _say(shell, side, "stick_check.save_failed")
    _again(shell)


def _say(shell, side: str, key: str) -> None:
    """Show this for as long as the side has the module and the figures it has now."""

    about = _module(shell.module_passport_service.get(side)), _new(shell.stick_check, side)
    _page(shell).said[side] = about, t(key)


def _forget_typed(page: _Page, side: str) -> None:
    for name in ("name", "notes", "other_name"):
        page.typed.pop(side_tag(name, side), None)


def _name_module(shell, side: str, tag: str) -> bool:
    page, name = _page(shell), dpg.get_value(tag)
    if not name.strip():
        _say(shell, side, "stick_check.module.no_name")
    elif shell.module_passport_service.assign(side, name) is None:
        _say(shell, side, "stick_check.save_failed")
    else:
        _forget_typed(page, side)
        return True
    _again(shell)
    return False


__all__ = ["build", "tick"]
