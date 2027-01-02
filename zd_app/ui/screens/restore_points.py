"""Restore Points screen — list / detail / confirm / in-progress / result.

State-pure layout dispatcher per the "Restore UX" design. The screen reads
``shell.restore_points_screen_state.view`` and renders only the layout for
that state; on each transition the shell calls
:func:`build` again to render the new layout.

State machine (the "Restore UX" design):

    LIST -> DETAIL -> CONFIRM -> IN_PROGRESS -> RESULT
       ^_______________________________________|

Service surface:

- ``shell.restore_point_service`` — :class:`~zd_app.services.restore_point_service.RestorePointService`
  (or ``None`` if the wrapper is running without a settings service, in which
  case the screen renders an "unavailable" placeholder).
- ``shell.restore_points_screen_state`` — :class:`RestorePointsScreenState`,
  the small view-state container manipulated by callbacks here. Initialised
  lazily on first build so tests can construct an AppShell without
  pre-populating it.

The IN_PROGRESS state is visible because the click handler defers the actual
:meth:`RestorePointService.restore` call to a frame callback after the
IN_PROGRESS frame has rendered, then transitions to RESULT.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import dearpygui.dearpygui as dpg

from zd_app.i18n import listed, t
from zd_app.services._log_entry import LogEntry, in_profile
from zd_app.services.button_binding_formatting import kept_notes
from zd_app.services.restore_points import (
    CLAIM_BOUNDARY_PARAGRAPH,
    CLAIM_BOUNDARY_SHORT_UI,
)
from zd_app.services.restore_point_service import (
    ControllerPresenceChangedError,
    RestorePreviewOutdatedError,
    RestorePointService,
    restorable_field_names,
)
from zd_app.services.settings_service import profile_number
from zd_app.storage.restore_point_models import (
    CaptureSource,
    CoverageCategory,
    CoverageState,
    PreparedRestore,
    RestorePoint,
    RestorePreview,
    RestoreResult,
    RestoreResultLabel,
    SkippedFile,
    restore_point_to_dict,
)
from zd_app.ui.components import (
    Column,
    action_button,
    card,
    table,
    table_empty_state,
)
from zd_app.ui.page_reads import as_of, last_sent, read_for_page, writes_begun
from zd_app.ui.themes import COLORS, SPACE_LG, SPACE_MD
from zd_app.ui.trust_labels import local_time
from zd_app.ui.typography import helper_text, screen_title, section_title
from zd_app.ui.verification_details import (
    add_write_problem_counts,
    format_verification_outcome,
    verification_field_label,
)


logger = logging.getLogger(__name__)

# Vertical-rhythm policy for this screen: route every add_spacer through the
# themes.py spacing scale instead of ad-hoc pixel numbers. Two tiers are in
# use here — SPACE_MD (8px) for gaps within a block (title→content, between
# adjacent rows) and SPACE_LG (16px) between sections or before an action
# button row. The block panels themselves use card() (autosize + the shared
# card-internal left-alignment origin) rather than hand-computed heights.


VIEW_LIST = "LIST"
VIEW_DETAIL = "DETAIL"
VIEW_CONFIRM = "CONFIRM"
VIEW_IN_PROGRESS = "IN_PROGRESS"
VIEW_RESULT = "RESULT"


TAG_ROOT_CONTAINER = "restore_points_root"
TAG_STATUS_TEXT = "restore_points_status_text"
TAG_LIST_REFRESH_BUTTON = "restore_points_list_refresh_button"
TAG_LIST_MANUAL_SAVE_BUTTON = "restore_points_list_manual_save_button"
TAG_LIST_TABLE = "restore_points_list_table"
TAG_LIST_ROUTINE_SUMMARY = "restore_points_list_routine_summary"
TAG_LIST_ROUTINE_TOGGLE = "restore_points_list_routine_toggle"
TAG_LIST_CAVEAT = "restore_points_list_caveat"
TAG_LIST_SKIPPED_FOOTER = "restore_points_list_skipped_footer"
TAG_LIST_SKIPPED_TOGGLE = "restore_points_list_skipped_toggle"
TAG_DETAIL_BACK_BUTTON = "restore_points_detail_back_button"
TAG_DETAIL_EXPORT_BUTTON = "restore_points_detail_export_button"
TAG_DETAIL_RESTORE_BUTTON = "restore_points_detail_restore_button"
TAG_CONFIRM_RESTORE_BUTTON = "restore_points_confirm_restore_button"
TAG_CONFIRM_IDENTITY_ACK = "restore_points_confirm_identity_ack"
TAG_CONFIRM_CONTROLS_THEME = "restore_points_confirm_controls_theme"
TAG_CONFIRM_VIEW_BUTTON = "restore_points_confirm_view_button"
TAG_CONFIRM_CANCEL_BUTTON = "restore_points_confirm_cancel_button"
TAG_RESULT_CLOSE_BUTTON = "restore_points_result_close_button"
TAG_RESULT_FROM_BEFORE = "restore_points_result_from_before"
TAG_RESULT_PROFILE = "restore_points_result_profile"
TAG_RESULT_SAVE_DIAG_BUTTON = "restore_points_result_save_diag_button"
TAG_DELETE_CONFIRM_MODAL = "restore_points_delete_confirm_modal"
TAG_DELETE_CONFIRM_CONFIRM_BUTTON = "restore_points_delete_confirm_confirm"
TAG_DELETE_CONFIRM_CANCEL_BUTTON = "restore_points_delete_confirm_cancel"


_ROUTINE_TRIGGER_TYPES = {"first_readable_connect"}


_TRIGGER_LABEL_KEYS = {
    "first_readable_connect": "restore_points.trigger.first_readable_connect",
    "before_safe_import_apply": "restore_points.trigger.before_safe_import_apply",
    "before_profile_apply": "restore_points.trigger.before_profile_apply",
    # Only in restore points from before every profile apply made one.
    "before_profile_apply_with_device_settings": (
        "restore_points.trigger.before_profile_apply_with_device_settings"
    ),
    "before_manual_device_setting_write": (
        "restore_points.trigger.before_manual_device_setting_write"
    ),
    "before_restore": "restore_points.trigger.before_restore",
    "manual": "restore_points.trigger.manual",
}

_CAPTURE_SOURCE_LABEL_KEYS = {
    CaptureSource.FRESH_READ: "restore_points.detail.capture_source.fresh_read",
    CaptureSource.CACHED_SNAPSHOT: "restore_points.detail.capture_source.cached_snapshot",
    CaptureSource.PARTIAL_READ: "restore_points.detail.capture_source.partial_read",
    CaptureSource.FAILED_READ_NO_SNAPSHOT: (
        "restore_points.detail.capture_source.failed_read_no_snapshot"
    ),
}

_CATEGORY_LABEL_KEYS = {
    CoverageCategory.DEVICE: "restore_points.detail.field_category.device",
    CoverageCategory.FEEL: "restore_points.detail.field_category.feel",
    CoverageCategory.LAYOUT: "restore_points.detail.field_category.layout",
    CoverageCategory.COSMETIC: "restore_points.detail.field_category.cosmetic",
    CoverageCategory.METADATA: "restore_points.detail.field_category.metadata",
    CoverageCategory.UNSUPPORTED: "restore_points.detail.field_category.unsupported",
}

_RESULT_HEADER_KEYS = {
    RestoreResultLabel.VERIFIED: "restore_points.result.header.verified",
    RestoreResultLabel.RESTORED_WITH_WARNINGS: (
        "restore_points.result.header.restored_with_warnings"
    ),
    RestoreResultLabel.PARTIALLY_RESTORED: (
        "restore_points.result.header.partially_restored"
    ),
    RestoreResultLabel.MISMATCH_AFTER_RESTORE: (
        "restore_points.result.header.mismatch_after_restore"
    ),
    RestoreResultLabel.RESTORE_FAILED: "restore_points.result.header.restore_failed",
}


@dataclass
class RestorePointsScreenState:
    """Per-shell view state for the Restore Points screen.

    Held on the shell (not on the service) because the service is stateless
    w.r.t. UI navigation — capture/restore are pure RPC operations and the
    screen needs to remember which row is selected, which view is active,
    and whether the skipped-files disclosure is expanded.
    """

    view: str = VIEW_LIST
    selected_rp_id: Optional[str] = None
    result: Optional[RestoreResult] = None
    skipped_expanded: bool = False
    hide_routine_captures: bool = True
    status_text: str = ""
    status_kind: str = "info"
    prepared_restore: Optional[PreparedRestore] = None
    identity_unknown_acknowledged: bool = False
    _identity_ack_prepared: Optional[PreparedRestore] = field(default=None, repr=False)
    _identity_ack_presence: object = field(default=None, repr=False)
    # The confirm/preview belongs to the controller that opened it. A visible
    # A preview must never recapture a fresh B token when Restore is clicked.
    presence_key: Optional[tuple[str, str, str]] = None
    presence_generation: Optional[int] = None
    # The preview is being read, or couldn't be. It isn't tried again by itself.
    preparing: bool = False
    # Something else is using the controller, so that read has to wait.
    waiting_to_prepare: bool = False
    # To tell whether that read is outdated.
    prepared_as_of: object = None
    prepare_failed: bool = False
    # What each row's "More" menu is made of. It outlives the list.
    menus: list[int | str] = field(default_factory=list)
    # The connection to the controller ended or changed after the result shown.
    result_is_from_before: bool = False


def _ensure_state(shell) -> RestorePointsScreenState:
    state = getattr(shell, "restore_points_screen_state", None)
    if state is None:
        state = RestorePointsScreenState()
        shell.restore_points_screen_state = state
    return state


# ---------------------------------------------------------------------------
# Top-level build
# ---------------------------------------------------------------------------


def build(shell, parent: str) -> None:
    """Render the Restore Points screen for ``shell.restore_points_screen_state.view``.

    The shell is responsible for tearing down the previous render before
    calling :func:`build` again on a view change. The build function only
    handles the *current* view's layout.
    """

    state = _ensure_state(shell)
    service = getattr(shell, "restore_point_service", None)

    with dpg.child_window(
        parent=parent,
        tag=TAG_ROOT_CONTAINER,
        autosize_x=True,
        autosize_y=True,
        border=False,
    ):
        if service is None:
            screen_title(t("restore_points.title"))
            dpg.add_spacer(height=SPACE_MD)
            dpg.add_text(t("restore_points.list.unavailable"), wrap=900)
            return

        if state.view == VIEW_LIST:
            _build_list(shell, service, state)
        elif state.view == VIEW_DETAIL:
            _build_detail(shell, service, state)
        elif state.view == VIEW_CONFIRM:
            _build_confirm(shell, service, state)
        elif state.view == VIEW_IN_PROGRESS:
            _build_in_progress(shell, service, state)
        elif state.view == VIEW_RESULT:
            _build_result(shell, service, state)
        else:
            dpg.add_text(f"Unexpected restore-points view: {state.view}")


# ---------------------------------------------------------------------------
# LIST
# ---------------------------------------------------------------------------


def _build_list(shell, service, state: RestorePointsScreenState) -> None:
    for menu in state.menus:
        if menu and dpg.does_item_exist(menu):
            dpg.delete_item(menu)
    state.menus.clear()
    screen_title(t("restore_points.title"))
    helper_text(t("restore_points.subtitle"), wrap=900)
    dpg.add_text(
        t("restore_points.list.footer_caveat"),
        tag=TAG_LIST_CAVEAT,
        color=shell.COLORS["muted"],
        wrap=900,
    )
    dpg.add_spacer(height=SPACE_MD)
    # Manual capture lives here (next to Refresh), not on Diagnostics: Restore
    # Points are a trust/recovery feature, and the empty-state copy already
    # tells users they "can save one manually after reading the controller."
    # The button delegates to AppShell.manual_save_restore_point, which refuses
    # with the footer busy banner while a threaded HID job is in flight.
    with dpg.group(horizontal=True):
        dpg.add_button(
            label=t("restore_points.list.refresh"),
            tag=TAG_LIST_REFRESH_BUTTON,
            width=120,
            callback=lambda: _on_refresh(shell),
        )
        dpg.add_button(
            label=t("restore_points.manual.button"),
            tag=TAG_LIST_MANUAL_SAVE_BUTTON,
            width=180,
            callback=lambda: _on_manual_save(shell),
        )
    dpg.add_spacer(height=SPACE_MD)

    if state.status_text:
        dpg.add_text(
            state.status_text,
            tag=TAG_STATUS_TEXT,
            color=shell.COLORS["muted"]
            if state.status_kind == "info"
            else shell.COLORS["warn"],
            wrap=900,
        )
        dpg.add_spacer(height=SPACE_MD)

    try:
        valid, skipped = service.list_with_skipped()
    except Exception as exc:  # noqa: BLE001
        logger.exception("Restore-points list failed")
        dpg.add_text(
            t("restore_points.manual.failure", reason=str(exc)),
            color=shell.COLORS["warn"],
            wrap=900,
        )
        return

    if not valid and not skipped:
        table_empty_state(t("restore_points.list.empty_state"))
        return

    non_routine, routine = _partition_routine_captures(valid)
    hidden_routine_count = len(routine) if state.hide_routine_captures else 0
    visible = non_routine if state.hide_routine_captures else valid

    if routine:
        _build_routine_toggle(shell, state, hidden_routine_count)

    # One scrollbar: the table card fills what is left of the page and scrolls
    # inside. With unreadable files there is a card of any height below it, so
    # then the table is as tall as its rows and the whole page scrolls.
    if visible and not skipped:
        _build_list_table(shell, visible)
        return

    if visible:
        _build_list_table(shell, visible, fit=True)

    if skipped:
        dpg.add_spacer(height=SPACE_MD)
        _build_skipped_card(shell, state, skipped)


def _partition_routine_captures(
    restore_points: list[RestorePoint],
) -> tuple[list[RestorePoint], list[RestorePoint]]:
    non_routine: list[RestorePoint] = []
    routine: list[RestorePoint] = []
    for rp in restore_points:
        if rp.trigger.type in _ROUTINE_TRIGGER_TYPES:
            routine.append(rp)
        else:
            non_routine.append(rp)
    return non_routine, routine


def _build_routine_toggle(
    shell,
    state: RestorePointsScreenState,
    hidden_routine_count: int,
) -> None:
    with dpg.group(horizontal=True):
        if state.hide_routine_captures:
            dpg.add_text(
                t(
                    "restore_points.list.routine_hidden_count",
                    n=hidden_routine_count,
                ),
                tag=TAG_LIST_ROUTINE_SUMMARY,
                color=shell.COLORS["muted"],
            )
            toggle_label = t("restore_points.list.routine_show_all")
        else:
            toggle_label = t("restore_points.list.routine_hide")
        dpg.add_button(
            label=toggle_label,
            tag=TAG_LIST_ROUTINE_TOGGLE,
            width=120,
            callback=lambda *_args: _on_toggle_routine_captures(shell),
        )
    dpg.add_spacer(height=SPACE_MD)


def _build_list_table(
    shell, valid: list[RestorePoint], *, fit: bool = False
) -> None:
    """Render the saved restore points as one native ``dpg.table``.

    Card-based layout: replaces the prior one-``child_window``-per-RP stack
    with a single table inside a :func:`~zd_app.ui.components.card`.
    The native table gives aligned columns, a header row, and alternating row
    backgrounds, and collapses the whole list to one widget — honoring the
    roadmap's "keep widget counts lean" guardrail so the overhaul doesn't undo
    the nav-responsiveness work. Per-row View / Restore / Export actions plus
    a Delete overflow menu stay on each row in a fixed-width Actions column
    (see :func:`_build_list_row`).

    Without ``fit`` the card fills the rest of the page and scrolls inside; with
    it the card is as tall as its rows, for when something comes below it.
    """

    with card(fit=fit):
        # Text columns stretch to fill the card width (kills the empty
        # horizontal space the screenshot review flagged); the Actions column
        # is fixed-width so the primary actions plus overflow can never clip.
        # The local testing showed Restore becoming unreachable when its
        # container under-sized, so button reachability is pinned, not
        # stretched. 370 fits the en labels (the wide locale: ~291px of
        # auto-width buttons + 3×8 ItemSpacing + 2×10 cell padding ≈ 335)
        # with headroom; zh-CN labels are narrower.
        with table(
            [
                Column(t("restore_points.list.col.name"), weight=0.5),
                Column(t("restore_points.list.col.created"), width=136),
                Column(t("restore_points.list.col.coverage"), weight=0.22),
                Column(t("restore_points.list.col.last_restored"), weight=0.28),
                Column(
                    t("restore_points.list.col.actions"), width=370, no_resize=True
                ),
            ],
            tag=TAG_LIST_TABLE,
            borders_outerV=False,
        ):
            for rp in valid:
                _build_list_row(shell, rp)


def _profile_label(rp: RestorePoint) -> str:
    """Which of the controller's profiles it's from."""

    return t("status.config.slot", slot=rp.controller_profile)


def _build_list_row(shell, rp: RestorePoint) -> None:
    """One table row for a restore point. Stacks title + trigger/identity in
    the first cell, then created_at / coverage / last-restore-status cells, and
    the View / Restore / Export actions plus Delete overflow in the final cell.
    """

    with dpg.table_row():
        # Name cell: title in primary text + a muted trigger/identity sub-line.
        # Title is text.primary (not accent) — Phase 0/2 reserves accent for
        # actionable/active elements, so size + weight carry the hierarchy.
        with dpg.group():
            dpg.add_text(rp.title, wrap=0)
            helper_text(f"{_profile_label(rp)}  {_trigger_label(rp.trigger.type)}")
        dpg.add_text(local_time(rp.created_at), color=shell.COLORS["muted"])
        # Coverage chip: color only cues hierarchy; the real captured/total
        # counts stay visible so partial coverage cannot read as complete.
        dpg.add_text(_coverage_label(rp), color=_coverage_color(shell, rp), wrap=0)
        # Last-restore status, color-cued as a light status chip (verified =
        # good, mismatch/failed = warn, otherwise muted).
        dpg.add_text(
            _last_restore_label(rp), color=_last_restore_color(shell, rp), wrap=0
        )
        # Actions cell. The ``lambda *args, rp_id=rp_id`` idiom is load-bearing:
        # DPG passes one positional per POSITIONAL_OR_KEYWORD param, so *args
        # (VAR_POSITIONAL) makes it pass zero positionals and the closure-
        # captured rp_id survives. Do NOT switch to the ``user_data`` idiom here
        # (see ListRowButtonDpgSignatureTests). Buttons are auto-width so en +
        # zh-CN labels both fit inside the fixed Actions column.
        with dpg.group(horizontal=True):
            rp_id = rp.id
            rp_title = rp.title
            dpg.add_button(
                label=t("restore_points.list.row.view"),
                callback=lambda *args, rp_id=rp_id: _on_view(shell, rp_id),
            )
            dpg.add_button(
                label=t("restore_points.list.row.restore"),
                callback=lambda *args, rp_id=rp_id: _on_open_confirm(shell, rp_id),
            )
            dpg.add_button(
                label=t("restore_points.list.row.export"),
                callback=lambda *args, rp_id=rp_id: _on_export_rp(shell, rp_id),
            )
            more_button = dpg.add_button(
                label=t("restore_points.list.row.more"),
                width=64,
            )
            with dpg.popup(
                more_button,
                mousebutton=dpg.mvMouseButton_Left,
                min_size=(120, 44),
            ) as menu:
                # With what opens it, which popup() makes for the button.
                _ensure_state(shell).menus += [menu, dpg.get_item_info(more_button)["handlers"]]
                action_button(
                    t("restore_points.list.row.delete"),
                    destructive=True,
                    width=120,
                    callback=lambda *args, rp_id=rp_id, rp_title=rp_title: (
                        _on_open_delete_confirm(shell, rp_id, rp_title)
                    ),
                )


def _build_skipped_card(shell, state: RestorePointsScreenState, skipped) -> None:
    """Skipped-files disclosure as an auto-sizing :func:`card`.

    Replaces the prior hand-computed ``child_window`` height. Magic-number
    heights clipped rows twice (caught in local testing); a content-fit
    ``card(fit=True)`` measures rendered content each frame, so every skipped
    entry stays visible at any N / locale without an inner scrollbar.

    ``fit=True`` (DPG-2.x content-fit) rather than the legacy ``autosize_y``
    fill: this card stacks ABOVE the footer caveat in the skipped-files path, so
    it must shrink to its content (not balloon to fill the page and shove the
    caveat off-screen). It also coexists there with the content-fit list table,
    and two fill cards stacked would starve the second of height.
    """

    with card(fit=True):
        dpg.add_text(
            t("restore_points.list.skipped_footer", n=len(skipped)),
            tag=TAG_LIST_SKIPPED_FOOTER,
            color=shell.COLORS["muted"],
        )
        toggle_label = (
            t("restore_points.list.skipped_hide_details")
            if state.skipped_expanded
            else t("restore_points.list.skipped_show_details")
        )
        dpg.add_button(
            label=toggle_label,
            tag=TAG_LIST_SKIPPED_TOGGLE,
            width=160,
            callback=lambda: _on_toggle_skipped(shell),
        )
        if state.skipped_expanded:
            for skip in skipped:
                dpg.add_text(
                    f"- {Path(skip.path).name}: {skip.error}",
                    color=shell.COLORS["muted"],
                    wrap=860,
                )


# ---------------------------------------------------------------------------
# DETAIL
# ---------------------------------------------------------------------------


def _build_detail(shell, service, state: RestorePointsScreenState) -> None:
    rp = _load_selected(service, state)
    if rp is None:
        _back_to_list(shell, status=t("restore_points.list.unavailable"), status_kind="warn")
        return

    dpg.add_button(
        label=t("restore_points.detail.back"),
        tag=TAG_DETAIL_BACK_BUTTON,
        width=140,
        callback=lambda: _on_back_to_list(shell),
    )
    dpg.add_spacer(height=SPACE_MD)
    dpg.add_text(rp.title, color=shell.COLORS["text"])
    dpg.add_text(
        f"{_profile_label(rp)}  {local_time(rp.created_at)}", color=shell.COLORS["muted"]
    )
    dpg.add_spacer(height=SPACE_MD)

    # Explain an expired confirmation before the detail cards push recovery
    # instructions below the fold.
    if state.status_text:
        dpg.add_text(
            state.status_text,
            tag=TAG_STATUS_TEXT,
            color=shell.COLORS["muted"]
            if state.status_kind == "info"
            else shell.COLORS["warn"],
            wrap=900,
        )
        dpg.add_spacer(height=SPACE_MD)

    # Claim-boundary paragraph at top — the "Detail view" design.
    dpg.add_text(CLAIM_BOUNDARY_PARAGRAPH, wrap=900)
    dpg.add_spacer(height=SPACE_LG)

    # Five text rows: identity, trigger, reason (wrap=860; reasons can be
    # multi-line for descriptive auto-RP triggers), capture_source, coverage.
    # Fit to content (DPG-2.x auto_resize_y, legacy fill flag suppressed) rather
    # than a fixed height: the prior 160 still clipped the lower rows by 38px at
    # the shipped fonts (tools/diag_dpg_card_clip.py) and a multi-line reason
    # makes the height variable. Fit can't clip and needs no magic number.
    with dpg.child_window(border=True, auto_resize_y=True, autosize_y=False):
        dpg.add_text(
            f"{t('restore_points.detail.identity_label')} "
            f"{_identity_summary(rp)}"
        )
        dpg.add_text(
            f"{t('restore_points.detail.trigger_label')} "
            f"{_trigger_label(rp.trigger.type)}"
        )
        dpg.add_text(
            f"{t('restore_points.detail.reason_label')} {rp.trigger.reason}",
            wrap=860,
        )
        dpg.add_text(
            f"{t('restore_points.detail.capture_source_label')} "
            f"{_capture_source_label(rp.coverage.capture_source)}"
        )
        dpg.add_text(
            f"{t('restore_points.detail.coverage_label')} "
            + t(
                "restore_points.list.row.coverage",
                captured=rp.coverage.captured_supported_count,
                total=rp.coverage.total_supported_count,
            )
        )

    dpg.add_spacer(height=SPACE_MD)
    _build_detail_field_groups(shell, rp)

    dpg.add_spacer(height=SPACE_MD)
    _build_will_restore_lists(shell, rp)

    dpg.add_spacer(height=SPACE_LG)
    with dpg.group(horizontal=True):
        dpg.add_button(
            label=t("restore_points.detail.export_button"),
            tag=TAG_DETAIL_EXPORT_BUTTON,
            width=140,
            callback=lambda: _on_export_rp(shell, rp.id),
        )
        dpg.add_button(
            label=t("restore_points.detail.restore_button"),
            tag=TAG_DETAIL_RESTORE_BUTTON,
            width=140,
            callback=lambda: _on_open_confirm(shell, rp.id),
        )


def _build_detail_field_groups(shell, rp: RestorePoint) -> None:
    by_category: dict[CoverageCategory, list[tuple[str, str]]] = {}
    for name, coverage in rp.coverage.fields.items():
        by_category.setdefault(coverage.category, []).append((name, coverage.state.value))
    for category in (
        CoverageCategory.DEVICE,
        CoverageCategory.FEEL,
        CoverageCategory.LAYOUT,
        CoverageCategory.COSMETIC,
        CoverageCategory.METADATA,
        CoverageCategory.UNSUPPORTED,
    ):
        rows = by_category.get(category, [])
        if not rows:
            continue
        # Heading + N rows in an autosizing card(): the panel fits its content
        # at any N / locale instead of a guessed 45+21*N height (which clipped
        # the last row whenever the per-row math drifted from the real metrics).
        with card():
            dpg.add_text(
                t(_CATEGORY_LABEL_KEYS[category]),
                color=shell.COLORS["text"],
            )
            for name, state_value in rows:
                dpg.add_text(f"  {name}: {state_value}", color=shell.COLORS["muted"])


def _build_will_restore_lists(shell, rp: RestorePoint) -> None:
    will = restorable_field_names(rp)
    wont = [
        name for name in rp.coverage.fields if name not in will and f"{name}_8point" not in will
    ]

    # Heading + N items (or "-" placeholder) per side, in autosizing card()
    # panels laid out as two columns. The fixed width=440 is real layout (two
    # equal side-by-side columns); only the guessed 45+21*N height goes away —
    # card() autosizes so neither list clips its trailing item at any count.
    with dpg.group(horizontal=True):
        with card(width=440):
            dpg.add_text(
                t("restore_points.detail.will_restore_heading"),
                color=shell.COLORS["text"],
            )
            for name in will:
                dpg.add_text(f"  {name}", color=shell.COLORS["muted"])
            if not will:
                dpg.add_text("  -", color=shell.COLORS["muted"])
        with card(width=440):
            dpg.add_text(
                t("restore_points.detail.will_not_restore_heading"),
                color=shell.COLORS["text"],
            )
            for name in wont:
                dpg.add_text(f"  {name}", color=shell.COLORS["muted"])
            if not wont:
                dpg.add_text("  -", color=shell.COLORS["muted"])


# ---------------------------------------------------------------------------
# CONFIRM
# ---------------------------------------------------------------------------


def _bind_confirm_control_theme(item: str) -> None:
    """Keep consent controls visible without changing other screen widgets."""
    if not dpg.does_item_exist(TAG_CONFIRM_CONTROLS_THEME):
        with dpg.theme(tag=TAG_CONFIRM_CONTROLS_THEME):
            with dpg.theme_component(dpg.mvCheckbox):
                dpg.add_theme_color(dpg.mvThemeCol_FrameBg, COLORS["bg.raised"])
                dpg.add_theme_color(dpg.mvThemeCol_Border, COLORS["text.secondary"])
                dpg.add_theme_style(dpg.mvStyleVar_FrameBorderSize, 1.0)
            with dpg.theme_component(dpg.mvButton):
                dpg.add_theme_color(dpg.mvThemeCol_Button, COLORS["accent.muted"])
                dpg.add_theme_color(dpg.mvThemeCol_Border, COLORS["accent.primary"])
                dpg.add_theme_color(dpg.mvThemeCol_Text, COLORS["text.primary"])
                dpg.add_theme_style(dpg.mvStyleVar_FrameBorderSize, 1.0)
            with dpg.theme_component(dpg.mvButton, enabled_state=False):
                dpg.add_theme_color(dpg.mvThemeCol_Button, COLORS["bg.base"])
                dpg.add_theme_color(dpg.mvThemeCol_Border, COLORS["border.subtle"])
                dpg.add_theme_color(dpg.mvThemeCol_Text, COLORS["text.muted"])
                dpg.add_theme_style(dpg.mvStyleVar_FrameBorderSize, 1.0)
    dpg.bind_item_theme(item, TAG_CONFIRM_CONTROLS_THEME)


def session_ended_text(shell, state: RestorePointsScreenState) -> str:
    """Why an unconfirmed preview was withdrawn: a write timeout or a swap."""

    timeout_message = getattr(shell, "write_timeout_message", None)
    if (
        callable(timeout_message)
        and state.presence_key is not None
        and state.presence_generation is not None
        and timeout_message(
            state.presence_key,
            state.presence_generation,
            writes_may_have_occurred=False,
        )
    ):
        # The neutral read status: this restore sent nothing, but another
        # operation may be the one that timed out.
        return t("apply.read.not_responding")
    return t("restore_points.confirm.connection_expired")


def invalidate_if_session_changed(shell) -> bool:
    """Withdraw a confirmation when its cached endpoint session has expired.

    This display-only check never admits a session or performs device I/O.
    Reopening Restore is required to read a new preview and acknowledge it. A
    preview that's only outdated, because something was sent or changed since, is read again.
    """

    state = getattr(shell, "restore_points_screen_state", None)
    if state is None or state.view != VIEW_CONFIRM or state.prepared_restore is None:
        return False
    service = getattr(shell, "restore_point_service", None)
    if _prepared_session_matches_cached(service, state.prepared_restore):
        if state.prepared_as_of == as_of(shell) or getattr(shell, "hid_busy", False):
            return False
        _invalidate_prepared_restore(state)
        return True
    _invalidate_prepared_restore(state)
    state.view = VIEW_DETAIL
    state.status_text = session_ended_text(shell, state)
    state.status_kind = "warn"
    return True


def can_prepare_now(shell) -> bool:
    """Whether the preview waited for the controller, and it's free now."""

    state = getattr(shell, "restore_points_screen_state", None)
    return (
        state is not None
        and state.view == VIEW_CONFIRM
        and state.waiting_to_prepare
        and not getattr(shell, "hid_busy", False)
    )


def _prepare_restore(shell, service, state: RestorePointsScreenState) -> None:
    """Read the controller and work out what the restore would change.

    With a worker thread the page says it's reading, and is built again after.
    """

    rp_id = state.selected_rp_id
    token = (state.presence_key, state.presence_generation)
    state.preparing = True
    sent = last_sent(shell)

    def done(outcome) -> None:
        state.preparing = False
        if (
            state.view != VIEW_CONFIRM
            or state.selected_rp_id != rp_id
            or token != (state.presence_key, state.presence_generation)
        ):
            return  # Left meanwhile. A page that needs another one asks for it.
        _invalidate_prepared_restore(state)
        if isinstance(outcome, ControllerPresenceChangedError):
            state.view = VIEW_DETAIL
            state.status_text = session_ended_text(shell, state)
            state.status_kind = "warn"
        elif isinstance(outcome, BaseException):
            logger.error("Preparing restore confirmation failed", exc_info=outcome)
            state.prepare_failed = True
            state.status_text = t("restore_points.confirm.prepare_failed")
            state.status_kind = "warn"
        else:
            state.prepared_restore = outcome
            state.prepared_as_of = as_of(shell, sent)

    if read_for_page(shell, lambda: service.prepare_restore(rp_id), done) is None:
        state.preparing = False
        state.waiting_to_prepare = True


def _build_confirm(shell, service, state: RestorePointsScreenState) -> None:
    if invalidate_if_session_changed(shell):
        _build_detail(shell, service, state)
        return
    token_check = getattr(shell, "_controller_presence_token_is_current", None)
    preview_token_current = (
        state.presence_key is None
        or state.presence_generation is None
        or not callable(token_check)
        or token_check(state.presence_key, state.presence_generation)
    )
    if not preview_token_current:
        _invalidate_prepared_restore(state)
        state.view = VIEW_DETAIL
        state.status_text = t("restore_points.confirm.connection_expired")
        state.status_kind = "warn"
        _build_detail(shell, service, state)
        return
    prepared = state.prepared_restore
    _identity_acknowledgement_is_current(state)
    unprepared = (
        prepared is None
        and state.selected_rp_id is not None
        and not state.prepare_failed
        and not state.preparing
    )
    state.waiting_to_prepare = unprepared and getattr(shell, "hid_busy", False)
    if unprepared and not state.waiting_to_prepare:
        _prepare_restore(shell, service, state)
        prepared = state.prepared_restore
        if state.view != VIEW_CONFIRM:
            _build_detail(shell, service, state)
            return
    if state.preparing:
        screen_title(t("restore_points.confirm.title"))
        dpg.add_spacer(height=SPACE_MD)
        dpg.add_text(t("controller.loading"), tag=TAG_STATUS_TEXT, color=shell.COLORS["muted"])
        dpg.add_spacer(height=SPACE_LG)
        dpg.add_button(
            label=t("restore_points.confirm.cancel"),
            tag=TAG_CONFIRM_CANCEL_BUTTON,
            width=120,
            callback=lambda: _on_back_to_detail(shell),
        )
        return

    rp: Optional[RestorePoint] = None
    if prepared is not None:
        try:
            if prepared.restore_point_id != state.selected_rp_id:
                raise ValueError("prepared restore selection no longer matches")
            rp = prepared.materialize()
        except Exception:  # noqa: BLE001
            logger.exception("Prepared restore confirmation became invalid")
            _invalidate_prepared_restore(state)
            prepared = None
            state.status_text = t("restore_points.confirm.prepare_failed")
            state.status_kind = "warn"
    if rp is None:
        rp = _load_selected(service, state)
    if rp is None:
        _back_to_list(shell, status=t("restore_points.list.unavailable"), status_kind="warn")
        return

    screen_title(t("restore_points.confirm.title"))
    dpg.add_spacer(height=SPACE_MD)
    dpg.add_text(rp.title)
    dpg.add_text(
        f"{_profile_label(rp)}  {local_time(rp.created_at)}", color=shell.COLORS["muted"]
    )
    dpg.add_spacer(height=SPACE_MD)
    dpg.add_text(t("restore_points.confirm.body", number=rp.controller_profile), wrap=900)
    dpg.add_spacer(height=SPACE_MD)
    dpg.add_text(CLAIM_BOUNDARY_SHORT_UI, color=shell.COLORS["muted"], wrap=900)

    # Pre-restore preview — the pre-restore-preview work. Symmetric
    # counterpart to the restore-result-enrichment expected/observed render on
    # the result page: BEFORE the restore, show what's about to change so
    # the user isn't clicking blind on an auto-captured RP. The service
    # method is designed to swallow per-field read errors and reflect them
    # as field-level notes; the broad except is defensive belt-and-braces
    # so an unexpected store/HID failure mid-build still lets the modal
    # render (user can Cancel out).
    preview = prepared.preview if prepared is not None else None
    if preview is not None:
        dpg.add_spacer(height=SPACE_MD)
        _build_confirm_preview(shell, preview)
    dpg.add_spacer(height=SPACE_MD)
    dpg.add_text(t("restore_points.confirm.identity_unknown_warning"), wrap=900)
    dpg.add_checkbox(
        label=t("restore_points.confirm.identity_unknown_ack"),
        tag=TAG_CONFIRM_IDENTITY_ACK,
        enabled=prepared is not None,
        default_value=state.identity_unknown_acknowledged,
        callback=lambda _sender, value, _user_data=None, *, prepared=prepared, token=(state.presence_key, state.presence_generation): (
            _on_identity_ack_changed(shell, value, prepared, token)
        ),
    )
    _bind_confirm_control_theme(TAG_CONFIRM_IDENTITY_ACK)
    if state.status_text:
        dpg.add_spacer(height=SPACE_MD)
        dpg.add_text(state.status_text, tag=TAG_STATUS_TEXT,
                     color=shell.COLORS["warn"], wrap=900)

    dpg.add_spacer(height=SPACE_LG)
    with dpg.group(horizontal=True):
        dpg.add_button(
            label=t("restore_points.confirm.restore_supported"),
            tag=TAG_CONFIRM_RESTORE_BUTTON,
            width=220,
            callback=lambda: _on_confirm_restore(shell),
            enabled=is_confirmed(shell),
        )
        _bind_confirm_control_theme(TAG_CONFIRM_RESTORE_BUTTON)
        dpg.add_button(
            label=t("restore_points.confirm.view_covered"),
            tag=TAG_CONFIRM_VIEW_BUTTON,
            width=180,
            callback=lambda: _on_back_to_detail(shell),
        )
        dpg.add_button(
            label=t("restore_points.confirm.cancel"),
            tag=TAG_CONFIRM_CANCEL_BUTTON,
            width=120,
            callback=lambda: _on_back_to_detail(shell),
        )


def _render_kept_bindings(shell, names: tuple[str, ...]) -> None:
    """Name the buttons a restore leaves alone, before and after it runs."""

    for key, slots in kept_notes(names):
        dpg.add_text(t(key, slots=slots), color=shell.COLORS["warn"], wrap=900)


def _build_confirm_preview(shell, preview: RestorePreview) -> None:
    """Render the "What this restore will change" section under the
    claim-boundary text in CONFIRM. Shows only the changing-fields list
    (preview, not status report). Appends an unreadable-count note when
    applicable, or a no-op sentence when nothing differs and nothing is
    unreadable.
    """

    section_title(
        t("restore_points.confirm.preview_heading"),
    )
    _render_kept_bindings(shell, preview.kept_bindings)
    if preview.fields_changing == 0 and preview.fields_unreadable == 0:
        dpg.add_text(
            t("restore_points.confirm.preview_no_op"),
            color=shell.COLORS["muted"],
            wrap=900,
        )
        return
    for delta in preview.fields:
        if not delta.will_change:
            continue
        dpg.add_text(
            f"  {delta.field_name}: {delta.current_value} → {delta.target_value}",
            color=shell.COLORS["muted"],
            wrap=900,
        )
    if preview.fields_unreadable > 0:
        dpg.add_text(
            t(
                "restore_points.confirm.preview_unreadable_n",
                n=preview.fields_unreadable,
            ),
            color=shell.COLORS["muted"],
            wrap=900,
        )


# ---------------------------------------------------------------------------
# IN_PROGRESS
# ---------------------------------------------------------------------------


def _build_in_progress(shell, service, state: RestorePointsScreenState) -> None:
    screen_title(t("restore_points.in_progress.title"))
    dpg.add_spacer(height=SPACE_MD)
    dpg.add_text(t("restore_points.in_progress.body"), wrap=900)
    dpg.add_spacer(height=SPACE_MD)
    # Indeterminate progress bar. DPG has no spinner widget; an animated
    # progress bar is the closest stock approximation.
    dpg.add_progress_bar(default_value=0.0, overlay="...", width=320)

    # Re-entry guard: a rebuild while the restore job is already in flight
    # (nav away + back, locale change, auto-read rebuild) must not register
    # a second _execute_restore — it would be refused by the busy guard and
    # snap the view back to CONFIRM while the real restore is still running.
    # The in-flight job's completion drives the IN_PROGRESS -> RESULT
    # transition. Stub shells without the accessor fall through.
    if getattr(shell, "hid_busy", False):
        return
    # Defer the actual restore call by one frame so the IN_PROGRESS layout
    # renders before we block. The frame callback fires on the DPG main
    # thread, so service.restore() runs synchronously there; once it
    # returns we transition to RESULT.
    try:
        next_frame = dpg.get_frame_count() + 1
        dpg.set_frame_callback(next_frame, lambda *_a: _execute_restore(shell))
    except SystemError:
        # No DPG context (test environment) — caller invokes _execute_restore
        # directly when driving the state machine.
        return


# ---------------------------------------------------------------------------
# RESULT
# ---------------------------------------------------------------------------


def _result_header_key(result: RestoreResult) -> str:
    if result.nothing_written:
        return "restore_points.result.header.nothing_written"
    return _RESULT_HEADER_KEYS.get(
        result.label, "restore_points.result.header.restore_failed"
    )


def _build_result(shell, service, state: RestorePointsScreenState) -> None:
    result = state.result
    if result is None:
        _back_to_list(shell, status="", status_kind="info")
        return

    screen_title(t(_result_header_key(result)))
    if result.controller_profile is not None:
        dpg.add_text(
            t("status.config.slot", slot=result.controller_profile), tag=TAG_RESULT_PROFILE
        )
    if state.result_is_from_before:
        dpg.add_text(
            t("restore_points.result.from_before"),
            tag=TAG_RESULT_FROM_BEFORE,
            color=shell.COLORS["warn"],
            wrap=900,
        )
    dpg.add_spacer(height=SPACE_MD)

    # Six count rows. Fit to content (DPG-2.x auto_resize_y, legacy fill flag
    # suppressed) rather than a fixed height: a real-viewport probe found the
    # prior 160 clipped the lower counts by 72px at the shipped fonts
    # (tools/diag_dpg_card_clip.py). Fit can't clip and needs no magic number.
    with dpg.child_window(border=True, auto_resize_y=True, autosize_y=False):
        if result.nothing_written:
            dpg.add_text(t("apply.result.nothing_written"))
        else:
            dpg.add_text(t("restore_points.result.counts.attempted", n=result.attempted))
            dpg.add_text(t("restore_points.result.counts.wrote_succeeded", n=result.wrote_succeeded))
            add_write_problem_counts(result)
            dpg.add_text(t("restore_points.result.counts.verified_matched", n=result.verified_matched))
            dpg.add_text(t("restore_points.result.counts.could_not_verify", n=result.could_not_verify))
            dpg.add_text(t("restore_points.result.counts.mismatched", n=result.mismatched))

    dpg.add_spacer(height=SPACE_MD)
    if result.before_restore_point_id is not None:
        rp = _safe_load(service, result.before_restore_point_id)
        title = rp.title if rp is not None else result.before_restore_point_id
        dpg.add_text(
            t("restore_points.result.before_restore_note", title=title),
            color=shell.COLORS["muted"],
            wrap=900,
        )
        if result.missing_before and not result.nothing_written:
            dpg.add_text(
                t(
                    "restore_points.result.before_restore_missing",
                    names=listed(map(verification_field_label, result.missing_before)),
                ),
                color=shell.COLORS["warn"],
                wrap=900,
            )
    else:
        dpg.add_text(
            t("restore_points.result.before_restore_skipped"),
            color=shell.COLORS["warn"],
            wrap=900,
        )

    if result.sensitivity_downgrades:
        dpg.add_text(
            t("apply.result.sens_8point_downgraded"),
            color=shell.COLORS["warn"],
            wrap=900,
        )
    if result.left_out_curves:
        dpg.add_text(
            t("apply.result.sens_curve_left_out"),
            color=shell.COLORS["warn"],
            wrap=900,
        )
    _render_kept_bindings(shell, result.kept_bindings)
    if result.unverified_writes:
        dpg.add_text(
            t("apply.result.write_unverified"),
            color=shell.COLORS["warn"],
            wrap=900,
        )

    if result.fields:
        # Each field contributes one main row, plus an optional indented
        # "expected:/observed:" line on mismatch when both values are known.
        dpg.add_spacer(height=SPACE_MD)
        # Heading + N field rows (+ extra indented mismatch lines) in a
        # content-fit card(fit=True): it fits the full field list at any count
        # (worst case: a full 12-field RP restore) without a guessed 45+21*N
        # height. fit=True is required — the bare card() default uses the legacy
        # autosize_y, which FILLS its parent on DPG 2.x and scrolled the lower
        # fields out of view by 85px (tools/diag_dpg_card_clip.py).
        with card(fit=True):
            dpg.add_text(
                t("restore_points.result.field_details"),
                color=shell.COLORS["text"],
            )
            for outcome in result.fields:
                row, expected_observed = format_verification_outcome(outcome)
                dpg.add_text(row, color=shell.COLORS["muted"])
                if expected_observed is not None:
                    dpg.add_text(
                        expected_observed,
                        color=shell.COLORS["muted"],
                    )

    if state.status_text:
        dpg.add_spacer(height=SPACE_MD)
        dpg.add_text(
            state.status_text,
            tag=TAG_STATUS_TEXT,
            color=shell.COLORS["muted"]
            if state.status_kind == "info"
            else shell.COLORS["warn"],
            wrap=900,
        )

    dpg.add_spacer(height=SPACE_LG)
    with dpg.group(horizontal=True):
        dpg.add_button(
            label=t("restore_points.result.save_to_diagnostics"),
            tag=TAG_RESULT_SAVE_DIAG_BUTTON,
            width=240,
            callback=lambda: _on_save_result_to_diagnostics(shell),
        )
        dpg.add_button(
            label=t("restore_points.result.close"),
            tag=TAG_RESULT_CLOSE_BUTTON,
            width=120,
            callback=lambda: _on_back_to_list(shell),
        )


# ---------------------------------------------------------------------------
# Callbacks
# ---------------------------------------------------------------------------


def _on_refresh(shell) -> None:
    state = _ensure_state(shell)
    state.status_text = ""
    state.status_kind = "info"
    shell.rebuild_current_screen()


def _on_manual_save(shell) -> None:
    """Capture a manual restore point from the list view.

    Delegates to :meth:`AppShell.manual_save_restore_point`, then surfaces the
    outcome in the screen's status line and rebuilds so a fresh point shows in
    the list. When the controller is busy or not supported, only the footer's
    reason is shown, because nothing was tried.
    """
    state = _ensure_state(shell)

    def done(rp) -> None:
        if rp is None:
            state.status_text = t(
                "restore_points.manual.failure",
                reason=t("restore_points.manual.unavailable"),
            )
            state.status_kind = "warn"
        else:
            state.status_text = t("restore_points.manual.success")
            state.status_kind = "info"
        if shell.current_screen == "restore_points":
            shell.rebuild_current_screen()

    had_status, state.status_text = bool(state.status_text), ""
    if not shell.manual_save_restore_point(done) and had_status:
        shell.rebuild_current_screen()


def _on_toggle_skipped(shell) -> None:
    state = _ensure_state(shell)
    state.skipped_expanded = not state.skipped_expanded
    shell.rebuild_current_screen()


def _on_toggle_routine_captures(shell) -> None:
    state = _ensure_state(shell)
    state.hide_routine_captures = not state.hide_routine_captures
    shell.rebuild_current_screen()


def _on_view(shell, rp_id: str) -> None:
    state = _ensure_state(shell)
    _invalidate_prepared_restore(state)
    state.view = VIEW_DETAIL
    state.selected_rp_id = rp_id
    state.status_text = ""
    shell.rebuild_current_screen()


def _on_open_confirm(shell, rp_id: str) -> None:
    state = _ensure_state(shell)
    if getattr(shell, "hid_busy", False):
        # CONFIRM's build computes a pre-restore preview — a live HID read
        # that would interleave with the in-flight threaded job's frames.
        # Refuse the navigation (stay on the current view) with the busy
        # status instead of queueing it; the user re-clicks Restore once
        # the job completes. Stub shells without the accessor fall through.
        state.status_text = t("apply.busy")
        state.status_kind = "warn"
        shell.rebuild_current_screen()
        return
    service = getattr(shell, "restore_point_service", None)
    rp = _safe_load(service, rp_id) if service is not None else None
    if rp is not None and rp.controller_profile != shell.edited_profile:
        # It goes back into the profile it's from, so that's the one to compare with.
        if not shell.edit_controller_profile(rp.controller_profile):
            shell.rebuild_current_screen()
            return
    _invalidate_prepared_restore(state)
    state.view = VIEW_CONFIRM
    state.selected_rp_id = rp_id
    state.status_text = ""
    presence_key = getattr(shell, "_controller_presence_key", None)
    if callable(presence_key):
        state.presence_key = presence_key()
        state.presence_generation = getattr(
            shell, "_controller_presence_generation", None
        )
    shell.rebuild_current_screen()


def _on_back_to_detail(shell) -> None:
    state = _ensure_state(shell)
    _invalidate_prepared_restore(state)
    state.view = VIEW_DETAIL
    state.status_text = ""
    shell.rebuild_current_screen()


def _on_back_to_list(shell) -> None:
    state = _ensure_state(shell)
    _invalidate_prepared_restore(state)
    state.view = VIEW_LIST
    state.selected_rp_id = None
    state.result = None
    state.status_text = ""
    shell.rebuild_current_screen()


def _on_confirm_restore(shell) -> None:
    state = _ensure_state(shell)
    token_check = getattr(shell, "_controller_presence_token_is_current", None)
    if (
        state.presence_key is not None
        and state.presence_generation is not None
        and callable(token_check)
        and not token_check(state.presence_key, state.presence_generation)
    ):
        _invalidate_prepared_restore(state)
        discard = getattr(shell, "_discard_stale_controller_operation", None)
        if callable(discard):
            discard(state.presence_key, state.presence_generation)
        state.view = VIEW_DETAIL
        state.status_text = t("restore_points.confirm.connection_expired")
        state.status_kind = "warn"
        shell.rebuild_current_screen()
        return
    if getattr(shell, "hid_busy", False):
        # Another HID flow is mid-job (threaded shells only; the confirm
        # button is also disabled for the duration). Entering IN_PROGRESS
        # would register a frame callback whose job gets refused — stay on
        # CONFIRM instead. Stub shells without the flag fall through.
        state.status_text = t("apply.busy")
        state.status_kind = "warn"
        shell.rebuild_current_screen()
        return
    prepared = state.prepared_restore
    try:
        prepared_matches = (
            prepared is not None
            and prepared.restore_point_id == state.selected_rp_id
        )
    except Exception:  # noqa: BLE001
        prepared_matches = False
    if not prepared_matches:
        _invalidate_prepared_restore(state)
        state.status_text = t("restore_points.confirm.prepare_failed")
        state.status_kind = "warn"
        shell.rebuild_current_screen()
        return
    if invalidate_if_session_changed(shell):
        shell.rebuild_current_screen()
        return
    if not _identity_acknowledgement_is_current(state):
        state.status_text = t("restore_points.confirm.identity_unknown_ack_required")
        state.status_kind = "warn"
        shell.rebuild_current_screen()
        return
    state.view = VIEW_IN_PROGRESS
    state.result = None
    state.status_text = ""
    shell.rebuild_current_screen()


def _on_identity_ack_changed(shell, acknowledged, prepared, presence_token) -> None:
    state = _ensure_state(shell)
    if (
        state.view != VIEW_CONFIRM
        or prepared is None
        or prepared is not state.prepared_restore
        or presence_token != (state.presence_key, state.presence_generation)
    ):
        return
    state.identity_unknown_acknowledged = acknowledged is True
    state._identity_ack_prepared = prepared if acknowledged is True else None
    state._identity_ack_presence = presence_token if acknowledged is True else None
    state.status_text = ""
    state.status_kind = "info"
    shell.rebuild_current_screen()


def _execute_restore(shell) -> None:
    """Run :meth:`RestorePointService.restore` and transition to RESULT.

    Invoked from the deferred frame callback registered by
    :func:`_build_in_progress`. Tests can call this directly to drive the
    state machine without DPG.

    The restore (capture + apply + read-back, ~4-9 s of HID round-trips) is
    the job half; the state-machine transition + rebuild is the on_done half.
    Routed through ``shell._run_hid_job`` so a threaded shell runs the job
    off the render thread — which is what lets the IN_PROGRESS progress bar
    actually animate. Sync shells (the test default) and stub shells without
    the runner execute inline, byte-for-byte the old flow.
    """

    state = _ensure_state(shell)
    if state.view != VIEW_IN_PROGRESS:
        return
    service = getattr(shell, "restore_point_service", None)
    prepared = state.prepared_restore
    try:
        prepared_matches = (
            service is not None
            and prepared is not None
            and prepared.restore_point_id == state.selected_rp_id
        )
    except Exception:  # noqa: BLE001
        prepared_matches = False
    if not prepared_matches:
        _invalidate_prepared_restore(state)
        state.view = VIEW_CONFIRM
        state.status_text = t("restore_points.confirm.prepare_failed")
        state.status_kind = "warn"
        shell.rebuild_current_screen()
        return
    assert prepared is not None
    if not _identity_acknowledgement_is_current(state):
        state.view = VIEW_CONFIRM
        state.status_text = t("restore_points.confirm.identity_unknown_ack_required")
        state.status_kind = "warn"
        shell.rebuild_current_screen()
        return
    if not _prepared_session_matches_cached(service, prepared):
        _invalidate_prepared_restore(state)
        state.view = VIEW_DETAIL
        state.status_text = session_ended_text(shell, state)
        state.status_kind = "warn"
        shell.rebuild_current_screen()
        return

    # Honesty gate: a restore re-applies a captured snapshot to the controller —
    # a HID write burst. Refuse on a non-allowlisted controller (drop back to
    # CONFIRM with the unverified-device status) so no write is attempted on a
    # non-ZD pad. Defaults to allowed for stub shells without a device state, so
    # the existing sync/stub restore tests are unchanged.
    device_state = getattr(getattr(shell, "device_service", None), "state", None)
    if device_state is not None and not getattr(device_state, "write_supported", True):
        state.view = VIEW_CONFIRM
        state.status_text = t("apply.device_unverified")
        state.status_kind = "warn"
        shell.rebuild_current_screen()
        return

    consent_guard = getattr(shell, "_consent_pending_write_allowed_or_refuse", None)
    if callable(consent_guard) and not consent_guard():
        state.view = VIEW_CONFIRM
        state.status_text = t("first_run.pending_write_blocked")
        state.status_kind = "warn"
        shell.rebuild_current_screen()
        return

    identity_acknowledged = state.identity_unknown_acknowledged
    presence_key = state.presence_key
    presence_generation = state.presence_generation
    token_check = getattr(shell, "_controller_presence_token_is_current", None)
    if callable(token_check) and (
        presence_key is None or presence_generation is None
    ):
        presence_key = shell._controller_presence_key()
        presence_generation = shell._controller_presence_generation

    if (
        presence_key is not None
        and presence_generation is not None
        and callable(token_check)
        and not token_check(presence_key, presence_generation)
    ):
        _invalidate_prepared_restore(state)
        discard = getattr(shell, "_discard_stale_controller_operation", None)
        if callable(discard):
            discard(presence_key, presence_generation)
        state.view = VIEW_DETAIL
        state.status_text = t("restore_points.confirm.connection_expired")
        state.status_kind = "warn"
        state.result = None
        shell.rebuild_current_screen()
        return

    def presence_guard() -> bool:
        return _prepared_session_matches_cached(service, prepared) and (
            presence_key is None
            or presence_generation is None
            or token_check(presence_key, presence_generation)
        )

    begun = writes_begun(shell)

    def job():
        if (
            state.view != VIEW_IN_PROGRESS
            or state.prepared_restore is not prepared
            or not _identity_acknowledgement_is_current(state)
        ):
            raise PermissionError("restore confirmation is no longer current")
        keep_profile = getattr(shell, "keep_edited_profile", None)
        if callable(keep_profile) and presence_key is not None:
            keep_profile(presence_key, presence_generation)
        return service.restore(
            prepared,
            acknowledge_identity_unknown=identity_acknowledged,
            presence_guard=presence_guard,
        )

    def finish_presence_changed(*, writes_may_have_occurred: bool) -> None:
        _invalidate_prepared_restore(state)
        timeout_message = None
        if presence_key is not None and presence_generation is not None:
            # Resolve before the discard below, which can restart the service.
            timeout_message = shell.write_timeout_message(
                presence_key,
                presence_generation,
                writes_may_have_occurred=writes_may_have_occurred,
            )
            discard_name = (
                "_discard_stale_controller_operation_after_write"
                if writes_may_have_occurred
                else "_discard_stale_controller_operation"
            )
            discard = getattr(shell, discard_name, None)
            if callable(discard):
                discard(presence_key, presence_generation)
        state.view = VIEW_DETAIL
        recovery = t("restore_points.confirm.connection_expired")
        state.status_text = timeout_message or (
            t("apply.device_changed_after_write") + "\n" + recovery
            if writes_may_have_occurred
            else recovery
        )
        state.status_kind = "warn"
        state.result = None
        shell.rebuild_current_screen()

    def on_done(outcome) -> None:
        if isinstance(outcome, ControllerPresenceChangedError):
            finish_presence_changed(writes_may_have_occurred=outcome.writes_may_have_occurred)
            return
        if isinstance(outcome, BaseException):
            if not isinstance(outcome, Exception):
                raise outcome  # keep today's `except Exception` scope
            sent = writes_begun(shell) != begun
            if not presence_guard():
                finish_presence_changed(writes_may_have_occurred=sent)
                return
            if isinstance(outcome, RestorePreviewOutdatedError):
                # Show what it would change now, and ask again.
                _invalidate_prepared_restore(state)
                state.view = VIEW_CONFIRM
                state.status_text = t("restore_points.confirm.changed_since")
                state.status_kind = "warn"
                state.result = None
                _record_restore_footer_result(shell, None, sent=False)
                shell.rebuild_current_screen()
                return
            logger.error("Restore failed", exc_info=outcome)
            _invalidate_prepared_restore(state)
            state.view = VIEW_LIST
            state.status_text = t("restore_points.manual.failure", reason=str(outcome))
            state.status_kind = "warn"
            state.result = None
            _record_restore_footer_result(shell, None, sent=sent)
            shell.rebuild_current_screen()
            return
        # A completed Restore crossed its write burst, unless nothing was sent.
        may_have_written = getattr(outcome, "nothing_written", False) is not True
        if not presence_guard():
            # If B became current before the render-side completion, discard the
            # result rather than presenting A's verification as B's.
            finish_presence_changed(writes_may_have_occurred=may_have_written)
            return
        publish_readback = getattr(shell, "_publish_restore_readback", None)
        if (
            callable(publish_readback)
            and presence_key is not None
            and presence_generation is not None
        ):
            publish_readback(
                getattr(outcome, "readback_snapshot", None),
                presence_key,
                presence_generation,
            )
        if not presence_guard():
            finish_presence_changed(writes_may_have_occurred=may_have_written)
            return
        _invalidate_prepared_restore(state)
        _record_restore_footer_result(shell, outcome)
        state.view = VIEW_RESULT
        state.result = outcome
        state.result_is_from_before = False
        state.status_text = ""
        shell.rebuild_current_screen()

    runner = getattr(shell, "_run_hid_job", None)
    if runner is None:
        # Stub shells (tests) drive the state machine synchronously.
        try:
            result = job()
        except BaseException as exc:  # noqa: BLE001
            result = exc
        on_done(result)
        return
    prepare_snapshot = getattr(shell, "_prepare_controller_snapshot_for_restore", None)
    runner_options = (
        {"before_start": prepare_snapshot}
        if callable(prepare_snapshot)
        else {}
    )
    if not runner(job, on_done, **runner_options):
        # Refused — another flow is in flight. Leave IN_PROGRESS (it would
        # spin forever) and return to CONFIRM so the user can retry.
        state.view = VIEW_CONFIRM
        state.status_text = t("apply.busy")
        state.status_kind = "warn"
        shell.rebuild_current_screen()


def _record_restore_footer_result(
    shell, result: RestoreResult | None, *, sent: bool = True
) -> None:
    """Replace the canonical last action with this Restore's actual outcome.

    ``result`` is None if it went wrong along the way. Then ``sent`` is whether
    any setting had gone out by then.
    """
    record = getattr(shell, "_record_settings_apply_result", None)
    if not callable(record):
        return
    timestamp = time.strftime("%H:%M:%S")
    if result is None:
        message = LogEntry(
            timestamp,
            f"restore_points.result.header.{'restore_failed' if sent else 'nothing_written'}",
        )
        success = False if sent else None
    else:
        message = LogEntry(timestamp, "restore_points.result.footer", {
            "status_key": _result_header_key(result),
            "matched": result.verified_matched,
            "attempted": result.attempted,
        })
        success = None if result.nothing_written else result.label in (
            RestoreResultLabel.VERIFIED, RestoreResultLabel.RESTORED_WITH_WARNINGS
        )
    unconfirmed = result is not None and (
        result.label is not RestoreResultLabel.VERIFIED and not result.write_failed
    )
    # Only what the controller or the connection turned down is known to have failed.
    unknown = result is None or (
        result.write_unknown > 0 and not (result.write_failed or result.mismatched)
    )
    record(
        success,
        message,
        **({"confirmed": None} if unknown else {"confirmed": False} if unconfirmed else {}),
    )
    # Restore's own label already distinguishes verified/warnings/partial/
    # mismatch/failure. Do not add a generic OK/Apply-failed banner prefix.
    update = getattr(shell, "_update_apply_status", None)
    if callable(update):
        if success is not None:
            message = in_profile(message, profile_number(getattr(shell, "settings_service", None)))
        update(message, None)


def _on_export_rp(shell, rp_id: str) -> None:
    state = _ensure_state(shell)
    service = getattr(shell, "restore_point_service", None)
    if service is None:
        state.status_text = t("restore_points.list.unavailable")
        state.status_kind = "warn"
        shell.rebuild_current_screen()
        return
    rp = _safe_load(service, rp_id)
    if rp is None:
        state.status_text = t("restore_points.result.export_failure", reason="not found")
        state.status_kind = "warn"
        shell.rebuild_current_screen()
        return
    try:
        from zd_app.storage._output_guards import guarded_output_directory

        export_dir = _restore_points_export_dir(shell)
        filename = f"{rp_id}.json"
        payload_text = json.dumps(restore_point_to_dict(rp), indent=2)
        with guarded_output_directory(
            export_dir, export_dir, allow_fallback=False
        ) as output:
            with output.open_text_truncate(filename) as handle:
                handle.write(payload_text)
            target = output.path / filename
        state.status_text = t("restore_points.result.export_success", path=str(target))
        state.status_kind = "info"
    except (OSError, ValueError) as exc:
        logger.exception("Restore-point export failed")
        state.status_text = t("restore_points.result.export_failure", reason=str(exc))
        state.status_kind = "warn"
    shell.rebuild_current_screen()


def _on_open_delete_confirm(shell, rp_id: str, title: str) -> None:
    """Open the localized delete-confirm modal for one list row.

    Mirrors the footer's ``AppShell.confirm_delete_named_wrapper_profile``
    modal pattern but lives here because this screen owns the action. The
    modal is a top-level window (not a child of the screen container), so
    both outcomes delete it explicitly before any rebuild.

    Modal-swap hop (2026-07-25): this used to mirror the footer's *pre-fix*
    shape -- ``does_item_exist`` -> ``delete_item`` -> inline
    ``with dpg.window(modal=True)`` -- which pairs a teardown with a create
    in ONE render pass. Under the benched DPG modal law (2026-06-11,
    ``tools/diag_dpg_modal_thread_visibility.py``) the fresh modal then
    exists but never becomes interactive: the Confirm button is dead and
    nothing is logged. The footer sibling was cured in
    ``AppShell.confirm_delete_named_wrapper_profile``; this screen was never
    carried across.
    Reachable without any exotic state: ``no_close=False`` means the
    titlebar X only HIDES the window, so opening Delete on one row,
    dismissing it with the X, then opening Delete on another row hits the
    delete+create-in-one-pass shape. That the item outlives this screen is
    already assumed elsewhere -- ``TAG_DELETE_CONFIRM_MODAL`` is listed in
    ``app_shell.CLEAR_DIAGNOSTIC_LOGS_MODAL_SWAP_DELETE_TAGS``.

    Routing through ``shell._defer_modal_swap`` puts a rendered frame
    between the teardown and the create, which is what cures the law. The
    ``getattr`` guard is there because screen
    modules are handed lightweight fake shells by the mocked suite, and the
    inline branch preserves the synchronous contract those paths rely on.

    ``owner_screen`` scopes the request to Restore Points, the only screen
    that builds these rows. The create captures this row's ``rp_id``, so a confirm landing
    after the user navigated away would ask to delete a restore point over a
    screen that no longer shows it; navigation now abandons the pending
    create instead.
    """

    def _open() -> None:
        with dpg.window(
            label=t("restore_points.delete_confirm.title"),
            modal=True,
            no_close=False,
            no_resize=True,
            # Delete can be chosen from inside a row ``More`` popup (on builds
            # that carry one), and DPG defaults this to True -- which ImGui reads as
            # NoOpenOverExistingPopup, so the modal does not open AT ALL while a
            # popup is up. Confirmed live 2026-08-01: clicking
            # ``Delete`` in the popup left the popup standing and no confirm
            # modal appeared, so a destructive action silently did nothing.
            # This is NOT the same-pass modal law and a seam hop does not fix it
            # -- the seam is already in use below and the modal still never
            # opened. Do not "simplify" this kwarg away.
            no_open_over_existing_popup=False,
            width=420,
            height=170,
            tag=TAG_DELETE_CONFIRM_MODAL,
        ):
            dpg.add_text(t("restore_points.delete_confirm.body", title=title), wrap=390)
            dpg.add_spacer(height=SPACE_MD)
            with dpg.group(horizontal=True):
                dpg.add_button(
                    label=t("actions.cancel"),
                    tag=TAG_DELETE_CONFIRM_CANCEL_BUTTON,
                    width=100,
                    callback=lambda *args: dpg.delete_item(TAG_DELETE_CONFIRM_MODAL),
                )
                # Same load-bearing ``lambda *args, ...=...`` idiom as the row
                # buttons (see _build_list_row / ListRowButtonDpgSignatureTests).
                action_button(
                    t("restore_points.delete_confirm.confirm"),
                    destructive=True,
                    tag=TAG_DELETE_CONFIRM_CONFIRM_BUTTON,
                    width=100,
                    callback=lambda *args, rp_id=rp_id, title=title: (
                        _on_delete_confirmed(shell, rp_id, title)
                    ),
                )

    modal_swap = getattr(shell, "_defer_modal_swap", None)
    if callable(modal_swap):
        modal_swap(
            _open,
            delete_tags=(TAG_DELETE_CONFIRM_MODAL,),
            key="restore_points_delete_confirm",
            owner_screen="restore_points",
            notify_if_dropped=True,
        )
        return

    if dpg.does_item_exist(TAG_DELETE_CONFIRM_MODAL):
        dpg.delete_item(TAG_DELETE_CONFIRM_MODAL)
    _open()


def _on_delete_confirmed(shell, rp_id: str, title: str) -> None:
    """Delete one restore point via the service and refresh the list.

    Both outcomes close the modal and rebuild so the row list reflects the
    vault: success shows an info status, a miss (already gone) or an
    unexpected store error shows a warn status instead of crashing the
    callback.
    """

    if dpg.does_item_exist(TAG_DELETE_CONFIRM_MODAL):
        dpg.delete_item(TAG_DELETE_CONFIRM_MODAL)

    state = _ensure_state(shell)
    service = getattr(shell, "restore_point_service", None)
    if service is None:
        state.status_text = t("restore_points.list.unavailable")
        state.status_kind = "warn"
        shell.rebuild_current_screen()
        return

    try:
        deleted = service.delete(rp_id)
    except Exception:  # noqa: BLE001
        logger.exception("Restore-point delete failed")
        deleted = False
    if deleted:
        state.status_text = t("restore_points.delete_success", title=title)
        state.status_kind = "info"
    else:
        state.status_text = t("restore_points.delete_failed", title=title)
        state.status_kind = "warn"
    shell.rebuild_current_screen()


def _on_save_result_to_diagnostics(shell) -> None:
    state = _ensure_state(shell)
    if state.result is None:
        return
    payload = {
        "kind": "restore_result",
        "label": "nothing_written" if state.result.nothing_written else state.result.label.value,
        "attempted": state.result.attempted,
        "wrote_succeeded": state.result.wrote_succeeded,
        "write_failed": state.result.write_failed,
        "not_sent": state.result.not_sent,
        "write_unknown": state.result.write_unknown,
        "verified_matched": state.result.verified_matched,
        "could_not_verify": state.result.could_not_verify,
        "mismatched": state.result.mismatched,
        "controller_profile": state.result.controller_profile,
        "before_restore_point_id": state.result.before_restore_point_id,
        "completed_at": state.result.completed_at,
        "sensitivity_downgrades": list(state.result.sensitivity_downgrades),
        "unverified_writes": list(state.result.unverified_writes),
        "kept_bindings": list(state.result.kept_bindings),
        "left_out_curves": list(state.result.left_out_curves),
        "missing_before": list(state.result.missing_before),
        "fields": [
            {
                "field_name": outcome.field_name,
                "write_succeeded": outcome.write_succeeded,
                "write_problem": outcome.write_problem,
                "write_error": outcome.write_error,
                "verify_matched": outcome.verify_matched,
                "verify_note": outcome.verify_note,
                "expected_value": outcome.expected_value,
                "observed_value": outcome.observed_value,
            }
            for outcome in state.result.fields
        ],
    }
    try:
        from zd_app.services.path_scrub import sanitize_shareable_json
        from zd_app.storage._output_guards import guarded_output_directory

        export_dir = _restore_points_export_dir(shell)
        filename = f"restore_result_{time.strftime('%Y-%m-%d_%H%M%S')}.json"
        safe_payload = sanitize_shareable_json(payload)
        with guarded_output_directory(
            export_dir, export_dir, allow_fallback=False
        ) as output:
            target = output.write_text(filename, json.dumps(safe_payload, indent=2))
        state.status_text = t(
            "restore_points.result.save_to_diagnostics_success",
            path=str(target),
        )
        state.status_kind = "info"
    except (OSError, ValueError) as exc:
        logger.exception("Restore-result diagnostics save failed")
        state.status_text = t(
            "restore_points.result.save_to_diagnostics_failure",
            reason=str(exc),
        )
        state.status_kind = "warn"
    shell.rebuild_current_screen()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _back_to_list(shell, *, status: str, status_kind: str) -> None:
    state = _ensure_state(shell)
    _invalidate_prepared_restore(state)
    state.view = VIEW_LIST
    state.selected_rp_id = None
    state.result = None
    state.status_text = status
    state.status_kind = status_kind
    shell.rebuild_current_screen()


def _prepared_session_matches_cached(service, prepared: PreparedRestore) -> bool:
    check = getattr(type(service), "prepared_session_matches_cached", None)
    return not callable(check) or check(service, prepared)


def is_confirmed(shell) -> bool:
    """Whether everything that has to be ticked before this restore is."""

    state = _ensure_state(shell)
    return state.prepared_restore is not None and _identity_acknowledgement_is_current(state)


def _identity_acknowledgement_is_current(state: RestorePointsScreenState) -> bool:
    current = (
        state.identity_unknown_acknowledged is True
        and state.prepared_restore is not None
        and state._identity_ack_prepared is state.prepared_restore
        and state._identity_ack_presence == (state.presence_key, state.presence_generation)
    )
    if not current:
        state.identity_unknown_acknowledged = False
        state._identity_ack_prepared = None
        state._identity_ack_presence = None
    return current


def _invalidate_prepared_restore(state: RestorePointsScreenState) -> None:
    state.prepared_restore = None
    state.prepare_failed = False
    state.identity_unknown_acknowledged = False
    state._identity_ack_prepared = None
    state._identity_ack_presence = None


def _load_selected(service, state: RestorePointsScreenState) -> Optional[RestorePoint]:
    if state.selected_rp_id is None:
        return None
    return _safe_load(service, state.selected_rp_id)


def _safe_load(service, rp_id: str) -> Optional[RestorePoint]:
    # Entry trace stays at DEBUG so successful navigation doesn't fill the
    # log on every click. The failure paths below stay at INFO so any future
    # regression of the load-by-id contract surfaces with a traceback in
    # zd_wrapper.log without needing to flip a debug flag first.
    logger.debug("restore-points safe-load: rp_id=%s", rp_id)
    try:
        return service._store.load(rp_id)  # type: ignore[attr-defined]
    except Exception as exc:  # noqa: BLE001
        logger.info(
            "restore-points safe-load: primary store.load(%r) raised %s: %s",
            rp_id, type(exc).__name__, exc,
            exc_info=True,
        )
        # Fall back to scanning the list — slower but works without
        # depending on the private store attribute when a test swaps in a
        # fake service.
        try:
            valid, _ = service.list_with_skipped()
        except Exception as exc2:  # noqa: BLE001
            logger.info(
                "restore-points safe-load: fallback list_with_skipped() raised %s: %s",
                type(exc2).__name__, exc2,
                exc_info=True,
            )
            return None
        for rp in valid:
            if rp.id == rp_id:
                return rp
        logger.info(
            "restore-points safe-load: fallback list-scan found no match for rp_id=%r "
            "(scanned %d valid rps: %r)",
            rp_id, len(valid), [r.id for r in valid],
        )
        return None


def _trigger_label(trigger_type: str) -> str:
    key = _TRIGGER_LABEL_KEYS.get(trigger_type)
    if key is None:
        return trigger_type
    return t(key)


def _capture_source_label(source: CaptureSource) -> str:
    return t(_CAPTURE_SOURCE_LABEL_KEYS[source])


def _identity_summary(rp: RestorePoint) -> str:
    parts: list[str] = []
    if rp.device_identity.product_string:
        parts.append(rp.device_identity.product_string)
    if rp.device_identity.firmware_version:
        parts.append(f"fw {rp.device_identity.firmware_version}")
    if rp.device_identity.vid and rp.device_identity.pid:
        parts.append(f"{rp.device_identity.vid}:{rp.device_identity.pid}")
    return "  ".join(parts) or "-"


def _coverage_label(rp: RestorePoint) -> str:
    return t(
        "restore_points.list.row.coverage",
        captured=rp.coverage.captured_supported_count,
        total=rp.coverage.total_supported_count,
    )


def _coverage_color(shell, rp: RestorePoint):
    """Color cue for the coverage chip while the exact counts stay visible."""

    muted = shell.COLORS["muted"]
    if rp.coverage.captured_supported_count == rp.coverage.total_supported_count:
        return shell.COLORS.get("good", muted)
    return shell.COLORS.get("warn", muted)


def _last_restore_label(rp: RestorePoint) -> str:
    record = rp.last_restore_attempt
    if record is None:
        return t("restore_points.list.row.never_restored")
    if record.label == RestoreResultLabel.VERIFIED:
        return t("restore_points.list.row.last_verified")
    if record.label == RestoreResultLabel.RESTORED_WITH_WARNINGS:
        return t("restore_points.list.row.last_warnings")
    if record.label == RestoreResultLabel.PARTIALLY_RESTORED:
        return t("restore_points.list.row.last_partial")
    if record.label == RestoreResultLabel.MISMATCH_AFTER_RESTORE:
        return t("restore_points.list.row.last_mismatch")
    return t("restore_points.list.row.last_failed")


def _last_restore_color(shell, rp: RestorePoint):
    """Color cue for the list row's last-restore status (a light status chip).

    Verified → good, mismatch / failed → warn, never-restored / warnings /
    partial → muted. Falls back to ``muted`` if the palette lacks a key so a
    minimal shell can never raise here.
    """

    record = rp.last_restore_attempt
    muted = shell.COLORS["muted"]
    if record is None:
        return muted
    if record.label == RestoreResultLabel.VERIFIED:
        return shell.COLORS.get("good", muted)
    if record.label in (
        RestoreResultLabel.MISMATCH_AFTER_RESTORE,
        RestoreResultLabel.RESTORE_FAILED,
    ):
        return shell.COLORS.get("warn", muted)
    return muted


def _restore_points_export_dir(shell) -> Path:
    override = getattr(shell, "restore_points_export_dir_override", None)
    if override:
        return Path(override)
    from zd_app.storage.settings_store import _default_user_data_dir
    return _default_user_data_dir() / "restore_points_exports"


__all__ = [
    "RestorePointsScreenState",
    "VIEW_LIST",
    "VIEW_DETAIL",
    "VIEW_CONFIRM",
    "VIEW_IN_PROGRESS",
    "VIEW_RESULT",
    "build",
]
