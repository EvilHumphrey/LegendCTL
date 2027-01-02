"""App shell for the ZD Ultimate Legend wrapper."""

from __future__ import annotations

import ctypes.wintypes as w
import datetime
import functools
import inspect
import logging
import os
import queue
import threading
import time
import traceback
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, replace
from pathlib import Path, PureWindowsPath
from typing import Any, Callable

import dearpygui.dearpygui as dpg

from zd_app.system_dll import load_system_dll
from zd_app.i18n import DEFAULT_LOCALE, SUPPORTED_LOCALES, listed, set_locale, t
from zd_app.models import (
    AppSettings,
    WrapperProfile,
)
from zd_app.services._log_entry import ComposedLogEntry, in_profile
from zd_app.services.button_binding_formatting import format_slot_names, kept_notes
from zd_app.services.device_service import DeviceService, LogEntry, render_log_message
from zd_app.services.diagnostics_service import DiagnosticsService
from zd_app.services.locale_router import LocaleRouter
from zd_app.services.diagnostic_bundle import DiagnosticBundleService
from zd_app.services.module_passport import ModulePassportService
from zd_app.services.restore_point_service import (
    RestorePointService,
    verify_applied_snapshot,
)
from zd_app.services.stick_check.check import StickCheck
from zd_app.services.single_copy import come_to_the_front, own_windows, this_app_is_in_front
from zd_app.services.window_colors import set_title_bar, windows_is_dark
from zd_app.services.title_manager import TitleManager
from zd_app.services.wear_ledger import WearLedgerService
from zd_app.services.wear_ledger.models import (
    PROFILE_APPLY,
    SESSION_END,
    SESSION_START,
)
from zd_app.services.settings_apply_coordinator import (
    ApplyFailure,
    ApplyResult,
    Held,
    SettingsApplyCoordinator,
    NEVER_SENT,
    bind_operation_admission,
    outcome_is_success as _settings_outcome_is_success,
    result_error_text as _settings_result_error_text,
    snapshot_as_sent,
    snapshot_that_went_out,
    with_retry,
)
from zd_app.services.restore_field_formatting import format_field_value
from zd_app.services.write_verification import (
    all_unverified_outcomes,
    attempted_fields_as_sent,
    missing_fields,
    attempted_fields_from_snapshot,
    build_field_outcomes,
    fresh_read,
    summarize_field_outcomes,
    unverified_writes_after_final_read,
    unwritable_slots,
)
from zd_app.services.settings_service import (
    CONTROLLER_PROFILES,
    ButtonSlot,
    ControllerInfo,
    ControllerNotAcceptingWritesError,
    ControllerSessionAdmission,
    ControllerSnapshot,
    MacroSlot,
    PollingRate,
    SettingsService,
    UseProfileResult,
    WriteOutcome,
    empty_controller_snapshot,
    profile_number,
)
from zd_app.services.official_app_summary_service import OfficialAppSummary
from zd_app.services.xinput_poll_service import XInputPollService
from zd_app.storage.restore_point_models import (
    DeviceIdentity,
    IdentityConfidence,
    RestorePointTrigger,
)
from zd_app.storage.restore_point_store import RestorePointStore
from zd_app.storage.settings_store import SettingsStore
from zd_app.storage.snapshot_codec import snapshot_to_dict
from zd_app.storage.wrapper_profile_store import (
    WrapperProfileError,
    WrapperProfileStore,
    slugify,
    unique_display_name,
)
from zd_app.ui import (
    diagnostic_bundle_preview,
    safe_import_model,
    trust_front_door,
    trust_labels,
)
from zd_app.ui.draft import Change, Draft, is_in
from zd_app.ui.fonts import bind_default_font, register_fonts
from zd_app.ui.verification_details import (
    add_write_problem_counts,
    format_verification_outcome,
    verification_field_label,
)
from zd_app.ui.localized_dpg import install_dearpygui_i18n
from zd_app.ui.pages import frame, kit
from zd_app.ui.pages import changes as changes_window
from zd_app.ui.pages.page import SECTIONS, ControllerPage
from zd_app.ui.pages.profiles import NAME_TAG
from zd_app.ui.widgets import dark_switch
from zd_app.ui.safe_import_model import (
    DEFAULT_CHECKED_CATEGORIES,
    RiskCategory,
    SELECTABLE_CATEGORIES,
    coupled_field_omissions,
    current_field_value,
    filtered_snapshot,
    retained_categories,
)
from zd_app.ui.components import (
    card,
    register_card_theme,
    register_destructive_theme,
    register_table_theme,
)
from zd_app.ui.screens import about, controller_guide, diagnostics, live_input, preferences, restore_points, safe_import, stick_check
from zd_app.ui.themes import (
    LEGACY_COLOR_ALIASES,
    SPACE_MD,
    register_global_theme,
    repaint,
    use_palette,
)
from zd_app.version import __build_commit__, __version__


START_PAGE = "profiles"

DELETE_PROFILE_MODAL = "delete_profile_modal"
REPLACE_PROFILE_MODAL = "replace_profile_modal"
APPLY_NO_RESTORE_POINT_MODAL = "apply_no_restore_point_modal"
APPLY_NO_RESTORE_POINT_CONTINUE_BUTTON = "apply_no_restore_point_continue_button"
APPLY_NO_RESTORE_POINT_CANCEL_BUTTON = "apply_no_restore_point_cancel_button"
CLEAR_DIAGNOSTIC_LOGS_CONFIRM_MODAL = "clear_diagnostic_logs_confirm_modal"
CLEAR_DIAGNOSTIC_LOGS_CONFIRM_BUTTON = "clear_diagnostic_logs_confirm_button"
CLEAR_DIAGNOSTIC_LOGS_MODAL_SWAP_DELETE_TAGS = (
    CLEAR_DIAGNOSTIC_LOGS_CONFIRM_MODAL,
    APPLY_NO_RESTORE_POINT_MODAL,
    changes_window.CHANGES_MODAL,
    DELETE_PROFILE_MODAL,
    REPLACE_PROFILE_MODAL,
    "crash_review_modal",
    "first_run_ack_modal",
    safe_import.FILE_MODAL,
    safe_import.PREVIEW_MODAL,
    safe_import.CONFIRM_MODAL,
    safe_import.RESULT_MODAL,
    diagnostic_bundle_preview.PREVIEW_MODAL_TAG,
    restore_points.TAG_DELETE_CONFIRM_MODAL,
)

# Transient first-read-after-burst HID timeout — mitigation constants.
# Observed twice on real hardware 2026-06-10: (1) the first snapshot refresh
# of a fresh app launch, right after the controller enumerated; (2) the
# automatic post-apply re-read one second after "OK: Applied profile 'aa'
# (29 writes)". Both raised "HID read timed out after 1000ms" and both
# succeeded immediately on a manual retry. This matches the
# firmware's want-quiet-time-after-bursts behavior family — see the per-field
# trailer rationale in settings_apply_coordinator. These constants are a
# settle + single-retry MITIGATION, not a characterization; if first-read
# timeouts persist, the follow-up is a hardware characterization pass, not
# more retries.
#
# Settle slept by refresh_from_controller before its single retry after a
# first-read TimeoutError.
READ_TIMEOUT_RETRY_SETTLE_S = 0.3

# Settle slept between an apply write-burst and the automatic post-apply
# refresh_from_controller, so the firmware gets a quiet interval before the
# next feature-report read batch (same rationale as the apply coordinator's
# per-field trailers).
POST_APPLY_READ_SETTLE_S = 0.25

# A threaded HID job that outlives every per-read timeout has effectively
# wedged: the busy flag stays True and all HID flows keep refusing, with only
# a transient banner per click. Past this threshold _tick logs ONE warning
# per job and pins the bar status to apply.busy_long with a counting
# duration, so a stuck busy state is visible instead of silent.
HID_JOB_STALL_WARN_S = 30.0

# How often to ask which profile the controller uses while that's on screen, and how
# long a click waits for that question to be over.
QUIET_LOOK_EVERY_S = 2.0
QUIET_LOOK_AFTER_A_MISS_S = 10.0
QUIET_LOOK_WAIT_S = 0.5

# Buttons that start the long HID flows (Read again and Apply, plus the
# Restore-Points confirm-restore button). While a threaded HID job is in
# flight they are disabled as a set, then re-enabled when the job's completion
# drains — so the busy refusal is visible, not just a swallowed click.
_HID_FLOW_BUTTON_TAGS = (
    frame.READ_TAG,
    frame.DISCARD_TAG,
    frame.APPLY_TAG,
    restore_points.TAG_CONFIRM_RESTORE_BUTTON,
)


class _NothingReadError(Exception):
    """A settings read finished without producing a single value."""


def _snapshot_read_nothing(snapshot: object) -> bool:
    """True when a read produced no value."""

    return isinstance(snapshot, ControllerSnapshot) and snapshot == empty_controller_snapshot()


def threaded_hid_executor(
    job: Callable[[], Any], deliver: Callable[[Any], None]
) -> None:
    """Production HID-job executor: one daemon worker thread per job.

    ``main_zd.py`` passes this as :class:`AppShell`'s ``hid_executor`` so the
    long HID flows run off the render thread. ``job`` must be DPG-free;
    ``deliver`` receives the job's return value — or the BaseException it
    raised — and is thread-safe (it enqueues onto the shell's completion
    queue, drained by :meth:`AppShell._tick` on the render thread). Daemon so
    a wedged HID read can never block process exit.
    """

    def _worker() -> None:
        try:
            result: Any = job()
        except BaseException as exc:  # noqa: BLE001 — routed to on_done, mirroring sync mode
            deliver(exc)
        else:
            deliver(result)

    threading.Thread(target=_worker, name="zd-hid-job", daemon=True).start()


@dataclass(frozen=True)
class _RefreshReadResult:
    """A settings read bound to the controller generation that requested it."""

    snapshot: ControllerSnapshot
    skipped_fields: int
    presence_key: tuple[str, str, str]
    presence_generation: int
    official_summary: OfficialAppSummary | None = None
    controller_info: ControllerInfo | None = None
    glances: dict[int, ControllerSnapshot] = field(default_factory=dict)
    # Whether ``controller_info`` was asked for. A read-back only has settings.
    asked_about_it: bool = True

@dataclass(frozen=True)
class _RefreshReadFailure:
    """A failed settings read carrying the same immutable controller token."""

    error: BaseException
    presence_key: tuple[str, str, str]
    presence_generation: int


@dataclass(frozen=True)
class _RefreshReadDiscard:
    """A refresh refused before touching handles because its token is stale."""

    presence_key: tuple[str, str, str]
    presence_generation: int


@dataclass(frozen=True)
class _ControllerOperationDiscard:
    """A token-bound controller job that must not publish a normal result."""

    presence_key: tuple[str, str, str]
    presence_generation: int
    writes_may_have_occurred: bool


# Matches no connection, so nothing run under it can open one.
_NO_CONNECTION = ControllerSessionAdmission(generation=-1, target_path="")


class _EditSession:
    """The connection one operation belongs to, from the click to its result.

    A connection that isn't open yet at the click is taken when the job opens it.
    The service only opens one to the controller the app is showing. That can
    change meanwhile, so check the presence token again after :meth:`open`.
    """

    def __init__(self, service) -> None:
        self._service = service
        self._admission = self._ask("current_session_admission")
        self._run: Callable[[Callable[[], Any]], Any] | None = None

    def _ask(self, name: str, *args):
        # Looked up on the type, as the coordinators do: a stand-in has no sessions.
        method = getattr(type(self._service), name, None)
        return method(self._service, *args) if callable(method) else None

    def open(self) -> bool:
        """Take the connection. Only for the HID worker.

        If there's none, what's run is refused, also when one could be opened by then.
        """

        if self._admission is None:
            self._admission = self._ask("admit_write_operation")
        is_current, self._run = bind_operation_admission(
            self._service, self._admission or _NO_CONNECTION
        )
        return is_current is None or (self._admission is not None and self._run is not None)

    def run(self, work: Callable[[], Any]) -> Any:
        """Run ``work`` so that none of it can reach another connection."""

        return work() if self._run is None else self._run(work)

    def still_open(self) -> bool:
        """Whether it wasn't closed or replaced, as far as the service knows. No device I/O."""

        return (
            self._admission is None
            or self._ask("session_admission_matches_cached", self._admission) is not False
        )


def _callback_arg_count(callback: Callable) -> int:
    """How many of (sender, app_data, user_data) Dear PyGui itself would pass.

    It counts plain parameters only, so none for ``*args``, and leaves the
    keyword-only ones that bind a loop variable alone.
    """

    code = getattr(callback, "__code__", None)
    if code is None:
        return 0
    return min(3, code.co_argcount - (1 if inspect.ismethod(callback) else 0))


SETTING_LABEL_KEYS = {
    "language": "setting.label.language",
    "colors": "setting.label.colors",
    "logging_verbosity": "setting.label.logging_verbosity",
    "diagnostics_bundle_dir": "setting.label.diagnostics_bundle_dir",
}

APPLY_FAILURE_ROW_LABEL_KEYS = {
    "polling": "apply.failure.row_label.polling",
    "step_size": "apply.failure.row_label.step_size",
    "vibration": "apply.failure.row_label.vibration",
    "deadzones": "apply.failure.row_label.deadzones",
    "sens_left": "apply.failure.row_label.sens_left",
    "sens_right": "apply.failure.row_label.sens_right",
    "axis_inv_left": "apply.failure.row_label.axis_inv_left",
    "axis_inv_right": "apply.failure.row_label.axis_inv_right",
    "trigger_left": "apply.failure.row_label.trigger_left",
    "trigger_right": "apply.failure.row_label.trigger_right",
    "settings_service": "apply.failure.row_label.settings_service",
    **{
        f"binding_{slot.name}": f"apply.failure.row_label.binding_{slot.name}"
        for slot in ButtonSlot
    },
    **{
        f"back_paddle_{slot.name}": f"apply.failure.row_label.back_paddle_{slot.name}"
        for slot in MacroSlot
    },
    "lighting_HOME": "apply.failure.row_label.lighting_home",
    "lighting_LEFT_LIGHT": "apply.failure.row_label.lighting_left",
    "lighting_RIGHT_LIGHT": "apply.failure.row_label.lighting_right",
}

def _macros_replaced(
    now: ControllerSnapshot | None, writing: ControllerSnapshot
) -> dict[str, Held]:
    """The macros, keyboard keys and combos that are gone once ``writing`` is sent.

    Not those with one that can't be put back. See :func:`_front_buttons_replaced`.
    """

    if now is None:
        return {}
    held = now.button_bindings or {}
    extra = now.back_paddle_bindings or {}
    return {
        slot.name: held[slot]
        for slot, mapping in (writing.button_bindings or {}).items()
        if slot in held
        and held[slot].is_writable and not held[slot].is_plain and held[slot] != mapping
    } | {
        slot.name: extra[slot]
        for slot, binding in (writing.back_paddle_bindings or {}).items()
        if slot in extra and extra[slot].macro is not None and extra[slot] != binding
    }


def _asked_about_anyway(change: Change, now: ControllerSnapshot) -> bool:
    """Whether it replaces a macro or key, which is a question of its own."""

    if change.slot is None or change.field == "lighting_zones":
        return False
    held = getattr(now, change.field)[change.slot]
    return not getattr(held, "is_plain", True) or getattr(held, "macro", None) is not None


def _change_label(change: Change) -> str:
    return verification_field_label(
        change.field if change.slot is None else f"{change.field}[{change.slot.name}]"
    )


def _front_buttons_replaced(
    now: ControllerSnapshot, writing: ControllerSnapshot
) -> dict[str, ButtonMapping]:
    """What's gone for good from the front buttons once ``writing`` is sent."""

    held = now.button_bindings or {}
    return {
        slot.name: held[slot]
        for slot in writing.button_bindings or {}
        if slot in held and not held[slot].is_writable
    }


logger = logging.getLogger(__name__)


def _is_unc_path_value(path_value: str) -> bool:
    expanded = os.path.expanduser(os.path.expandvars(str(path_value))).strip()
    if not expanded:
        return False
    drive = PureWindowsPath(expanded).drive.replace("/", "\\").lower()
    return drive.startswith("\\\\") and (
        not drive.startswith("\\\\?\\") or drive.startswith("\\\\?\\unc\\")
    )


_DPG_SAFE_WINDOW_TITLE = "LegendCTL - ZD Ultimate Legend"
_WINDOWED_VIEWPORT_WIDTH = 1480
_WINDOWED_VIEWPORT_HEIGHT = 1040
_WINDOWED_VIEWPORT_MIN_WIDTH = 1180
_WINDOWED_VIEWPORT_MIN_HEIGHT = 760
# See _center_new_windows.
_FRAMES_TO_CENTER = 4
_DEFAULT_VIEWPORT_HEIGHT = 920
# Frames to wait after a geometry-log request before reading + emitting the
# snapshot (_log_geometry): rect sizes / y_scroll_max are only meaningful once a
# frame has rendered the new layout. Doubles as a resize-drag debounce — each
# resize event resets the countdown, so only the settled size is logged.
_GEOMETRY_LOG_SETTLE_FRAMES = 3


def _primary_display_size() -> tuple[int, int] | None:
    try:
        user32 = load_system_dll("user32")
        width = int(user32.GetSystemMetrics(0))
        height = int(user32.GetSystemMetrics(1))
    except Exception:
        return None
    if width <= 0 or height <= 0:
        return None
    return width, height


def _windowed_viewport_kwargs() -> dict[str, int]:
    kwargs = {
        "width": _WINDOWED_VIEWPORT_WIDTH,
        "height": _WINDOWED_VIEWPORT_HEIGHT,
        "min_width": _WINDOWED_VIEWPORT_MIN_WIDTH,
        "min_height": _WINDOWED_VIEWPORT_MIN_HEIGHT,
    }
    display_size = _primary_display_size()
    if display_size is None:
        return kwargs

    screen_width, screen_height = display_size
    width = max(_WINDOWED_VIEWPORT_MIN_WIDTH, min(_WINDOWED_VIEWPORT_WIDTH, screen_width))
    height = max(_WINDOWED_VIEWPORT_MIN_HEIGHT, min(_WINDOWED_VIEWPORT_HEIGHT, screen_height))
    kwargs.update(
        width=width,
        height=height,
        x_pos=max((screen_width - width) // 2, 0),
        y_pos=max((screen_height - height) // 2, 0),
    )
    return kwargs


def _make_result_log_entry(key: str, result, **kwargs) -> LogEntry:
    return _make_log_entry(key, reason=_settings_result_error_text(result), **kwargs)


def _restore_point_covers(rp, writing: ControllerSnapshot, settings_service=None) -> bool:
    """Whether a restore point holds the current value of all that will change.

    A controller without 8-point curves isn't sent any, so there's nothing of
    those to save.
    """

    if getattr(settings_service, "has_8point_sensitivity", None) is False:
        writing = replace(
            writing, sensitivity_left_8point=None, sensitivity_right_8point=None
        )
    saved = rp.snapshot
    for field in fields(ControllerSnapshot):
        if field.name in {"button_bindings", "back_paddle_bindings", "lighting_zones", "motion_settings"}:
            continue
        if getattr(writing, field.name) is not None and getattr(saved, field.name) is None:
            # A saved 8-point curve puts the whole curve back.
            if getattr(saved, f"{field.name}_8point", None) is None:
                return False
    return all(
        set(getattr(writing, name) or {}) <= set(getattr(saved, name) or {})
        for name in ("button_bindings", "back_paddle_bindings", "lighting_zones")
    )


def _apply_banner_message(message: str, success: bool | None) -> str:
    if success is None:
        return message  # Not finished, or not known how it went.
    known_prefixes = (
        "OK:",
        "OK：",
        "Partial:",
        "部分完成：",
        "Failed:",
        "失败：",
        "Apply failed:",
        "应用失败：",
        "Read failed:",
        "读取失败：",
        "Save failed:",
        "保存失败：",
        "Delete failed:",
        "删除失败：",
    )
    if message.startswith(known_prefixes):
        return message
    if success:
        return t("apply.status.success_prefix", message=message)
    return t("apply.status.failure_prefix", message=message)


def _make_log_entry(key: str, **fmt_args) -> LogEntry:
    return LogEntry(
        timestamp=time.strftime("%H:%M:%S"),
        key=key,
        fmt_args=dict(fmt_args),
    )


def _all_read_back(result: ApplyResult) -> bool:
    """Every setting that was sent came back from the controller the same."""

    found = getattr(result, "readback_verification", None)
    return found is not None and not (
        found.mismatched or found.could_not_verify or _write_problems(found)
    )


def _needs_a_look(result: ApplyResult) -> bool:
    """Whether its details should open by themselves."""

    found = getattr(result, "readback_verification", None)
    return bool(
        result.failed
        or getattr(result, "maybe_renamed_paddles", ())
        or (found is not None and found.mismatched)
    )


def _rate_not_kept(found) -> list[LogEntry]:
    """What to say if the controller reads back another polling rate than it was sent."""

    for outcome in getattr(found, "fields", ()):
        if outcome.field_name == "polling_rate" and outcome.verify_matched is False:
            asked, has = outcome.expected_value, outcome.observed_value
            if not (asked and has):
                return []
            notes = [_make_log_entry("apply.result.rate_not_kept", asked=asked, has=has)]
            if asked == format_field_value("polling_rate", PollingRate.HZ_8000):
                notes.append(_make_log_entry("apply.result.rate_needs_firmware"))
            return notes
    return []


def _write_problems(found) -> int:
    """How many fields weren't all written, whether or not something was sent."""

    return found.write_failed + found.not_sent + found.write_unknown


def _known_how_it_went(result: ApplyResult) -> bool | None:
    """``confirmed`` for a result where not everything worked.

    True only if something is known to have failed, and None if sending went
    wrong somewhere. Otherwise what went out did so, and the rest didn't.
    """

    found = getattr(result, "readback_verification", None)
    if result.count_problem("failed"):
        return True
    if result.count_problem("unknown") and not (found is not None and found.mismatched):
        return None
    return False


def _partial_message(key: str, result: ApplyResult, **fmt_args):
    """How many of the settings that were sent arrived, and what became of the others."""

    if result.nothing_sent:
        return _make_log_entry("apply.result.nothing_sent", n=len(result.failed))
    notes = tuple(
        _make_log_entry(f"apply.result.some_{problem}", n=count)
        for problem in ("unknown", "not_sent")
        if (count := result.count_problem(problem))
    )
    return _with_log_note_keys(
        _make_log_entry(
            key,
            m=result.succeeded,
            n=result.sent,
            k=result.count_problem("failed"),
            **fmt_args,
        ),
        note_entries=notes,
    )


def _import_write_state(result: ApplyResult) -> str:
    """What an import's ``controller_write`` is if it can't be "verified"."""

    if result.nothing_sent:
        return "not_performed"
    return "unknown" if result.sent == result.count_problem("unknown") else "sent"


def _with_log_note_keys(
    message: str | LogEntry | ComposedLogEntry,
    *note_keys: str,
    note_entries: tuple[LogEntry, ...] = (),
) -> str | LogEntry | ComposedLogEntry:
    """Append lazy localized notes without rendering the base message early."""

    additions = tuple(key for key in note_keys if key)
    structured_additions = tuple(entry for entry in note_entries if entry)
    if not additions and not structured_additions:
        return message
    if isinstance(message, ComposedLogEntry):
        base = message.base
        existing = message.note_keys
        existing_note_entries = message.note_entries
        timestamp = message.timestamp
    else:
        base = message
        existing = ()
        existing_note_entries = ()
        timestamp = message.timestamp if isinstance(message, LogEntry) else time.strftime("%H:%M:%S")
    return ComposedLogEntry(
        base=base,
        note_keys=tuple(dict.fromkeys((*existing, *additions))),
        timestamp=timestamp,
        note_entries=(*existing_note_entries, *structured_additions),
        controller_profile=getattr(message, "controller_profile", None),
    )


def _translate_or_raw(key: str, raw: str) -> str:
    translated = t(key)
    return raw if translated == f"[{key}]" else translated


def _format_apply_failure_row(failure: "ApplyFailure") -> str:
    label_key = APPLY_FAILURE_ROW_LABEL_KEYS.get(failure.setting_label)
    label = (
        _translate_or_raw(label_key, failure.setting_label)
        if label_key is not None
        else failure.setting_label
    )
    scope_key = (
        "apply.failure.scope.transient"
        if failure.is_transient
        else "apply.failure.scope.device"
    )
    return t(
        "apply.failure.row_format",
        label=label,
        error=_translate_or_raw(failure.error, failure.error),
        scope=t(scope_key),
    )


def _build_default_module_passport_service(
    *,
    wear_ledger: WearLedgerService | None = None,
) -> ModulePassportService:
    """Wire a ModulePassportService against ``<user_data_dir>/module_passport/``.

    The service is UI-free; the Stick Check screen reads it back through
    :attr:`AppShell.module_passport_service`. Tests can inject a tempdir-
    backed instance by passing ``module_passport_service=...`` to the
    AppShell constructor.
    """

    from zd_app.storage.settings_store import initialize_user_data_dir

    return ModulePassportService(
        base_dir=initialize_user_data_dir() / "module_passport",
        wear_ledger=wear_ledger,
    )


def _build_default_diagnostic_bundle_service(
    *,
    module_passport_service: ModulePassportService | None,
    wear_ledger: WearLedgerService | None,
) -> DiagnosticBundleService:
    """Wire a DiagnosticBundleService against ``<user_data_dir>/diagnostic_bundles/``.

    The service is UI-free; the Diagnostics screen exports it. The
    module-passport service + wear ledger flow through the bundle so the
    rendered Markdown can summarise both.
    """

    from zd_app.storage.settings_store import initialize_user_data_dir

    user_data_dir = initialize_user_data_dir()
    return DiagnosticBundleService(
        base_dir=user_data_dir / "diagnostic_bundles",
        module_passport_service=module_passport_service,
        wear_ledger=wear_ledger,
        app_data_dir=user_data_dir,
    )


def _build_default_restore_point_service(
    *,
    settings_service: "SettingsService",
    settings_apply_coordinator: "SettingsApplyCoordinator",
    wear_ledger: WearLedgerService | None = None,
) -> RestorePointService:
    """Wire a RestorePointService against the live SettingsService + the
    shell-owned SettingsApplyCoordinator.

    The store defaults to ``<user_data_dir>/restore_points/`` (a sibling of
    ``wrapper_profiles/`` / ``diagnostics/``). Callers (the apply-pipeline
    hooks below + the manual button + the Restore Points screen) all use the
    same instance so retention pruning and id resolution stay consistent.
    """

    return RestorePointService(
        store=RestorePointStore(),
        settings_service=settings_service,
        apply_coordinator=settings_apply_coordinator,
        app_version=__version__,
        app_build_commit=__build_commit__ or None,
        wear_ledger=wear_ledger,
    )


class AppShell:
    # The menu, and the pages behind each entry. Where there are more than one,
    # they have tabs above the page.
    MENU = (SECTIONS, ("test", "backups", "settings", "help"))
    NAV_SECTIONS = {
        **{section: (section,) for section in SECTIONS},
        "test": ("stick_check", "live_input"),
        "backups": ("restore_points",),
        "settings": ("settings",),
        "help": ("controller_guide", "diagnostics", "about"),
    }
    SCREEN_ALIASES = {
        "Controller Guide": "controller_guide",
        "Diagnostics": "diagnostics",
        "Live Input": "live_input",
        "Stick Check": "stick_check",
        "Restore Points": "restore_points",
        "Settings": "settings",
        "Preferences": "settings",
        "About": "about",
    }

    COLORS = LEGACY_COLOR_ALIASES

    SCREEN_BUILDERS = {
        "controller_guide": controller_guide.build,
        "diagnostics": diagnostics.build,
        "live_input": live_input.build,
        "stick_check": stick_check.build,
        "restore_points": restore_points.build,
        "settings": preferences.build,
        "about": about.build,
    }

    def __init__(
        self,
        device_service: DeviceService,
        diagnostics_service: DiagnosticsService,
        settings_store: SettingsStore,
        settings_service: SettingsService | None = None,
        wrapper_profile_store: WrapperProfileStore | None = None,
        restore_point_service: "RestorePointService | None" = None,
        wear_ledger_service: WearLedgerService | None = None,
        module_passport_service: ModulePassportService | None = None,
        diagnostic_bundle_service: DiagnosticBundleService | None = None,
        hid_executor: Callable[..., None] | None = None,
        xinput_poll_service: "XInputPollService | None" = None,
        stick_check: StickCheck | None = None,
        profile_apply_readback_verification_enabled: bool = True,
        show_if_asked: Callable[[Callable[[], bool]], None] | None = None,
    ):
        self._show_if_asked = show_if_asked
        self.device_service = device_service
        self.diagnostics_service = diagnostics_service
        self.settings_store = settings_store
        self.settings_service = settings_service
        self.show_our_controller_to(settings_service)
        self._apply_coordinator = SettingsApplyCoordinator(settings_service)
        # Phase 1 seam: no user-facing setting. Tests and future operational
        # controls can disable the post-profile-Apply read-only sweep without
        # changing the coordinator's write burst.
        self._profile_apply_readback_verification_enabled = (
            profile_apply_readback_verification_enabled
        )
        # Wear ledger — optional; when None the per-event ledger.append calls
        # below become no-ops. main_zd.py wires a real one; tests can pass an
        # in-memory or temp-dir-backed service to assert event recording.
        self.wear_ledger_service = wear_ledger_service
        self._session_start_emitted = False
        self._session_end_emitted = False
        self.wrapper_profile_store = wrapper_profile_store or WrapperProfileStore()
        self._wrapper_profile_skipped_paths: list[object] = []
        self.settings = settings_store.load()
        # ``How to verify this`` intentionally lets a first-run user inspect
        # proof surfaces before accepting. Keep that session in a distinct
        # pending state so those reads stay open while controller writes do not.
        self._consent_pending_verify = False
        # Safe Import modals the consent re-offer hid, so the gate's exits can
        # put them back. Recorded explicitly rather than "re-show anything
        # hidden": the preview's own titlebar X also hides it, and a stateless
        # restore would resurrect a preview the user dismissed themselves.
        self._consent_reoffer_hidden_tags: tuple[str, ...] = ()
        # A write refused because consent is pending stays in the bar after
        # the banner. Accept withdraws it, so these keep the refusal text(s)
        # shown since the last Accept (one per locale it was rendered in), and
        # what it replaced. See :meth:`_withdraw_consent_refusal_status`.
        self._consent_refusal_texts: tuple[str, ...] = ()
        self._consent_refusal_prior: tuple[tuple, tuple] | None = None
        set_locale(self.settings.language)
        self._locale_router = LocaleRouter()
        self._locale_router.subscribe(self._on_locale_changed)
        self.current_screen = START_PAGE
        # The page about the controller's settings that's open, if one is.
        self.open_page: ControllerPage | None = None
        self.side = "left"  # Of the stick or trigger that's shown.
        self.last_controller_snapshot: ControllerSnapshot | None = None
        self.last_snapshot_ts: float | None = None
        # What was edited in each of the controller's profiles, and the stable
        # identifier of the controller they're for.
        self._drafts: dict[int, Draft] = {}
        self._drafts_of = "unknown"
        # Those that were read over this connection.
        self._profiles_read: set[int] = set()
        # How many writes there had been when each was last read.
        self._writes_at_read: dict[int, object] = {}
        # A few settings of the other profiles, for the cards on the Profiles page.
        self._glances: dict[int, ControllerSnapshot] = {}
        # stable_identifier the cached snapshot was read from.
        self.last_snapshot_identity: str | None = None
        self.last_snapshot_status = ""
        # Keep the structured message as well as its current display text.
        # ``ComposedLogEntry`` disclosure notes must render under the locale at
        # the point the bar is consumed, not the locale that
        # happened to be active when the HID job completed.
        self._apply_status_message: str | LogEntry | ComposedLogEntry | None = None
        self._apply_status_success = False
        self._apply_status_clear_after: float | None = None
        # A message saying nothing was written, and the last write's result then.
        self._unwritten_receipt: tuple[object, object] = (None, None)
        # How the last read went if not everything could be read, and the two
        # results it's newer than: ``_unwritten_receipt`` and the last write's.
        self._read_problem: tuple[LogEntry, bool, object, object] | None = None
        # How many settings the read on screen left out.
        self.last_snapshot_skipped_fields = 0
        # Counts reconnects too quick to see, for pages that keep a read of their own.
        self.connections_lost = 0
        self._bar_height = 0  # Of the bar with Apply.
        self._lost_connection_noted = False
        # The connection a controller profile was picked for. The first read of
        # another one starts with the profile that controller is using.
        self._profile_picked_for: tuple[tuple[str, str, str], int] | None = None
        # Whether that was the app's doing and showed another profile than before.
        self._first_pick_moved = False
        # Set while the app looks by itself which profile is in use.
        self._quiet_look: threading.Event | None = None
        self._quiet_look_is_slow = False
        self._quiet_look_missed = False
        self._last_quiet_look = 0.0
        # The connection whose profile in use wasn't watched for a while.
        self._look_again_for: tuple[tuple[str, str, str], int] | None = None
        # The newest result's message, whether it worked, and the presence key then.
        self._last_result_about: tuple[object, bool, tuple] = (None, False, ())
        # Restore's "in progress" receipt, and the one it replaced.
        self._pending_restore_receipt: tuple[object, object] = (None, None)
        self._last_apply_result: ApplyResult | None = None
        self._last_apply_result_presence_key: tuple[str, str, str] | None = None
        self._last_apply_result_presence_generation: int | None = None
        self._needs_hydration = False
        # Set by attach_settings_service, which the watchdog's thread calls.
        self._check_presence_before_hydration = False
        # Reconnect-while-busy deferral: _tick's reconnect branch must not
        # stop() the settings service while a worker job holds the cached
        # HID handles — it flags this instead, and
        # _tick_settings_service_tasks consumes it once the job drains
        # (mirrors the _needs_hydration deferral).
        self._needs_service_restart = False
        # App-scoped XInput poll worker for the Live Input page.
        # Lazy: constructed on first access (when that page is built)
        # so headless / non-panel sessions never load the XInput DLL or spawn
        # a worker. Stopped in the render-loop teardown below.
        self._xinput_poll_service = xinput_poll_service
        self._dpg_context_ready = False
        self._last_tick = 0.0
        self._last_presence_poll = 0.0
        self._last_connection_state: str | None = None
        # A refresh completion belongs to the exact controller presence
        # generation that started it.  DeviceService.state is mutable and can
        # move from unit A to unit B while the worker is reading, so completion
        # code must never derive ownership from that live object.
        self._controller_presence_generation = 0
        self._observed_controller_presence_key = self._controller_presence_key()
        self._fast_disconnect_force_probe_armed = True
        self._dark_on_screen = True
        self._section_pages: dict[str, str] = {}  # Which page of each was open last.
        # Safe Import preview state. _safe_import_result holds the classified
        # ImportResult across the multi-step preview; _safe_import_selected is
        # the set of RiskCategory the user has checked (Device unchecked by
        # default by design). Both reset on each new scan.
        self._safe_import_result = None
        self._safe_import_selected: set[RiskCategory] = set()
        # The extra buttons the question before an import said lose their macro.
        self._safe_import_macros_named: dict[str, Held] = {}
        self._safe_import_presence_key: tuple[str, str, str] | None = None
        self._safe_import_presence_generation: int | None = None
        self._dpg_viewport_title_seeded = False
        self._title_manager = TitleManager(
            apply_fn=lambda title: set_window_title_unicode(title),
        )
        self._resize_shell_layout_pending = False
        self._centered_windows: dict[int, int] = {}  # How many frames each was placed for.
        # Its own XInput reader, so Live Input can stay as it is meanwhile.
        self.stick_check = stick_check if stick_check is not None else StickCheck()
        self.stick_check_page = None  # The screen's own state, from its first build.
        # Restore Points service. Requires a settings_service for fresh-read
        # capture + apply_coordinator for restore-pipeline writes; tests
        # that construct an AppShell without a SettingsService get a None
        # service and the screen + hooks become no-ops.
        if restore_point_service is not None:
            self.restore_point_service = restore_point_service
        elif self.settings_service is not None:
            self.restore_point_service = _build_default_restore_point_service(
                settings_service=self.settings_service,
                settings_apply_coordinator=self._apply_coordinator,
                wear_ledger=self.wear_ledger_service,
            )
        else:
            self.restore_point_service = None
        # Restore-Points screen view state. Lazily replaced by the screen
        # module's RestorePointsScreenState on first build.
        self.restore_points_screen_state = None
        # Module Passport service. Per-side passports and their saved checks
        # live under <user_data_dir>/module_passport/. Tests can
        # inject a tempdir-backed instance via ``module_passport_service``.
        self.module_passport_service = (
            module_passport_service
            if module_passport_service is not None
            else _build_default_module_passport_service(
                wear_ledger=self.wear_ledger_service,
            )
        )
        # Diagnostic Bundle service. Aggregates module-passport + wear-ledger
        # records into a shareable Markdown / ZIP; main_zd.py wires a real one
        # with the live wear ledger so events flow through to the
        # chronological log.
        self.diagnostic_bundle_service = (
            diagnostic_bundle_service
            if diagnostic_bundle_service is not None
            else _build_default_diagnostic_bundle_service(
                module_passport_service=self.module_passport_service,
                wear_ledger=self.wear_ledger_service,
            )
        )
        self._last_diagnostic_bundle_path = None
        # Per-session set of device product_strings we've already captured a
        # first_readable_connect RP for. The "Trigger model" design simplifies
        # v1 to "capture once per identity per app session" — reconnects of
        # the same controller within the session do NOT re-fire.
        self._first_connect_captured: set[str] = set()
        # HID-job executor seam (worker-thread phase 1). None (default) runs
        # jobs synchronously inline — byte-for-byte the pre-seam behavior the
        # existing suite exercises. main_zd.py passes threaded_hid_executor so
        # production moves the long HID flows (read, apply, restore) off the render thread.
        self._hid_executor = hid_executor
        # True from threaded-job start until its completion drains in _tick.
        # Set and cleared on the render thread only; sync mode never sets it.
        self._hid_job_in_flight = False
        # (on_done, result_or_exception, completes_job) triples pushed by
        # worker threads, drained by _tick on the render thread.
        # completes_job=False marks completions of nested jobs (the post-apply
        # read inside a profile apply) whose enclosing job is still running —
        # only the outermost completion clears the busy flag.
        self._hid_job_completions: queue.Queue = queue.Queue()
        # Thread-local marker letting a jobbed flow invoked from inside a
        # running job (apply's post-apply read) execute inline on the worker
        # while its DPG on_done still drains on the render thread.
        self._hid_job_context = threading.local()
        # Busy-staleness surfacing: monotonic start of the
        # in-flight threaded job, plus once-per-job warn / once-per-second
        # status-refresh latches for _tick_hid_job_staleness.
        self._hid_job_started_monotonic: float | None = None
        self._hid_job_stall_warned = False
        self._hid_job_stall_last_seconds = -1
        # Deferred-UI / modal-swap seam.
        # DPG's empirically-benched modal law (thread-INDEPENDENT): a modal window
        # created in the same pass that another modal was showing —
        # deleted, hidden, or simply left up — exists (children and all)
        # but never becomes visible; no exception, no DPG error anywhere.
        # One rendered frame between the teardown and the create makes it
        # render, and two modals can never show stacked. Modal-opening
        # callbacks queue through _defer_ui_call / _defer_modal_swap and
        # _tick drains ONE pass per frame, giving swap halves their frame
        # gap. Armed only while run()'s render loop is live; unarmed
        # (tests, sync/headless paths) calls execute inline on the
        # caller's thread.
        self._deferred_ui_calls: queue.Queue = queue.Queue()
        self._defer_ui_armed = False
        # No more frames are coming, so nothing may change the screen.
        self._window_closing = False
        # Deferred geometry logging (permanent diagnostic — _log_geometry). A
        # one-slot request that _tick drains a few frames later, once layout has
        # settled: rect sizes / y_scroll_max are only meaningful AFTER a frame
        # renders. Repeated requests reset the countdown, so a continuous resize
        # drag debounces to a single log emitted when the drag stops.
        self._geometry_log_pending = None
        self._geometry_log_countdown = 0
        # Modal-swap arbitration. Exactly one modal transition may own the
        # create slot at a time (see _defer_modal_swap): the generation
        # counter is the ownership token, _pending_modal_swap_keys holds the
        # owner's coalescing key (a re-fired callback with the SAME key is
        # dropped instead of double-queued), and _modal_swap_owner_screen
        # records the screen a screen-scoped transition belongs to so
        # navigating away cancels its create instead of opening it over the
        # destination. _modal_swap_teardown_done latches once the owner's
        # teardown has actually run: from that moment the owner's create is
        # the only thing that can undo the teardown, so a later request may
        # no longer supersede it. Every field is only touched under
        # _modal_swap_lock.
        self._pending_modal_swap_keys: set[str] = set()
        self._modal_swap_lock = threading.Lock()
        self._modal_swap_generation = 0
        self._modal_swap_pending = False
        self._modal_swap_teardown_done = False
        self._modal_swap_owner_screen: str | None = None

    def _record_wear_event(
        self,
        event_type: str,
        *,
        summary: str,
        details: dict | None = None,
    ) -> None:
        """Append a wear-ledger event if a service is wired; otherwise no-op.

        Wraps the underlying service's ``append`` call so callers don't have
        to repeat the ``None`` check at every hook. The wear ledger service
        itself never raises from append, so this helper doesn't need a
        try/except — failures already log inside the service.
        """

        ledger = self.wear_ledger_service
        if ledger is None:
            return
        ledger.append(event_type, summary=summary, details=details)

    def run(self) -> None:
        self.device_service.refresh_state(background=False)
        # Startup discovery establishes the baseline before the first async
        # settings read.  Treating it as a later transition would invalidate
        # that same read on the first render-loop poll.
        self._observed_controller_presence_key = self._controller_presence_key()
        if self.settings_service is not None:
            # It connected before anything was on screen.
            self.settings_service.let_go_of_another_controller()
        self._last_connection_state = self.device_service.state.connection_state
        dpg.create_context()
        dpg.configure_app(manual_callback_management=True)  # See _run_clicks.
        self._dpg_context_ready = True
        install_dearpygui_i18n(dpg)
        register_fonts()
        self._dark_on_screen = self._wants_dark()
        use_palette("dark" if self._dark_on_screen else "light")
        self._setup_theme()
        bind_default_font(self.settings.language)
        self._build_ui()
        if self.settings_service is not None:
            self.refresh_from_controller()
        title = self.window_title()
        dpg.create_viewport(title=_DPG_SAFE_WINDOW_TITLE, **_windowed_viewport_kwargs())
        self._dpg_viewport_title_seeded = True
        self._bind_viewport_resize_callback()
        dpg.setup_dearpygui()
        dpg.show_viewport()
        # A normal window that fits the screen. See _windowed_viewport_kwargs.
        self._resize_shell_layout()
        # Record the real launch geometry once the first frames settle (permanent
        # diagnostic: lets a post-smoke log read recover the startup client
        # height + Home's real y_scroll_max).
        self._request_geometry_log("startup")
        self._set_window_title(title)
        self._show_wanted_colors()
        # First-run acknowledgment gate (clickwrap): the one-time legal accept
        # the user must give before using the app. On a fresh install it is the
        # only modal that can show — prior-run crash reports cannot exist yet —
        # so when the gate shows we skip crash review this launch: two modal=True
        # windows never render stacked (DPG modal law, docs/ARCHITECTURE.md). The
        # trust card is modal=False and does not occupy the modal slot, so it is
        # unaffected. Crash review, if any, surfaces on the next launch (by then
        # the flag is set and the gate is a no-op).
        if not self._show_first_run_acknowledgment_modal_if_needed():
            self._show_crash_review_modal_if_any()

        self._emit_session_start_event()

        # Keep the SetupDi presence cache warm on a background thread so the
        # per-frame tick's refresh_state(allow_probe=False) never blocks the
        # render loop on device enumeration.
        self.device_service.start_presence_primer()

        # Arm the deferred-UI seam only for the lifetime of the render
        # loop: once frames are rendering, modal swaps must be paced one
        # pass per frame through _tick's drain. Before the loop (and in
        # headless paths) there is no showing modal to teardown-race, so
        # _defer_ui_call's unarmed inline path is already correct.
        try:
            self._defer_ui_armed = True
            while dpg.is_dearpygui_running():
                self._tick()
                dpg.render_dearpygui_frame()
                self._run_clicks()
            self._window_closing = True
            self._defer_ui_armed = False
            # Nothing will drain the queue again, so a transition still holding
            # the modal create slot would hold it forever. Free it: a re-armed
            # shell (the suite builds several per process) must start clean.
            self._release_modal_swap_slot()

            self.device_service.stop_presence_primer()
            # Stop the live-diagnostics XInput poll worker if it was ever started
            # (only Live Input and Stick Check do). Idempotent.
            if self._xinput_poll_service is not None:
                self._xinput_poll_service.stop()
            self._emit_session_end_event()
            self._dpg_context_ready = False
            dpg.destroy_context()
        finally:
            # Last, when no more clicks can start one.
            self._stop_stick_check_left_running(closing=True)

    def _emit_session_start_event(self) -> None:
        if self._session_start_emitted:
            return
        self._session_start_emitted = True
        self._record_wear_event(
            SESSION_START,
            summary=f"Wrapper session started (v{__version__})",
            details={
                "app_version": __version__,
                "app_build_commit": __build_commit__ or None,
                "language": self.settings.language,
            },
        )

    def _emit_session_end_event(self) -> None:
        if self._session_end_emitted:
            return
        self._session_end_emitted = True
        self._record_wear_event(
            SESSION_END,
            summary="Wrapper session ended",
            details={
                "app_version": __version__,
                "app_build_commit": __build_commit__ or None,
            },
        )

    def _setup_theme(self) -> None:
        register_global_theme()
        # What components.card(), table() and action_button() use.
        register_card_theme()
        register_table_theme()
        register_destructive_theme()

    def _build_ui(self) -> None:
        self._dpg_context_ready = True
        self._build_main_window()
        self.rebuild_current_screen()
        self.refresh_shell()

    def _build_main_window(self) -> None:
        # Placed by _resize_shell_layout. Only what's inside them scrolls.
        with dpg.window(
            tag="main_window", label=_DPG_SAFE_WINDOW_TITLE, no_resize=False, no_close=True
        ):
            dpg.set_primary_window("main_window", True)
            # That makes the window scroll, so this comes after it.
            dpg.configure_item("main_window", no_scrollbar=True, no_scroll_with_mouse=True)
            dpg.bind_item_theme("main_window", kit._theme("flush"))
            frame.build_menu(self)
            dpg.add_child_window(
                tag="content_region", pos=(frame.MENU_WIDTH, 0), border=False, no_scrollbar=True,
                no_scroll_with_mouse=True,
            )
            frame.build_bar(self)
        self._resize_shell_layout()

    def _content_size(self) -> tuple[int, int]:
        """How wide a page is, and how high the window."""

        width = self._viewport_client_width()
        if width <= 0:
            width = _WINDOWED_VIEWPORT_WIDTH
        return max(width - frame.MENU_WIDTH, 1), self._viewport_client_height()

    def _section(self, screen_id: str) -> str:
        """The menu entry that page is behind."""

        return next(
            (name for name, pages in self.NAV_SECTIONS.items() if screen_id in pages), ""
        )

    def rebuild_current_screen(self) -> None:
        self.open_page = None
        if dpg.does_item_exist("content_region"):
            dpg.delete_item("content_region", children_only=True)
        try:
            self.current_screen = self._canonical_screen_id(self.current_screen)
            section = self._section(self.current_screen)
            if not section:
                self.device_service.log_event(f"Unknown page asked for: {self.current_screen!r}.")
                self.current_screen = section = START_PAGE
            frame.refresh_menu(self, section)
            if section in SECTIONS:
                self.open_page = ControllerPage(
                    self, section, "content_region", self._content_size()
                )
            else:
                frame.build_plain_page(self, self.NAV_SECTIONS[section], self.SCREEN_BUILDERS)
            self.refresh_current_screen()
        except Exception:
            error_text = traceback.format_exc()
            self.device_service.log_event(f"Failed to render {self.current_screen}: {error_text.splitlines()[-1]}")
            self._build_screen_error(error_text)
        # Buttons are made enabled, and the controller can be busy.
        if self.hid_busy:
            self._set_hid_flow_buttons_enabled(False)
        self._request_geometry_log(f"rebuild:{self.current_screen}")

    def rebuild_full_ui(self) -> None:
        """Make everything again, for another language."""

        if dpg.does_item_exist("main_window"):
            dpg.delete_item("main_window")
        self._build_main_window()
        self.rebuild_current_screen()
        self.refresh_shell()
        self._set_window_title(self.window_title())

    def window_title(self) -> str:
        return t("app.window_title")

    def _set_window_title(self, title: str) -> None:
        self._ensure_dpg_safe_window_title()
        self._title_manager.set_title(title)

    def _ensure_dpg_safe_window_title(self) -> None:
        if self._dpg_viewport_title_seeded:
            return
        try:
            dpg.set_viewport_title(_DPG_SAFE_WINDOW_TITLE)
            self._dpg_viewport_title_seeded = True
        except Exception:
            logger.debug("Dear PyGui viewport title update skipped", exc_info=True)

    def _bind_viewport_resize_callback(self) -> None:
        try:
            dpg.set_viewport_resize_callback(lambda *_args: self._queue_resize_shell_layout())
        except Exception:
            logger.debug("Dear PyGui viewport resize callback skipped", exc_info=True)

    def _queue_resize_shell_layout(self) -> None:
        self._resize_shell_layout_pending = True

    def _drain_resize_shell_layout(self) -> None:
        if not self._resize_shell_layout_pending:
            return
        self._resize_shell_layout_pending = False
        self._resize_shell_layout()
        self._centered_windows.clear()

    def _center_new_windows(self) -> None:
        """Dear PyGui opens a question window in the top left corner. This moves it to the middle.

        How high one is that fits itself to its text is known once it's been drawn,
        so it's placed for a few frames, and then stays where it's dragged.
        """

        windows = dpg.get_windows()
        self._centered_windows = {
            window: drawn for window, drawn in self._centered_windows.items() if window in windows
        }
        for window in windows:
            drawn = self._centered_windows.get(window, 0)
            if drawn > _FRAMES_TO_CENTER:
                continue
            # The file picker is in the list too, and can't be moved.
            if not (
                dpg.get_item_type(window) == "mvAppItemType::mvWindowAppItem"
                and dpg.get_item_configuration(window)["modal"]
            ):
                self._centered_windows[window] = _FRAMES_TO_CENTER + 1
                continue
            if not dpg.is_item_shown(window):
                continue
            self._centered_windows[window] = drawn + 1
            wide, high = dpg.get_item_rect_size(window) if drawn else (0, 0)
            wide = wide or dpg.get_item_width(window)
            high = high or dpg.get_item_height(window)
            dpg.set_item_pos(window, [
                max((self._viewport_client_width() - wide) // 2, 0),
                max((self._viewport_client_height() - high) // 2, 0),
            ])

    def _resize_shell_layout(self) -> None:
        if not dpg.does_item_exist("content_region"):
            return
        try:
            width, height = self._content_size()
            bar = self._bar_height = frame.bar_height()
            dpg.configure_item(frame.MENU_TAG, height=height)
            dpg.configure_item("content_region", width=width, height=max(height - bar, 1))
            frame.resize_bar(width)
            dpg.set_item_pos(frame.BAR_TAG, (frame.MENU_WIDTH, height - bar))
            if self.open_page is not None:
                self.open_page.resize(width, height)
            else:
                frame.resize_plain_page(width)
        except Exception:
            logger.debug("Shell layout resize skipped", exc_info=True)
        self._request_geometry_log("resize")

    def _request_presence_rebuild(self, *, only: str | None = None) -> None:
        """Rebuild the current screen after a presence transition.

        With ``only``, just that one: another page can be opened before this runs.
        A page about the controller's settings notices by itself.
        """

        def rebuild() -> None:
            if only not in (None, self._canonical_screen_id(self.current_screen)):
                return
            if self.open_page is not None:
                self.refresh_shell()
            else:
                self.rebuild_current_screen()

        self._defer_ui_call(rebuild)

    def _viewport_client_height(self) -> int:
        try:
            height = dpg.get_viewport_client_height()
        except Exception:
            height = 0
        if not height:
            try:
                height = dpg.get_viewport_height()
            except Exception:
                height = 0
        return int(height or _DEFAULT_VIEWPORT_HEIGHT)

    def _viewport_client_width(self) -> int:
        """Best-effort viewport client width (mirrors _viewport_client_height)."""
        for getter in ("get_viewport_client_width", "get_viewport_width"):
            try:
                width = getattr(dpg, getter)()
            except Exception:
                width = 0
            if width:
                return int(width)
        return -1

    def _request_geometry_log(self, reason: str) -> None:
        """Queue a geometry snapshot to be logged once layout settles.

        Stores only the trigger label + a frame countdown; the DPG reads happen
        later on the render thread in :meth:`_drain_geometry_log`. Repeated calls
        reset the countdown so a continuous resize drag debounces to one log.
        Safe to call before the render loop (e.g. during build): the countdown
        simply elapses on the first frames of the loop.
        """
        self._geometry_log_pending = reason
        self._geometry_log_countdown = _GEOMETRY_LOG_SETTLE_FRAMES

    def _drain_geometry_log(self) -> None:
        """Emit a pending geometry snapshot once its settle countdown elapses.

        Called once per frame from :meth:`_tick` (render thread). No-op until a
        request is pending and the countdown reaches zero.
        """
        if self._geometry_log_pending is None:
            return
        if self._geometry_log_countdown > 0:
            self._geometry_log_countdown -= 1
            return
        reason = self._geometry_log_pending
        self._geometry_log_pending = None
        self._log_geometry(reason)

    def _log_geometry(self, reason: str) -> None:
        """Log current viewport / content-region geometry at INFO.

        Permanent harmless diagnostic. A post-smoke read of ``zd_wrapper.log``
        recovers the operator's REAL maximized client height and each screen's
        real root ``y_scroll_max`` — values the headless overflow probe cannot
        see (it has no knowledge of the operator's window chrome / display
        scale). Reuses the existing ``content_region`` tag + its first child (the
        screen root, the real scroll surface). All DPG reads are
        ``does_item_exist``-guarded and run on the render thread (via
        :meth:`_tick`); a cosmetic failure never disturbs the loop.
        """
        try:
            if not self._dpg_context_ready or not dpg.does_item_exist("content_region"):
                return
            vp_w = self._viewport_client_width()
            vp_h = self._viewport_client_height()
            try:
                clip_h = int(dpg.get_item_rect_size("content_region")[1])
            except Exception:
                clip_h = -1
            root_rect_h = -1
            root_ysm = 0.0
            kids = dpg.get_item_children("content_region", 1) or []
            if kids and dpg.does_item_exist(kids[-1]):
                root = kids[-1]  # Below the tabs, if it has any.
                try:
                    root_rect_h = int(dpg.get_item_rect_size(root)[1])
                except Exception:
                    root_rect_h = -1
                try:
                    root_ysm = float(dpg.get_y_scroll_max(root))
                except Exception:
                    root_ysm = 0.0
            # The PRIMARY window's own scroll — the layer that drew the multi-round
            # phantom far-right bar (its chrome overflowed the viewport while every
            # inner container fit). Logged so a future smoke catches a primary-
            # window regression directly; must be 0.0 in a healthy layout.
            main_window_ysm = 0.0
            if dpg.does_item_exist("main_window"):
                try:
                    main_window_ysm = float(dpg.get_y_scroll_max("main_window"))
                except Exception:
                    main_window_ysm = 0.0
            logger.info(
                "geometry: screen=%s viewport_client=(%d,%d) "
                "content_region_clip_h=%d root_rect_h=%d root_y_scroll_max=%.1f "
                "main_window_y_scroll_max=%.1f trigger=%s",
                self.current_screen,
                vp_w,
                vp_h,
                clip_h,
                root_rect_h,
                root_ysm,
                main_window_ysm,
                reason,
            )
        except Exception:  # pragma: no cover - diagnostic must never block render
            logger.debug("geometry log skipped", exc_info=True)

    def _canonical_screen_id(self, screen: str) -> str:
        return self.SCREEN_ALIASES.get(screen, screen)

    def _build_screen_error(self, error_text: str) -> None:
        with dpg.child_window(parent="content_region", autosize_x=True, autosize_y=True, border=False):
            dpg.add_text(t("ui.screen_error_3bb80ef1"), color=self.COLORS["bad"])
            dpg.add_text(
                t("ui.screen_error.body"),
                wrap=980,
            )
            dpg.add_spacer(height=8)
            with dpg.child_window(height=520, border=True):
                dpg.add_text(error_text, wrap=960)

    def refresh_shell(self) -> None:
        if self.device_service.state.connection_state != "connected":
            self.device_service.state.sync_status = "Disconnected"
        if not self._dpg_context_ready:
            return
        frame.refresh_connection(self)
        if self.open_page is not None:
            self.open_page.refresh()
        frame.refresh_bar(self)
        # A note that got a second line needs more room.
        if dpg.does_item_exist(frame.BAR_TAG) and frame.bar_height() != self._bar_height:
            self._resize_shell_layout()
        diagnostics.refresh_stale_warning(self)
        diagnostics.refresh_trust_matrix(self)

    def attach_settings_service(
        self, settings_service: SettingsService | None
    ) -> None:
        """Late-bind a SettingsService once the watchdog sees the controller.

        The shell is constructed with ``settings_service=None`` when the
        wrapper boots with no controller, and the apply coordinator +
        RestorePointService are wired at construction — so flipping
        ``shell.settings_service`` alone left Safe-Import apply and Restore
        Points dead until restart. Idempotent: a repeat call with the same
        service re-binds harmlessly and never rebuilds an existing
        ``restore_point_service``.
        """

        self.settings_service = settings_service
        self.show_our_controller_to(settings_service)
        self._apply_coordinator.set_settings_service(settings_service)
        if self.restore_point_service is None and settings_service is not None:
            self.restore_point_service = _build_default_restore_point_service(
                settings_service=settings_service,
                settings_apply_coordinator=self._apply_coordinator,
                wear_ledger=self.wear_ledger_service,
            )
        # The watchdog can notice a controller before the presence poll does.
        self._check_presence_before_hydration = True
        self.request_settings_service_hydration()

    def show_our_controller_to(self, settings_service: SettingsService | None) -> None:
        """Keep the service from connecting to a controller the app isn't showing."""

        is_at = getattr(type(self.device_service), "zd_in_state_is_at", None)
        if settings_service is not None and callable(is_at):
            settings_service.confirm_controller = (
                lambda path: self.device_service.zd_in_state_is_at(path)
            )

    def request_settings_service_hydration(self) -> None:
        self._needs_hydration = True

    # -- HID-job executor seam (worker-thread phase 1) -----------------------

    def _run_hid_job(
        self,
        job: Callable[[], Any],
        on_done: Callable[[Any], None],
        *,
        before_start: Callable[[], None] | None = None,
    ) -> bool:
        """Run a long HID flow as a DPG-free ``job`` plus a DPG ``on_done``.

        ``job`` must be strictly DPG-free (service calls, sleeps, logging,
        shell-state bookkeeping); ``on_done`` receives the job's return value
        — or the BaseException it raised — and does all DearPyGui work.

        Sync mode (``hid_executor=None``, the default): job and on_done run
        inline on the caller's thread in today's exact statement order.

        Threaded mode: the executor runs the job off the render thread and
        the completion is queued for :meth:`_tick` to drain on the render
        thread. While a job is in flight, further flows are refused (returns
        False) with a status-bar message and the HID-flow buttons stay
        disabled. A jobbed flow started from INSIDE a running job (the
        profile apply's post-apply read) runs its job inline on the worker
        and queues its on_done — composition without re-entrancy.

        ``before_start`` runs on the calling render thread only after the busy
        gate accepts a top-level job, before any worker is dispatched. Restore
        uses it to retire its old read cache without clearing it on a refused
        job. Nested worker jobs must not supply render-side preparation.
        """

        if getattr(self._hid_job_context, "in_job", False):
            if before_start is not None:
                raise ValueError("render-side preparation requires a top-level HID job")
            # Nested call from a worker-side job: stay on the worker for the
            # job, defer the DPG work to the render thread.
            self._hid_job_completions.put((on_done, self._call_hid_job(job), False))
            return True
        self._finish_quiet_look()
        if self._hid_job_in_flight:
            self._refuse_hid_job()
            return False
        if self._hid_executor is None:
            if before_start is not None:
                before_start()
            on_done(self._call_hid_job(job))
            return True
        if before_start is not None:
            before_start()
        self._hid_job_in_flight = True
        self._hid_job_started_monotonic = time.monotonic()
        self._hid_job_stall_warned = False
        self._hid_job_stall_last_seconds = -1
        self._set_hid_flow_buttons_enabled(False)

        def wrapped_job() -> Any:
            self._hid_job_context.in_job = True
            try:
                return job()
            finally:
                self._hid_job_context.in_job = False

        def deliver(result: Any) -> None:
            self._hid_job_completions.put((on_done, result, True))

        try:
            self._hid_executor(wrapped_job, deliver)
        except BaseException:
            # Executor failed to start the job (e.g. thread-spawn failure):
            # roll back the busy state so the UI isn't wedged, then surface.
            self._hid_job_in_flight = False
            self._hid_job_started_monotonic = None
            self._set_hid_flow_buttons_enabled(True)
            raise
        return True

    @staticmethod
    def _call_hid_job(job: Callable[[], Any]) -> Any:
        try:
            return job()
        except BaseException as exc:  # noqa: BLE001 — on_done re-raises whatever today's code didn't catch
            return exc

    def _look_at_the_profile_in_use(self, now: float) -> None:
        """Notice a switch made on the controller itself, with START + D-Pad.

        Nothing is asked while another window is in front, so not during a game,
        nor on the page that records the sticks, nor while the controller is busy.
        What it said before counts as last read then, and it's asked again after.
        Once it doesn't answer, it isn't known any more, and it's asked less often
        until it does. One that never said it isn't asked at all.
        """

        presence = (self._controller_presence_key(), self._controller_presence_generation)
        if (
            self._hid_executor is None
            or self.settings_service is None
            or self._window_closing
            or now - self._last_quiet_look
            < (QUIET_LOOK_AFTER_A_MISS_S if self._quiet_look_missed else QUIET_LOOK_EVERY_S)
            or not self._dpg_context_ready
            or not (self.profile_in_use is not None or self._look_again_for == presence)
        ):
            return
        if (
            self._hid_job_in_flight
            or self._needs_hydration
            or self._needs_service_restart
            or self.current_screen == "stick_check"
            or not this_app_is_in_front()
        ):
            self._doubt_the_profile_in_use()
            return
        self._last_quiet_look = now
        over = threading.Event()

        def deliver(info: Any) -> None:
            self._hid_job_completions.put((on_done, info, True))
            over.set()

        def on_done(info: Any) -> None:
            if not self._controller_presence_token_is_current(*presence):
                return
            self._fold_controller_info(info if isinstance(info, ControllerInfo) else None)
            self.refresh_shell()

        self._hid_job_in_flight = True
        self._quiet_look_is_slow = False
        self._quiet_look = over
        try:
            self._hid_executor(lambda: self.settings_service.read_info(quick=True), deliver)
        except BaseException:
            self._hid_job_in_flight = False
            self._quiet_look = None
            raise

    def _doubt_the_profile_in_use(self) -> None:
        """It may have changed. It counts as last read until it's asked again."""

        if self.profile_in_use is None:
            return
        self._look_again_for = (
            self._controller_presence_key(), self._controller_presence_generation
        )
        self.device_service.forget_active_profile()
        self.refresh_shell()

    def _finish_quiet_look(self) -> None:
        """Let a look at the profile in use finish, so a click isn't refused for it."""

        if self._quiet_look is None or self._quiet_look_is_slow:
            return
        if self._quiet_look.wait(QUIET_LOOK_WAIT_S):
            self._drain_hid_job_completions()
        else:
            self._quiet_look_is_slow = True  # From now on it's like any other job.

    # -- the controller's four profiles --------------------------------------

    @property
    def edited_profile(self) -> int:
        """The controller's profile that's shown and changed here, from 1."""

        return profile_number(self.settings_service)

    @property
    def profile_in_use(self) -> int | None:
        """The profile the controller said it uses, since it was last connected."""

        state = self.device_service.state
        sources = getattr(state, "summary_sources", None) or {}
        if sources.get("active_profile") != "protocol" or not trust_labels.refreshed_this_connection(
            self.device_service, "active_profile"
        ):
            return None
        return state.active_onboard_profile

    @property
    def will_ask_about_the_profile_in_use(self) -> bool:
        """It said it, but may have switched since, and it wasn't asked again yet."""

        presence = (self._controller_presence_key(), self._controller_presence_generation)
        return (
            self.profile_in_use is None
            and self._look_again_for == presence
            and not self._quiet_look_missed
        )

    def edit_controller_profile(self, number: int) -> bool:
        """Show and change another of the controller's profiles. Sends nothing.

        The controller goes on using the one it uses. Edits that weren't applied stay
        with their profile. What's there is read right after.
        """

        if self.settings_service is None or not self._hid_available_or_refuse():
            return False
        if number == self.edited_profile:
            return True
        left, its = self.edited_profile, self.glance(self.edited_profile)
        if not self.settings_service.select_profile(number - 1):
            self._refuse_hid_job()
            return False
        if its is not None:
            self._glances[left] = its
        self._invalidate_cached_controller_settings(other_profile=True)
        before = (self._controller_presence_key(), self._controller_presence_generation)
        self._controller_presence_generation += 1
        self._profile_picked_for = (
            self._controller_presence_key(), self._controller_presence_generation
        )
        if self._look_again_for == before:
            self._look_again_for = self._profile_picked_for
        self.request_settings_service_hydration()
        self._request_presence_rebuild()
        self.refresh_shell()
        return True

    @property
    def draft(self) -> Draft | None:
        """The settings of the profile that's shown, with what was changed on the pages.

        None until they were read over this connection.
        """

        number = self.edited_profile
        return self._drafts.get(number) if number in self._profiles_read else None

    def glance(self, number: int) -> ControllerSnapshot | None:
        """What one of the controller's profiles had when it was last read, if it was.

        Of one that isn't shown that's only what :meth:`SettingsService.glance` reads.
        """

        if number == self.edited_profile and number in self._profiles_read:
            return self._drafts[number].read
        return self._glances.get(number)

    def _mark_sending(self, snapshot: ControllerSnapshot | None) -> None:
        """Call it before sending to the profile that's shown, so that edits made meanwhile stay.

        Not needed for a Restore, because the pages show no settings during one.
        """

        if snapshot is not None and self.draft is not None:
            self.draft.sending(snapshot)

    def _note_what_went_out(self, snapshot: ControllerSnapshot | None, result) -> None:
        """So that this isn't taken for a change by something else. Part of the job."""

        if (
            snapshot is not None
            and isinstance(result, ApplyResult)
            and (draft := self.draft) is not None
        ):
            draft.sent(snapshot_that_went_out(snapshot, result))

    def _take_read(self, snapshot: ControllerSnapshot, stable_identifier: str) -> None:
        """Show what was read, with the edits that weren't applied still on top.

        They also outlast the controller being unplugged, but don't go to another one.
        """

        if stable_identifier != self._drafts_of:
            self._drafts.clear()
            self._profiles_read.clear()
        self._drafts_of = stable_identifier
        number = self.edited_profile
        begun = getattr(self.settings_service, "setting_writes_begun", None)
        wrote = begun != self._writes_at_read.get(number)
        self._writes_at_read[number] = begun
        if number in self._drafts:
            self._drafts[number].read_again(snapshot, wrote=wrote)
        else:
            self._drafts[number] = Draft(snapshot)
        self._profiles_read.add(number)
        if self.open_page is not None:
            self.open_page.sync()

    @property
    def firmware(self) -> str | None:
        """What the controller said since it was connected."""

        if not trust_labels.refreshed_this_connection(self.device_service, "firmware"):
            return None
        found = self.device_service.state.firmware_version
        return None if found in ("", "Unknown") else found

    def pick_side(self, side: str) -> None:
        self.side = side
        self.refresh_shell()

    @property
    def has_controller(self) -> bool:
        """Whether there's one connected that LegendCTL can change."""

        connected = self.device_service.state.connection_state == "connected"
        return connected and self._device_write_supported()

    def why_nothing(self) -> tuple[str, str, bool]:
        """What to say while there are no settings to show, and whether to offer a read."""

        if self.device_service.state.connection_state != "connected":
            return t("page.state.none"), t("page.state.none.about"), False
        if not self._device_write_supported():
            return t("page.state.other"), t("apply.device_unverified"), False
        if self.hid_busy or self._needs_hydration or self.settings_service is None:
            return t("page.state.reading", number=self.edited_profile), "", False
        return t("page.state.silent"), self.last_snapshot_status, True

    def note(self) -> tuple[str, bool]:
        """The line next to Apply, and whether it's more than that all is well."""

        if self._apply_status_message is not None:
            return (
                _apply_banner_message(
                    render_log_message(self._apply_status_message), self._apply_status_success
                ),
                True,
            )
        draft, number = self.draft, self.edited_profile
        changes = len(draft.changes()) if draft is not None else 0
        wrong = self.device_service.says_a_write_went_wrong or self._read_problem is not None
        lines = []
        if wrong or not changes:
            result = self._last_result_text()
            if not result and draft is not None:
                result = t("bar.as_read", number=number)
            lines.append(result)
        if changes:
            lines.append(t("bar.change" if changes == 1 else "bar.changes", n=changes, number=number))
            lines += map(render_log_message, draft.about)
        elsewhere = [
            t("status.config.slot", slot=other)
            for other, its in sorted(self._drafts.items())
            if its.changes() and (other != number or draft is None)
        ]
        if elsewhere:
            lines.append(t("bar.elsewhere", profiles=listed(elsewhere)))
        return "\n".join(line for line in lines if line), bool(changes or elsewhere or wrong)

    def discard_changes(self) -> None:
        draft = self.draft
        if draft is None:
            return
        draft.discard()
        if self.open_page is not None:
            self.open_page.sync()
        frame.refresh_bar(self)

    def load_saved_profile(self, name: str) -> None:
        """Put a saved profile on the pages. It's sent when Apply is pressed."""

        draft = self.draft
        if draft is None:
            return
        try:
            profile = self.wrapper_profile_store.load(name)
        except WrapperProfileError as exc:
            self._record_local_result(False, t("bar.load_failed", reason=exc))
            self.refresh_shell()
            return
        left = draft.take(profile.snapshot)
        kept = [change for change in draft.changes() if not is_in(profile.snapshot, change)]
        notes = []
        if left:
            notes.append(
                _make_log_entry(
                    "bar.left_out", names=listed(map(verification_field_label, left))
                )
            )
        if profile.maybe_renamed_paddles:
            notes.append(
                _make_log_entry(
                    "apply.result.old_button_names",
                    slots=format_slot_names(profile.maybe_renamed_paddles),
                )
            )
        draft.about = tuple(notes)
        if kept:
            notes.append(
                _make_log_entry("bar.kept", names=listed(map(_change_label, kept)))
            )
        self._record_local_result(
            True,
            _with_log_note_keys(
                _make_log_entry("bar.loaded", name=name, number=self.edited_profile),
                note_entries=tuple(notes),
            ),
        )
        if self.open_page is not None:
            self.open_page.sync()
        self.refresh_shell()

    def save_draft_as(self, name: str, *, replace_existing: bool = False) -> None:
        """Save what the pages show on this PC, also what isn't applied yet."""

        name = (name or "").strip()
        if not self._hid_available_or_refuse():
            return  # Something may be replacing the values that were read.
        draft = self.draft
        if draft is None or not name:
            self._record_local_result(
                False, t("apply.profile.save.no_name" if draft else "apply.profile.save.no_snapshot")
            )
            self.refresh_shell()
            return
        taken = self.wrapper_profile_store.find(name)
        same_name = taken is not None and str(taken.name).strip().casefold() == name.casefold()
        if same_name and not replace_existing:
            self._ask_before_replacing(taken.name)
            return
        snapshot = draft.whole()
        profile = WrapperProfile(name=name, snapshot=snapshot)
        if same_name:
            profile.description = taken.description
            profile.created_at = taken.created_at
        try:
            if same_name:
                self.wrapper_profile_store.save(profile)
            else:
                # "FPS!" and "FPS" share a file name, so one gets a number.
                self.wrapper_profile_store.save_new(profile)
        except WrapperProfileError as exc:
            self._record_local_result(False, t("apply.profile.save.failed", reason=exc))
            self.refresh_shell()
            return
        notes = []
        if left_out := unwritable_slots(snapshot):
            notes.append(
                _make_log_entry("apply.profile.saved_without", slots=format_slot_names(left_out))
            )
        if unread := missing_fields(snapshot, include_device=True):
            notes.append(
                _make_log_entry(
                    "apply.profile.saved_unread",
                    names=listed(map(verification_field_label, unread)),
                )
            )
        self._record_local_result(
            True,
            _with_log_note_keys(
                _make_log_entry(
                    "apply.profile.saved", name=profile.name, number=self.edited_profile
                ),
                note_entries=tuple(notes),
            ),
        )
        if self._dpg_context_ready and dpg.does_item_exist(NAME_TAG):
            dpg.set_value(NAME_TAG, "")
        self.rebuild_current_screen()

    def _ask_before_replacing(self, name: str) -> None:
        unread = missing_fields(self.draft.whole(), include_device=True)
        body = t("save.replace.body", name=name, number=self.edited_profile)
        if unread:
            body += "\n" + t(
                "apply.profile.saved_unread",
                names=listed(map(verification_field_label, unread)),
            )
        presence = (self._controller_presence_key(), self._controller_presence_generation)

        def replace_it() -> None:
            # Another profile, or controller, can be on the pages by now.
            if self._controller_presence_token_is_current(*presence):
                self.save_draft_as(name, replace_existing=True)

        self._ask_first(
            REPLACE_PROFILE_MODAL, t("save.replace.title"), body,
            t("footer.save_as_modal.replace"), replace_it,
        )

    def _ask_first(
        self, tag: str, title: str, body: str, yes: str, on_yes: Callable[[], None]
    ) -> None:
        """Ask before something on this PC is deleted or replaced."""

        def answer(go: bool) -> None:
            if dpg.does_item_exist(tag):
                dpg.delete_item(tag)
            if go:
                on_yes()

        def open_it() -> None:
            with dpg.window(
                tag=tag, label=title, modal=True, no_resize=True, width=440, autosize=True
            ):
                dpg.add_text(body, wrap=400)
                dpg.add_spacer(height=8)
                with dpg.group(horizontal=True):
                    dpg.add_button(label=t("actions.cancel"), callback=lambda: answer(False))
                    dpg.add_button(label=yes, tag=f"{tag}_yes", callback=lambda: answer(True))

        self._defer_modal_swap(open_it, delete_tags=(tag,), key=tag, notify_if_dropped=True)

    def use_controller_profile(self, number: int) -> None:
        """Make the controller use that profile. Its settings stay as they are."""

        if self.settings_service is None or not self._hid_write_available_or_refuse():
            return
        presence = (self._controller_presence_key(), self._controller_presence_generation)
        session = _EditSession(self.settings_service)
        began: list[bool] = []

        def job() -> UseProfileResult | None:
            if not session.open() or not self._controller_presence_token_is_current(*presence):
                return None
            began.append(True)
            return session.run(lambda: self.settings_service.use_profile(number - 1))

        def on_done(result) -> None:
            if isinstance(result, BaseException) and not isinstance(result, Exception):
                raise result
            if not self._controller_presence_token_is_current(*presence):
                if began:
                    self._discard_stale_controller_operation_after_write(*presence)
                else:
                    self._discard_stale_controller_operation(*presence)
                return
            self._record_profile_switch(number, result, began=bool(began))
            self.refresh_shell()

        self._run_hid_job(job, on_done, before_start=self._doubt_the_profile_in_use)

    def _record_profile_switch(self, number: int, result, *, began: bool) -> None:
        record = functools.partial(self._record_settings_apply_result, names_profile=False)
        if not isinstance(result, UseProfileResult):
            if isinstance(result, Exception):
                logger.error("Switching the controller's profile went wrong", exc_info=result)
            if began:
                self.device_service.forget_active_profile()
            key = "unknown" if began else "not_sent"
            record(
                False if began else None,
                _make_log_entry(f"apply.use_profile.{key}", number=number),
                confirmed=None,
            )
            return
        if result.in_use is not None:
            self.device_service.record_protocol_active_profile(result.in_use + 1)
            self._quiet_look_missed = False
        outcome = result.outcome
        if result.in_use is None and outcome not in NEVER_SENT:
            self.device_service.forget_active_profile()
        if outcome in NEVER_SENT:
            record(
                None, _make_log_entry("apply.use_profile.not_sent", number=number)
            )
        elif outcome is WriteOutcome.UNKNOWN:
            record(
                False, _make_log_entry("apply.use_profile.unknown", number=number), confirmed=None
            )
        elif outcome is WriteOutcome.VERIFY_FAILED:
            record(
                False, _make_log_entry(
                    "apply.use_profile.other", number=number, used=result.in_use + 1
                ),
                confirmed=False,
            )
        elif not _settings_outcome_is_success(outcome):
            record(
                False, _make_result_log_entry("apply.use_profile.failed", result, number=number)
            )
        elif result.in_use is None:
            record(
                True,
                _make_log_entry("apply.use_profile.unconfirmed", number=number),
                confirmed=False,
            )
        else:
            record(
                True, _make_log_entry("apply.use_profile.done", number=number)
            )

    def _refuse_hid_job(self) -> None:
        logger.info("HID flow refused: a controller operation is already in flight")
        self._update_apply_status(t("apply.busy"), False)

    def _device_write_supported(self) -> bool:
        """True when the connected controller is an allowlisted ZD Ultimate Legend.

        The load-bearing honesty gate: HID writes (settings apply, deadzone,
        profiles, restore points) are only ever attempted on the verified ZD.
        A generic XInput pad — or no controller — returns False, so the write
        surfaces refuse and label themselves "unverified on this device". The
        read-only XInput live tester is gated separately (it works for any pad).

        Reads ``device_service.state.write_supported`` and fails OPEN (True) only
        for stub states that lack the flag, so sync/headless test paths that
        drive an apply against a bare device_service stub are unaffected;
        production always carries a real ``DeviceState`` whose ``device_class``
        ``refresh_state`` has set, and the HID transport is itself ZD-scoped.
        """

        state = getattr(self.device_service, "state", None)
        return bool(getattr(state, "write_supported", True))

    def _refuse_hid_write_unverified_device(self) -> None:
        logger.info(
            "HID write refused: connected controller is not an allowlisted "
            "ZD Ultimate Legend (read-only on this device)"
        )
        self._update_apply_status(t("apply.device_unverified"), False)

    def _zd_write_allowed_or_refuse(self) -> bool:
        """Device-identity gate for write bursts that DON'T funnel through
        :meth:`_hid_available_or_refuse` (profile apply + restore run on the
        jobbed seam). Surfaces the unverified-device status and returns False
        when the controller isn't an allowlisted ZD; True otherwise.
        """

        if self._device_write_supported():
            return True
        self._refuse_hid_write_unverified_device()
        return False

    @property
    def hid_busy(self) -> bool:
        """True while a threaded HID job is in flight.

        Sync mode (``hid_executor=None``) never sets the underlying flag, so
        this is always False there. Screens read this instead of reaching
        into ``_hid_job_in_flight``, as Restore Points does before its preview. A quiet look at the
        profile in use doesn't count: whoever needs the controller waits for it,
        unless it's slow.
        """

        return self._hid_job_in_flight and (
            self._quiet_look is None or self._quiet_look_is_slow
        )

    def selected_xinput_user_index(self) -> int | None:
        """Return the shared XInput user index (0-3), or ``None`` for Auto.

        Reads ``_xinput_poll_service`` without triggering lazy creation so
        guided checks honor any slot chosen on the Live Input page while headless
        sessions never load XInput eagerly.
        """

        poll_service = self._xinput_poll_service
        if poll_service is None:
            return None
        if getattr(poll_service, "selection_mode", None) != "manual":
            return None
        return poll_service.active_slot

    @property
    def started_xinput_poll_service(self) -> "XInputPollService | None":
        """What reads the controller for the Live Input page, if that was ever open."""

        return self._xinput_poll_service

    @property
    def xinput_poll_service(self) -> "XInputPollService":
        """The same, made when it's first needed. It's kept, and with it the picked player."""

        if self._xinput_poll_service is None:
            self._xinput_poll_service = XInputPollService()
        return self._xinput_poll_service

    def _hid_available_or_refuse(self) -> bool:
        """Busy gate for the synchronous device-touching UI entry points.

        The worker-thread seam keeps the UI live during a 2-9 s threaded
        apply/restore/read, so a render-thread callback that talks to the
        controller directly (slider live-writes, per-tab Apply buttons,
        manual RP capture, Safe-Import apply) could otherwise interleave with
        the in-flight job's burst: SettingsService has no internal lock,
        interleaved writes can trip the firmware's in-burst rejection quirk,
        and concurrent ``_read_response`` loops consume each other's frames.

        Returns True when no job is in flight (always, in sync mode).
        Otherwise surfaces the localized busy status via
        :meth:`_refuse_hid_job` and returns False — callers early-return and
        must NOT queue the refused action.

        First, the device-identity gate: if the connected controller is not an
        allowlisted ZD Ultimate Legend, refuse with the unverified-device status
        and return False BEFORE any widget read or service call — so no HID write
        is attempted on a non-ZD pad. Every synchronous device-touching UI entry
        point already funnels through here, so this one check covers them all.
        """

        if not self._device_write_supported():
            self._refuse_hid_write_unverified_device()
            return False
        self._finish_quiet_look()
        if not self._hid_job_in_flight:
            return True
        self._refuse_hid_job()
        return False

    def _consent_pending_write_allowed_or_refuse(self) -> bool:
        """Refuse a controller write while first-run consent is pending.

        ``_verify`` is deliberately read-only and leaves navigation open.  It
        must not turn into an implicit acceptance path for writes, so the
        affected write entry points call this after their ordinary HID/device
        availability guard.  The status records why the write did not happen,
        and the existing first-run modal is re-offered instead of adding a new
        persistent banner surface.
        """

        if not self._consent_pending_verify:
            return True
        if self._unwritten_receipt[0] not in self._consent_refusal_texts:
            self._consent_refusal_prior = (self._unwritten_receipt, self._last_result_about)
        refusal = t("first_run.pending_write_blocked")
        self._record_local_result(False, refusal)
        if refusal not in self._consent_refusal_texts:
            self._consent_refusal_texts += (refusal,)
        self._reoffer_first_run_gate()
        return False

    def _withdraw_consent_refusal_status(self) -> None:
        """Take down the consent-pending write refusal once consent is given.

        The refusal says "Accept the first-run notice before changing
        controller settings"; after Accept that is no longer true, but the
        bar falls back to it whenever the transient banner is down, and a
        refused Restore has it as the Restore Points screen's own status line.
        Each is withdrawn only while it is still the refusal: anything that has
        replaced it since is newer than the refusal and stays.
        """

        refusals = self._consent_refusal_texts
        prior = self._consent_refusal_prior
        self._consent_refusal_texts = ()
        self._consent_refusal_prior = None
        if not refusals:
            return

        if prior is not None and self._unwritten_receipt[0] in refusals:
            unwritten, about = prior
            self._unwritten_receipt = unwritten
            if self._last_result_about[0] in refusals:
                self._last_result_about = about

        banner_was_refusal = self._apply_status_message in refusals
        if banner_was_refusal:
            self._apply_status_message = None
            self._apply_status_success = False
            self._apply_status_clear_after = None

        rp_state = self.restore_points_screen_state
        rp_refused = (
            rp_state is not None
            and getattr(rp_state, "status_text", None) in refusals
        )
        if rp_refused:
            rp_state.status_text = ""
            rp_state.status_kind = "info"

        if not self._dpg_context_ready:
            return
        if rp_refused and self._canonical_screen_id(self.current_screen) == "restore_points":
            self.rebuild_current_screen()
        self.refresh_shell()

    def _hid_write_available_or_refuse(self) -> bool:
        """Gate a synchronous UI write on device, busy, and consent state.

        Keep this separate from :meth:`_hid_available_or_refuse`: that helper
        also protects user-requested reads, which remain available while the
        first-run acknowledgment is pending. Write roots use this composition
        so a successful busy/device check cannot become a consent bypass.
        """

        return (
            self._hid_available_or_refuse()
            and self._consent_pending_write_allowed_or_refuse()
        )

    def _reoffer_first_run_gate(self) -> None:
        """Re-offer the consent gate from a refused write, through the seam.

        Registry ``DEFECT`` entry for ``_show_first_run_acknowledgment_modal_if_needed``:
        this caller reaches the gate from write entry points that are only
        reachable while another modal is PROVABLY still up -- the Safe Import
        confirm modal owns the button that reaches ``safe_import_apply``. The
        benched modal law covers a predecessor merely left up, so building the
        gate into that pass produced a window that never renders. The startup
        caller is unaffected (fresh context, nothing to race) and stays inline.

        The standing modals are HIDDEN rather than deleted so the user's
        category selections and typed name survive: they consented to a gate,
        not to losing a half-finished import. Which ones were hidden is
        recorded, because only the gate's own exits can put them back and each
        exit wants something different -- see :meth:`_settle_consent_reoffer`.

        Unarmed (no render loop: headless and synchronous paths, the suite's
        mocked shells) there is no rendered frame for the seam to put between
        a teardown and the create, so the hop protects nothing. Calling the
        builder directly keeps the plain synchronous contract, and the builder
        returns before touching Dear PyGui when no context is up. Going through
        the unarmed seam instead runs its teardown inline, and that calls
        ``dpg.does_item_exist`` / ``get_item_configuration`` with no live
        context, which is a native access violation that takes the whole test
        process down.
        """

        if not self._defer_ui_armed:
            self._show_first_run_acknowledgment_modal_if_needed()
            return

        hidden: tuple[str, ...] = ()
        if self._dpg_context_ready:
            hidden = tuple(
                tag
                for tag in (safe_import.CONFIRM_MODAL, safe_import.PREVIEW_MODAL)
                if dpg.does_item_exist(tag)
                and dpg.get_item_configuration(tag).get("show", True)
            )
        self._consent_reoffer_hidden_tags = hidden
        self._defer_modal_swap(
            self._show_first_run_acknowledgment_modal_if_needed,
            delete_tags=("first_run_ack_modal",),
            hide_tags=hidden,
            key="first_run_consent_reoffer",
        )

    def _settle_consent_reoffer(self, *, reshow: bool) -> None:
        """Put back (or clear away) whatever the consent re-offer hid.

        ``reshow=True`` is the accept path: the user stays in the app, so the
        import they were part-way through comes back. It rides the seam because
        the gate is deleted in the calling pass and a show in that same pass is
        the poison shape again.

        ``reshow=False`` is the ``How to verify this`` path: the user has
        navigated to the trust surface, so a hidden modal left behind would be
        stranded with no route back on screen.

        Decline needs neither -- it exits the app -- but it still clears the
        record, so no path leaves stale state behind.
        """

        tags = self._consent_reoffer_hidden_tags
        self._consent_reoffer_hidden_tags = ()
        if not tags or not self._dpg_context_ready:
            return
        if not reshow:
            for tag in tags:
                if dpg.does_item_exist(tag):
                    dpg.delete_item(tag)
            return

        def _reshow() -> None:
            for tag in tags:
                if dpg.does_item_exist(tag):
                    dpg.configure_item(tag, show=True)

        self._defer_modal_swap(_reshow, key="first_run_consent_restore")

    def _set_hid_flow_buttons_enabled(self, enabled: bool) -> None:
        if not self._dpg_context_ready:
            return
        for tag in _HID_FLOW_BUTTON_TAGS:
            try:
                if dpg.does_item_exist(tag):
                    ready = tag != restore_points.TAG_CONFIRM_RESTORE_BUTTON or (
                        restore_points.is_confirmed(self)
                    )
                    dpg.configure_item(tag, enabled=enabled and ready)
            except Exception:
                logger.debug("HID-flow button toggle failed for %r", tag, exc_info=True)
        self.refresh_shell()

    def _drain_hid_job_completions(self) -> None:
        while True:
            try:
                on_done, result, completes_job = self._hid_job_completions.get_nowait()
            except queue.Empty:
                return
            if completes_job:
                # Clear before invoking so an on_done that chains a new flow
                # isn't refused by its own predecessor.
                self._hid_job_in_flight = False
                self._hid_job_started_monotonic = None
                # A quiet one left them as they were. Once it's slow, a page that's
                # built meanwhile turns them off.
                if self._quiet_look is None or self._quiet_look_is_slow:
                    self._set_hid_flow_buttons_enabled(True)
                self._quiet_look = None
            try:
                on_done(result)
            except Exception:
                # Worker-side failures arrive as values in ``result``; an
                # exception HERE is a bug in the render-side handler. Contain
                # it (parity with DPG's own callback-exception handling)
                # rather than killing the render loop.
                logger.exception("HID-job completion handler failed")

    def _defer_ui_call(self, fn: Callable[[], None]) -> None:
        """Run ``fn`` in a later ``_tick`` drain pass on the render thread.

        Building block of the modal-swap seam: DPG eats a modal create
        that shares a pass with
        another modal's teardown — on ANY thread (matrix in
        tools/diag_dpg_modal_thread_visibility.py) — so modal-opening
        flows queue here and :meth:`_drain_deferred_ui_calls` paces the
        queued calls one pass per rendered frame. Most call sites want
        :meth:`_defer_modal_swap`, which splits teardown and create
        across two passes; use this directly only for work that doesn't
        pair a modal create with a same-pass teardown.

        Unarmed — no live render loop (tests, headless/sync paths,
        pre-loop startup) — the call executes inline on the caller's
        thread, preserving the synchronous contract those paths rely on.
        Inline execution is transparent: exceptions propagate to the
        caller exactly as a direct call would. Deferred execution is
        contained by the drain instead.

        Once the window is closing, a worker that is still finishing would
        change a screen that is being taken down, so the call is dropped.
        """

        if self._window_closing:
            return
        if not self._defer_ui_armed:
            fn()
            return
        self._deferred_ui_calls.put(fn)

    def _run_clicks(self) -> None:
        """Run what Dear PyGui wants called for the frame that was just shown.

        By default it does that on a thread of its own, at any later moment. The
        page, its values or the controller could be different by then, and an edit
        would go somewhere it wasn't meant for. Here they're still what was on
        screen. So nothing slow belongs in a callback: that's for a HID job.
        """

        for callback, *args in dpg.get_callback_queue() or ():
            if callback is None:
                continue
            try:
                callback(*args[: _callback_arg_count(callback)])
            except Exception:
                logger.exception("A Dear PyGui callback failed")

    def _drain_deferred_ui_calls(self) -> None:
        """Execute this pass's deferred-UI calls in FIFO order (render thread).

        Bounded to the entries present when the pass starts: a call
        enqueued DURING the drain (e.g. the create half of a modal swap)
        runs on the NEXT pass, after a rendered frame. That frame gap is
        load-bearing — DPG never shows a modal created in the same pass
        another modal was torn down (see :meth:`_defer_modal_swap`).

        Exception parity with :meth:`_drain_hid_job_completions`: a
        raising deferred call is a render-side bug — contain and log it
        rather than killing the render loop, and keep draining so one bad
        call can't starve the calls queued behind it.
        """

        for _ in range(self._deferred_ui_calls.qsize()):
            try:
                fn = self._deferred_ui_calls.get_nowait()
            except queue.Empty:
                return
            try:
                fn()
            except Exception:
                logger.exception("Deferred UI call failed")

    def _release_modal_swap_slot(self, generation: int | None = None) -> bool:
        """Free the modal create slot; return True if this call freed it.

        ``generation`` scopes the release to one transition: a closure
        left over from a superseded transition passes its own token and
        gets False, so it can never release the slot its successor now
        owns. ``None`` releases whatever holds the slot (navigation
        cancellation, render-loop teardown).

        Every release bumps the generation, which is what invalidates the
        released transition's still-queued closures.
        """

        with self._modal_swap_lock:
            if not self._modal_swap_pending:
                return False
            if generation is not None and generation != self._modal_swap_generation:
                return False
            self._pending_modal_swap_keys.clear()
            self._modal_swap_pending = False
            self._modal_swap_teardown_done = False
            self._modal_swap_owner_screen = None
            self._modal_swap_generation += 1
            return True

    def _cancel_screen_owned_modal_swap(self) -> None:
        """Cancel a pending swap owned by the screen being navigated away from.

        Called from :meth:`switch_screen`. A screen-scoped transition
        captured that screen's state when it was requested; letting its
        create run after navigation would open the modal over the
        destination screen and let its Save write back into the screen
        the user just left.
        """

        with self._modal_swap_lock:
            owner = self._modal_swap_owner_screen
            if not self._modal_swap_pending or owner is None:
                return
        self._release_modal_swap_slot()

    def _defer_modal_swap(
        self,
        open_fn: Callable[[], None],
        *,
        delete_tags: tuple[str, ...] = (),
        hide_tags: tuple[str, ...] = (),
        key: str | None = None,
        owner_screen: str | None = None,
        notify_if_dropped: bool = False,
    ) -> None:
        """Tear down modals, let a frame render, then run modal-opening ``open_fn``.

        Encodes DPG's benched modal law (2026-06-11, thread-independent;
        tools/diag_dpg_modal_thread_visibility.py): a modal created in the
        same pass that another modal was showing — deleted, hidden, or
        left up — never becomes visible, and one rendered frame between
        teardown and create cures it. Armed, the teardown runs in the next
        drain pass and ``open_fn`` the pass after (the bounded drain
        guarantees the rendered frame between). Unarmed, teardown and
        ``open_fn`` run inline immediately — the synchronous contract the
        headless suite relies on.

        ``delete_tags`` are deleted; ``hide_tags`` are hidden instead so
        their widget state survives (the preview keeps its typed profile
        name while the apply-confirm modal is up). ``open_fn``'s own
        defensive ``_delete_if_exists`` calls become no-ops by create
        time, making it a pure create — the only shape DPG renders. A hop
        must therefore name in ``delete_tags`` every tag its ``open_fn``
        constructs, or that defensive delete runs INSIDE the create pass
        and re-creates the same-pass pair this seam exists to break.

        **Arbitration — one transition owns the create slot.** Pacing
        alone is not enough: per-key coalescing lets two DIFFERENT sites
        (Delete and Clear Logs, a user click and
        an async job completion) each pass their own key, drain their
        teardowns together and then create two modals in one pass — the
        forbidden shape, reached without any impossibly fast clicking.
        So a request takes the slot from the moment it is accepted until
        its create pass begins, and while it is held:

        * **same ``key`` → dropped.** A re-fired callback would delete and
          recreate the target modal; payload-carrying sites park their
          payload on state and re-read it at create time, so the pending
          transition already produces the right modal.
        * **different ``key`` (or unkeyed), owner's teardown not yet run
          → supersedes.** Last request wins, matching the per-site payload
          policy. The superseded transition's queued closures see a stale
          generation token and abort, so its create never runs: no pass
          ever holds two creates, and a superseded modal cannot land on
          top of its successor. Nothing is lost, because a transition
          whose teardown has not run has had no effect on screen yet.
        * **different ``key``, owner's teardown ALREADY run → dropped.**
          Supersession is refused once the teardown's side effects exist.
          A teardown can hide a modal whose only route back on screen is
          its own transition's create (Save + Apply hides the Safe Import
          preview; Cancel deletes the confirm and re-shows the preview),
          so abandoning the create after the teardown strands the flow:
          the preview stays hidden with no confirm and no way back. The
          alternative — an undo callback per transition — is worse, not
          better: re-showing the predecessor would put a showing modal
          back under the newcomer's create, which is exactly the poison
          this seam exists to break. The cost is one rendered frame in
          which last-request-wins does not hold; the dropped request is
          logged.

        Requests made after the create pass begins are ordinary new
        transitions — that is the deliberate modal-to-modal hop (a button
        inside modal A opening modal B), and those hops name A in their
        own ``delete_tags``.

        **Scope limit — creation is serialised; landed modals are not
        tracked.** The slot covers a transition only from request to
        create. Once the create has run, the modal it built is invisible
        to the arbiter: nothing records that it is standing, and nothing
        stops an unrelated later transition from creating a second modal
        while it is still up. The reachable shape is an asynchronous
        arrival — a threaded apply fails and its failure/Retry modal is
        requested while a modal the user opened meanwhile (Delete is not
        in ``_HID_FLOW_BUTTON_TAGS``, so it stays enabled during a job) is
        showing, and the failure modal's ``delete_tags`` name only its own
        tag. That create then lands in a pass with another modal left up,
        which is the poison condition, and the seam does not currently
        prevent it. What holds it back today is per-site discipline: a
        hop's ``delete_tags`` naming every modal it can follow. Closing
        the class properly needs landed-modal occupancy plus a priority
        order for safety modals, which is a design change, not a tweak
        here. Do not read this arbiter as covering it.

        ``notify_if_dropped`` is for requests a user click made, where the
        caller has not just written a result line of its own. When such a
        request is dropped post-teardown, the bar says so (neutrally): the
        winner's own window is usually the visible result, but its create can
        bail (a stale presence token, a newer apply result), and then the click
        had no visible effect at all. Async requests leave it False, because
        the job that made them has just written its own result line in the
        same tick, and a "try again" over a failure report would invite the
        user to repeat a write they did not ask to repeat.

        ``owner_screen`` scopes a transition to the screen that requested
        it. Such a modal can capture screen state, so its
        create is abandoned if the user navigated away while the swap was
        pending; hops that any screen can have pass nothing. Navigation
        cancels regardless of teardown state, unlike supersession: every
        screen-scoped hop's teardown only deletes its own modal, so the
        cancelled create leaves nothing stranded behind on a screen the
        user has left.

        Work that MUST happen because something was already committed
        (a written profile, a status result, a refreshed bar) does not
        belong inside ``open_fn`` — see
        :meth:`_commit_safe_import_apply_result`. Only the modal
        construction may be cancellable.

        No request can wedge the slot shut. It is released on exactly one
        of: the create pass starting (before ``open_fn`` runs, so an
        ``open_fn`` that raises cannot hold it), a teardown raising, a
        failure to queue the create, supersession by a later request,
        navigation cancelling a screen-scoped transition, or the render
        loop disarming.
        """

        if not self._defer_ui_armed:
            # Unarmed there is no drain and no frame, so the whole swap
            # completes before this call returns: nothing to arbitrate,
            # and the arbiter must stay out of the way of the synchronous
            # contract (a nested inline open must still work). Only the
            # re-entrant same-key drop applies.
            if key is not None:
                if key in self._pending_modal_swap_keys:
                    return
                self._pending_modal_swap_keys.add(key)
            try:
                self._run_modal_swap_teardown(delete_tags, hide_tags)
                open_fn()
            finally:
                if key is not None:
                    self._pending_modal_swap_keys.discard(key)
            return

        # Resolved before the lock: the arbiter never calls out while holding
        # it, so it can stay a plain non-reentrant Lock.
        owner = None if owner_screen is None else self._canonical_screen_id(owner_screen)
        # One critical section decides drop-vs-supersede AND takes the slot, so
        # two threads racing here cannot both conclude they may supersede.
        with self._modal_swap_lock:
            if key is not None and key in self._pending_modal_swap_keys:
                return
            if self._modal_swap_pending and self._modal_swap_teardown_done:
                too_late = True
            else:
                too_late = False
                self._modal_swap_generation += 1
                generation = self._modal_swap_generation
                self._modal_swap_pending = True
                self._modal_swap_teardown_done = False
                self._modal_swap_owner_screen = owner
                self._pending_modal_swap_keys = set() if key is None else {key}
        if too_late:
            # Post-teardown: the owner's create is the only thing that can
            # undo what its teardown did, so it must be allowed to finish.
            logger.info(
                "Modal swap request %s dropped: a transition is mid-teardown",
                key or "<unkeyed>",
            )
            # Queueing the request instead would land its create beside the
            # winner's, which is the shape this arbiter exists to prevent.
            if notify_if_dropped:
                self._update_apply_status(t("shell.modal_request_dropped"), None)
            return

        def run_open() -> None:
            # Release BEFORE opening: the pending window closes when the
            # create starts, and a raising open_fn must not keep the slot.
            if not self._release_modal_swap_slot(generation):
                return  # superseded or cancelled between the two passes
            if owner is not None and owner != self._canonical_screen_id(
                self.current_screen
            ):
                return
            open_fn()

        def teardown_then_defer_open() -> None:
            with self._modal_swap_lock:
                stale = generation != self._modal_swap_generation
                if not stale:
                    # Latched inside the same critical section as the
                    # staleness check: a request that took the lock before
                    # this point superseded us (and we return below), and one
                    # that takes it after is refused. There is no interleaving
                    # in which the teardown runs and a newcomer still wins.
                    self._modal_swap_teardown_done = True
            if stale:
                return
            try:
                self._run_modal_swap_teardown(delete_tags, hide_tags)
                self._defer_ui_call(run_open)
            except BaseException:
                # Don't let a teardown failure wedge the slot: the hop
                # must stay reachable after the contained error.
                self._release_modal_swap_slot(generation)
                raise

        self._defer_ui_call(teardown_then_defer_open)

    def _modal_open_needs_seam(self, tag: str, key: str) -> bool:
        """Whether an inline-built modal must take the seam this time.

        The front-door rule (``safe_import.open_file_select`` is the first
        user): a fresh open with nothing before it builds inline, and anything
        that could share its pass goes through :meth:`_defer_modal_swap`. That
        is a stale copy of the same window (the titlebar X only HIDES a
        ``no_close=False`` window, so the next open would delete and create in
        one pass), the same key already pending, or another transition holding
        the create slot (typically a threaded job's outcome modal requested in
        the tick that re-enabled the button). It narrows the landed-modal race
        rather than closing it; see the scope limit on :meth:`_defer_modal_swap`.
        """

        if not self._dpg_context_ready:
            # No context, no frames: nothing can share a pass, and calling
            # dpg.does_item_exist with no context is a native access violation.
            return False
        if dpg.does_item_exist(tag):
            return True
        with self._modal_swap_lock:
            return key in self._pending_modal_swap_keys or self._modal_swap_pending is True

    @staticmethod
    def _run_modal_swap_teardown(
        delete_tags: tuple[str, ...], hide_tags: tuple[str, ...]
    ) -> None:
        for tag in delete_tags:
            if dpg.does_item_exist(tag):
                dpg.delete_item(tag)
        for tag in hide_tags:
            if dpg.does_item_exist(tag):
                dpg.configure_item(tag, show=False)

    def _tick_hid_job_staleness(self) -> None:
        """Surface a threaded job stuck past HID_JOB_STALL_WARN_S.

        Runs every _tick after the completion drain. One log warning per
        job; the bar status is re-pinned each elapsed second (it would
        otherwise fade after the 5 s status hold) with the counting
        duration. A completing job clears the start marker in the drain, so
        a job that finishes normally never reaches this.
        """

        if not self._hid_job_in_flight or self._hid_job_started_monotonic is None:
            return
        elapsed = time.monotonic() - self._hid_job_started_monotonic
        if elapsed < HID_JOB_STALL_WARN_S:
            return
        seconds = int(elapsed)
        if not self._hid_job_stall_warned:
            self._hid_job_stall_warned = True
            logger.warning(
                "HID job still in flight after %d s; controller flows stay "
                "refused until it completes",
                seconds,
            )
        if seconds != self._hid_job_stall_last_seconds:
            self._hid_job_stall_last_seconds = seconds
            self._update_apply_status(
                t("apply.busy_long", seconds=seconds), False
            )

    def read_current_connection(self) -> None:
        """Explicit Read may admit a new session after continuity was lost.

        Automatic refreshes must never clear the latch: that would let an old
        operation resume against a replacement. Invalidate its UI ownership
        before allowing this separate user action to perform a fresh read.
        """
        if not self._hid_available_or_refuse():
            return
        if (
            self.settings_service is not None
            and getattr(self.settings_service, "connection_requires_readmission", False) is True
        ):
            # Before the new generation, so an open restore preview can still
            # tell a write timeout from a swap.
            self._invalidate_cached_controller_settings()
            self.device_service.forget_this_connection()
            self._controller_presence_generation += 1
            self._end_settings_session()
            self._needs_service_restart = False
            self._needs_hydration = False
            self._request_presence_rebuild()
        self.refresh_from_controller(asked_for=True)

    def _note_a_lost_connection(self) -> None:
        """A quick reconnect that only the settings connection noticed.

        What was read over the last connection isn't current then, and mustn't be
        shown or saved as if it were. How its last read and write went stays.
        """

        if self.settings_service is None or self._hid_job_in_flight:
            return
        lost = (
            getattr(self.settings_service, "connection_requires_readmission", False) is True
        )
        if lost and not self._lost_connection_noted:
            problem = self._read_problem
            self._invalidate_cached_controller_settings(
                status=self.last_snapshot_status if problem is not None else "",
                # A write that ended the connection has just said what didn't go through.
                keep_last_apply=True,
            )
            self._read_problem = problem
            self.device_service.forget_this_connection()
            self.connections_lost += 1
            self._request_presence_rebuild()
        self._lost_connection_noted = lost

    def _end_settings_session(self) -> None:
        """Let the next read connect. If that connection is lost too, it's noted again."""

        self.settings_service.stop()
        self._lost_connection_noted = False

    def refresh_from_controller(
        self,
        *,
        asked_for: bool = False,
        after_write: bool = False,
        _presence_key: tuple[str, str, str] | None = None,
        _presence_generation: int | None = None,
    ) -> None:
        """Read the settings of the profile that's shown, for the pages.

        ``asked_for`` is whether somebody pressed Read. Any other read keeps
        showing that the write before it went wrong. With ``after_write`` it
        keeps showing how that went either way.

        The read itself (a ~27-round-trip HID batch) runs as a HID job — see
        :meth:`_run_hid_job`. With the default sync executor this is inline
        and identical to the pre-seam flow.
        """

        if self.settings_service is None:
            self.last_snapshot_status = t("apply.read.waiting")
            self.last_snapshot_ts = None
            self.device_service.log_i18n_event("log.read.waiting")
            self.refresh_shell()
            return

        if _presence_key is None and _presence_generation is None:
            presence_key = self._controller_presence_key()
            presence_generation = self._controller_presence_generation
        elif _presence_key is not None and _presence_generation is not None:
            # Internal chained flows (notably profile Apply) carry the token
            # that owned their write rather than re-binding to mutable live
            # state after the write completes.
            presence_key = _presence_key
            presence_generation = _presence_generation
        else:
            raise ValueError("controller presence key and generation must be paired")

        def done(outcome) -> None:
            earlier = self._read_problem
            self._refresh_read_on_done(outcome, asked_for=asked_for)
            if after_write and self._read_problem is not earlier:
                self._add_the_read_to_the_result()
                self.refresh_shell()

        self._run_hid_job(
            lambda: self._refresh_read_job_bound(
                presence_key,
                presence_generation,
            ),
            done,
        )

    def _refresh_read_job_bound(
        self,
        presence_key: tuple[str, str, str],
        presence_generation: int,
    ) -> _RefreshReadResult | _RefreshReadFailure | _RefreshReadDiscard:
        """Run a refresh while preserving its immutable controller ownership."""

        if not self._controller_presence_token_is_current(
            presence_key,
            presence_generation,
        ):
            return _RefreshReadDiscard(presence_key, presence_generation)
        if presence_key[:2] == ("connected", "generic_xinput"):
            # Whatever answers now isn't the controller this read is for.
            return _RefreshReadFailure(
                _NothingReadError("not a ZD Ultimate Legend"), presence_key, presence_generation
            )
        try:
            return self._refresh_read_job(presence_key, presence_generation)
        except BaseException as exc:  # noqa: BLE001 - render-side handler preserves scope
            return _RefreshReadFailure(exc, presence_key, presence_generation)

    def _refresh_read_job(
        self,
        presence_key: tuple[str, str, str] | None = None,
        presence_generation: int | None = None,
    ) -> _RefreshReadResult:
        """DPG-free job half of :meth:`refresh_from_controller`.

        Full settings read plus the first-readable-connect RP capture (the
        capture is its own HID read, so it must stay job-side).
        """

        if presence_key is None:
            presence_key = self._controller_presence_key()
        if presence_generation is None:
            presence_generation = self._controller_presence_generation

        controller_info = self._ask_about_the_controller(presence_key, presence_generation)
        snapshot = self._read_all_settings_with_timeout_retry()
        raw_skipped_fields = getattr(
            self.settings_service,
            "last_read_skipped_fields",
            0,
        )
        skipped_fields = (
            int(raw_skipped_fields)
            if isinstance(raw_skipped_fields, (int, float))
            and raw_skipped_fields > 0
            else 0
        )
        # Trigger model #1 — first readable connect. Fire at most
        # once per (product_string, app session) so reconnecting the same
        # controller within one session doesn't spam the vault. The capture
        # itself is best-effort and never blocks the read.
        token_is_current = self._controller_presence_token_is_current(
            presence_key,
            presence_generation,
        )
        if token_is_current:
            self._capture_first_readable_connect(
                presence_guard=lambda: self._controller_presence_token_is_current(
                    presence_key,
                    presence_generation,
                ),
                firmware=controller_info.firmware_version if controller_info else None,
            )
        # A controller that doesn't say which firmware it has and which profile it
        # uses: the official ZD app's "Controller Settings" window may show them, if
        # it's open (source "official_app_ui" -> the trust matrix's amber
        # "From the official app" chip). Only the read-only PowerShell UIA probe
        # runs job-side. Its result is folded into DeviceState on the render-side
        # completion *after* the immutable controller token is checked again.
        # Mutating DeviceState here would let an A-started probe overwrite B if
        # the connected controller changed during the probe's 0.27-3s window.
        official_summary = None
        if token_is_current and controller_info is None:
            try:
                probed_summary = (
                    self.device_service.official_app_summary_service.read_summary(
                        force_refresh=True
                    )
                )
                if isinstance(probed_summary, OfficialAppSummary):
                    official_summary = probed_summary
            except Exception:  # noqa: BLE001 - enrichment never fails the read
                logger.debug("Official app summary scrape failed", exc_info=True)
        return _RefreshReadResult(
            snapshot,
            skipped_fields,
            presence_key,
            presence_generation,
            official_summary,
            controller_info,
            self._glance_at_the_others(presence_key, presence_generation),
        )

    def _glance_at_the_others(self, *presence) -> dict[int, ControllerSnapshot]:
        """A few settings of the profiles that aren't shown. Not worth a retry."""

        glance, seen = getattr(self.settings_service, "glance", None), {}
        for number in range(1, CONTROLLER_PROFILES + 1):
            if number == self.edited_profile or not callable(glance):
                continue
            if not self._controller_presence_token_is_current(*presence):
                break
            found = glance(number - 1)
            if not isinstance(found, ControllerSnapshot) or found.step_size is None:
                break
            seen[number] = found
        return seen

    def _ask_about_the_controller(
        self, presence_key: tuple[str, str, str], presence_generation: int
    ) -> ControllerInfo | None:
        """Its firmware and profile in use. A new connection starts with that profile."""

        ask = getattr(self.settings_service, "read_info", None)
        info = ask() if callable(ask) else None
        if not isinstance(info, ControllerInfo):
            info = None
        connection = (presence_key, presence_generation)
        select = getattr(self.settings_service, "select_profile", None)
        if (
            callable(select)
            and self._profile_picked_for != connection
            and self._controller_presence_token_is_current(*connection)
        ):
            before = self.edited_profile
            select((info.profile_in_use if info is not None else None) or 0)
            self._profile_picked_for = connection
            self._first_pick_moved = self.edited_profile != before
        return info

    def keep_edited_profile(self, *presence) -> None:
        """Stay with the profile that's about to be written to. For the HID worker.

        Without this, the first read of a connection could move to the profile in
        use, and the result would be about one that isn't shown any more.
        """

        if self._controller_presence_token_is_current(*presence):
            self._profile_picked_for = presence

    def _refresh_read_on_done(self, outcome, *, asked_for: bool = False) -> None:
        """DPG on_done half of :meth:`refresh_from_controller`."""

        moved, self._first_pick_moved = self._first_pick_moved, False
        if isinstance(
            outcome,
            (_RefreshReadResult, _RefreshReadFailure, _RefreshReadDiscard),
        ):
            if not self._controller_presence_token_is_current(
                outcome.presence_key,
                outcome.presence_generation,
            ):
                self._discard_stale_refresh_result(
                    outcome.presence_key,
                    outcome.presence_generation,
                )
                return
            if isinstance(outcome, _RefreshReadDiscard):
                # A generation cannot become current again, but keep this
                # fail-closed if a synthetic/direct caller constructs one.
                self._discard_stale_refresh_result(
                    outcome.presence_key,
                    outcome.presence_generation,
                )
                return
            if moved:
                # A question asked before this read named the profile from before.
                # Its answer must not write to this one.
                self._controller_presence_generation += 1
                self._profile_picked_for = (
                    self._controller_presence_key(), self._controller_presence_generation
                )
            if isinstance(outcome, _RefreshReadFailure):
                outcome = outcome.error
                self._fold_controller_info(None)

        if isinstance(outcome, _RefreshReadResult) and _snapshot_read_nothing(
            outcome.snapshot
        ):
            # Refused, failed or skipped throughout. Storing the empty snapshot
            # would timestamp it and let Diagnostics call the settings verified.
            # The official app's summary is a separate source and still counts:
            # its firmware version may explain why nothing could be read.
            if outcome.asked_about_it:
                self._fold_controller_info(outcome.controller_info)
            self._fold_official_summary(outcome.official_summary)
            outcome = _NothingReadError("no settings could be read from the controller")

        if isinstance(outcome, BaseException):
            if not isinstance(outcome, Exception):
                raise outcome  # keep today's `except Exception` scope
            exc = outcome
            self._forget_controller_values()
            self.device_service.record_settings_read(False, asked_for=asked_for)
            # Broad catch is intentional. Includes TimeoutError raised by
            # _default_read_file's HID-read timeout (default
            # 1500ms) — without it, a wedged controller would block startup
            # before dpg.create_viewport runs and the wrapper would never
            # render its UI. Surfacing the failure here lets the wrapper
            # show a "read failed" status string and proceed to viewport
            # creation. SettingsServiceError, OSError, and any other
            # downstream failure flow through the same path.
            if isinstance(exc, TimeoutError):
                self._note_read_problem("apply.read.not_responding")
            elif isinstance(exc, _NothingReadError):
                self._note_read_problem("apply.read.nothing_read")
            else:
                self._note_read_problem("apply.read.failed", reason=exc)
            if (
                isinstance(exc, (TimeoutError, _NothingReadError))
                and not isinstance(exc, ControllerNotAcceptingWritesError)
                and getattr(self.settings_service, "write_timed_out", False) is not True
            ):
                # Firmware older than 1.18 most likely never answers over USB. On
                # its own line.
                self.last_snapshot_status += "\n" + t("apply.read.check_firmware")
            self.device_service.log_i18n_event("log.snapshot.refresh_failed", reason=exc)
            self.refresh_shell()
            return

        snapshot_identity: str | None = None
        if isinstance(outcome, _RefreshReadResult):
            snapshot = outcome.snapshot
            skipped_fields = outcome.skipped_fields
            snapshot_identity = outcome.presence_key[2]
            official_summary = outcome.official_summary
        else:
            snapshot, skipped_fields = outcome
            official_summary = None
        if snapshot_identity is None:
            # Legacy/direct helper callers have no immutable token; keep their
            # established single-positional-argument store contract.
            self._set_last_controller_snapshot(snapshot)
        else:
            self._set_last_controller_snapshot(snapshot, stable_identifier=snapshot_identity)
        self.last_snapshot_ts = time.time()
        self.last_snapshot_skipped_fields = skipped_fields
        self.device_service.record_settings_read(True, asked_for=asked_for)

        if isinstance(outcome, _RefreshReadResult) and outcome.asked_about_it:
            self._fold_controller_info(outcome.controller_info)
        self._fold_official_summary(official_summary)

        self._take_read(snapshot, self.last_snapshot_identity or "unknown")
        self._glances = dict(getattr(outcome, "glances", {}))
        missing = [
            verification_field_label(name)
            for name in missing_fields(snapshot, include_device=True)
        ]
        if skipped_fields:
            self._note_read_problem("apply.read.partial_budget", count=skipped_fields)
        elif missing:
            self._note_read_problem("apply.read.missing_fields", fields=listed(missing))
        else:
            self._read_problem = None
            self.last_snapshot_status = t("apply.read.success")

        if skipped_fields:
            self.device_service.log_i18n_event(
                "log.snapshot.refreshed_partial_budget",
                count=skipped_fields,
            )
        elif missing:
            self.device_service.log_i18n_event(
                "log.snapshot.refreshed_missing",
                fields=listed(missing),
            )
        else:
            self.device_service.log_i18n_event("log.snapshot.refreshed_ok")
        self.refresh_shell()

    def _forget_controller_values(self) -> None:
        """Stop offering values that are no longer known to be current.

        They must not stay editable or saveable until a later read succeeds.
        """

        self._set_last_controller_snapshot(None)
        self.last_snapshot_ts = None
        self._profiles_read.discard(self.edited_profile)

    def _fold_controller_info(self, info: ControllerInfo | None) -> None:
        """Keep what the controller said about itself, or that it didn't say.

        Without an answer, it may have switched since it said which profile it uses.
        If it did say so since it was connected, it's asked again later.
        """

        presence = (self._controller_presence_key(), self._controller_presence_generation)
        has_said_it = self.profile_in_use is not None or self._look_again_for == presence
        self._quiet_look_missed = info is None or info.profile_in_use is None
        self._look_again_for = presence if self._quiet_look_missed and has_said_it else None
        if self._quiet_look_missed:
            self.device_service.forget_active_profile()
        if info is not None:
            self.device_service.record_controller_info(info)

    def _fold_official_summary(self, summary: OfficialAppSummary | None) -> None:
        """Fold a token-checked official-app summary into the device state."""

        if summary is None:
            return
        retained = self.device_service._apply_official_app_summary(summary)
        self.device_service.log_i18n_event(
            "log.read.official_summary_protocol_retained"
            if retained
            else "log.read.official_summary"
        )

    def _read_all_settings_with_timeout_retry(self) -> ControllerSnapshot:
        """One full settings read, with a single settle+retry on TimeoutError.

        Mitigation for the transient first-read-after-burst timeout observed
        twice on hardware 2026-06-10 (see READ_TIMEOUT_RETRY_SETTLE_S). Only
        a reply TimeoutError on the first attempt triggers the retry. A
        controller that stopped accepting writes has latched its session, so a
        retry could only read nothing; that and any other
        exception — and anything the retry itself raises — propagates to the
        caller's existing failure handling unchanged.
        """

        try:
            return self.settings_service.get_all_settings()
        except ControllerNotAcceptingWritesError:
            raise
        except TimeoutError:
            logger.info(
                "first read timed out; settling %.1fs and retrying once",
                READ_TIMEOUT_RETRY_SETTLE_S,
            )
            time.sleep(READ_TIMEOUT_RETRY_SETTLE_S)
            return self.settings_service.get_all_settings()

    def _prepare_controller_snapshot_for_restore(self) -> None:
        """Retire the pre-restore read on the render thread before writes start.

        Nothing may show or reuse the old settings while Restore is writing.
        """

        self._set_last_controller_snapshot(None)
        self.last_snapshot_ts = None
        self.last_snapshot_status = ""
        self._profiles_read.discard(self.edited_profile)
        self._last_apply_result = None
        self._last_apply_result_presence_key = None
        self._last_apply_result_presence_generation = None
        # This accepted Restore supersedes the previous manual-write receipt.
        # Replace the canonical fallback as well as the transient banner, so a
        # later refresh/navigation cannot resurrect the previous action. This
        # is pending, not a successful/failed write to record in DeviceService.
        pending_restore = _make_log_entry("restore_points.in_progress.title")
        self._pending_restore_receipt = (
            pending_restore,
            getattr(self.device_service, "last_apply_result", None),
        )
        self.device_service.last_apply_result = pending_restore
        self._apply_status_message = None
        self._apply_status_success = False
        self._apply_status_clear_after = None
        if self._dpg_context_ready:
            self._update_apply_status(pending_restore, None)
            self.refresh_shell()

    def _publish_restore_readback(
        self,
        snapshot: ControllerSnapshot | None,
        presence_key: tuple[str, str, str],
        presence_generation: int,
        *,
        keep_problem: bool = False,
    ) -> None:
        """Publish Restore's existing readback, never its requested target.

        Reuse normal read hydration and its render-side identity check without
        issuing another HID read. Missing or failed reads leave Save Current
        blocked instead of reviving the invalidated pre-restore snapshot.
        """

        if not self._controller_presence_token_is_current(
            presence_key, presence_generation
        ):
            self._discard_stale_controller_operation_after_write(
                presence_key, presence_generation
            )
            return
        if snapshot is None:
            self.last_snapshot_status = t("device_vs_profile.read_failed")
            self.device_service.record_settings_read(False)
            if self._dpg_context_ready:
                self.refresh_shell()
            return
        self._refresh_read_on_done(
            _RefreshReadResult(
                snapshot, 0, presence_key, presence_generation, asked_about_it=False
            ),
            asked_for=True,
        )
        # What was written says how reading it back went. An import can be about a
        # few settings, so it says what else couldn't be read.
        if not keep_problem:
            self._read_problem = None

    def _record_settings_apply_result(
        self,
        success: bool | None,
        message: str | LogEntry | ComposedLogEntry,
        *,
        confirmed: bool | None = True,
        no_restore_point: bool = False,
        names_profile: bool | None = None,
    ) -> None:
        """Log and show a result. ``success`` is None when nothing was written,
        so there is no write to call a success or a failure. ``confirmed`` is False
        for what was sent and not (all) read back the same, and None if it isn't
        known whether it was sent. What was written names the profile.
        ``names_profile`` is for what does so without, because it says what the
        profile has, or doesn't."""

        if no_restore_point:
            message = _with_log_note_keys(message, "apply.result.no_restore_point_note")
        structured = isinstance(self.device_service, DeviceService) or isinstance(
            message, ComposedLogEntry
        )
        if success is not None if names_profile is None else names_profile:
            message = in_profile(message, self.edited_profile)
        record_message = message if structured else render_log_message(message)
        if success is not None:
            self.device_service.record_apply_result(
                success,
                record_message,
                **({} if confirmed else {"confirmed": confirmed}),
            )
        else:
            self._note_nothing_written(record_message)
        self._last_result_about = (
            record_message,
            bool(success),
            self._controller_presence_key(),
        )
        # "OK" and "Failed" are only for what's known.
        self._update_apply_status(message, success if confirmed else None)

    def _record_local_result(self, success: bool, message: str | LogEntry | ComposedLogEntry) -> None:
        """The same for something that only changed this PC, like a saved profile."""

        self._note_nothing_written(message)
        self._last_result_about = (message, success, self._controller_presence_key())
        self._update_apply_status(message, success)

    def _note_nothing_written(self, message: str | LogEntry | ComposedLogEntry) -> None:
        device_service = self.device_service
        if isinstance(message, str):
            device_service.log_event(message)
        else:
            device_service.event_log.appendleft(message)
        # The device service keeps the last write's result, and reports quote it.
        # A Restore that turned out to write nothing didn't replace that one.
        pending, before = self._pending_restore_receipt
        if pending is not None and device_service.last_apply_result is pending:
            device_service.last_apply_result = before
        self._unwritten_receipt = (message, device_service.last_apply_result)

    def _note_read_problem(self, key: str, **fmt_args) -> None:
        """A read that failed or left something out, until the next result.

        If the status is still about a write that went wrong, both are shown.
        """

        problem = _make_log_entry(key, **fmt_args)
        self.last_snapshot_status = render_log_message(problem)
        self._read_problem = (
            problem,
            self.device_service.says_a_write_went_wrong is True,
            self._unwritten_receipt,
            self.device_service.last_apply_result,
        )

    def _add_the_read_to_the_result(self) -> None:
        """For a write whose own read was done first: say that it fell short, too."""

        if self._read_problem is not None:
            self._read_problem = (
                self._read_problem[0],
                True,
                self._unwritten_receipt,
                self.device_service.last_apply_result,
            )

    def _last_result_text(self) -> str:
        """The newest result for the bar, which may be that nothing was written."""

        message, last_write = self._unwritten_receipt
        if message is not None and last_write is self.device_service.last_apply_result:
            result = render_log_message(message)
        else:
            result = _last_apply_result_text(self.device_service)
        if self._read_problem is not None:
            problem, with_result, unwritten, last_write = self._read_problem
            if (
                unwritten is self._unwritten_receipt
                and last_write is self.device_service.last_apply_result
            ):
                problem_text = render_log_message(problem)
                return f"{result} {problem_text}" if with_result else problem_text
        return result

    def _with_sensitivity_downgrade_notice(
        self,
        message: str | LogEntry | ComposedLogEntry,
        apply_result: ApplyResult,
    ) -> str | LogEntry | ComposedLogEntry:
        note_keys = []
        note_entries: list[LogEntry] = []
        # A Retry also has what the Apply before it wrote. This is about what was sent now.
        sent = set(getattr(apply_result, "attempted_labels", ()))
        if sent.intersection(getattr(apply_result, "sensitivity_downgrades", ())):
            note_keys.append("apply.result.sens_8point_downgraded")
        if getattr(apply_result, "left_out_curves", ()):
            note_keys.append("apply.result.sens_curve_left_out")
        kept = getattr(apply_result, "kept_bindings", ())
        for key, slots in kept_notes(kept):
            note_entries.append(_make_log_entry(key, slots=slots))
        renamed = getattr(apply_result, "maybe_renamed_paddles", ())
        if renamed:
            note_entries.append(
                _make_log_entry(
                    "apply.result.old_button_names", slots=format_slot_names(renamed)
                )
            )
        verification = getattr(apply_result, "readback_verification", None)
        if verification is None:
            if sent.intersection(getattr(apply_result, "unverified_writes", ())):
                note_keys.append("apply.result.write_unverified")
        elif verification.mismatched > 0:
            note_entries += _rate_not_kept(verification)
            note_entries.append(
                _make_log_entry(
                    "apply.result.readback_mismatch",
                    n=verification.mismatched,
                )
            )
        elif verification.could_not_verify > 0:
            note_entries.append(
                _make_log_entry(
                    "apply.result.readback_unconfirmed",
                    n=verification.could_not_verify,
                )
            )
        elif verification.verified_matched > 0 and not _write_problems(verification):
            # Only claim "all readable changes were confirmed" when at least one
            # field was actually confirmed AND no write failed. verified_matched
            # deliberately counts a write-failed field whose read-back matches
            # (pre-existing value == requested value is real evidence for the
            # details view), so without the second check an all-writes-failed
            # Apply could read back coincidentally-matching values and emit the
            # all-verified note right after the partial-failure result. Any write
            # failure suppresses this note; the partial-apply path carries the
            # disclosure. (The synthesized whole-sweep-failure path lands here
            # with verified_matched=0 and is silent for the same reason.)
            note_entries.append(_make_log_entry("apply.result.readback_all_verified"))
        return _with_log_note_keys(
            message,
            *note_keys,
            note_entries=tuple(note_entries),
        )

    def list_wrapper_profiles(self) -> list[WrapperProfile]:
        try:
            result = self.wrapper_profile_store.list_profiles()
            if isinstance(result, tuple) and len(result) == 2:
                profiles, skipped = result
            else:
                profiles, skipped = result, []
            self._wrapper_profile_skipped_paths = list(skipped)
            return list(profiles)
        except Exception as exc:
            logger.warning("Failed to list wrapper profiles: %s", exc)
            self._wrapper_profile_skipped_paths = []
            return []

    def wrapper_profiles_skipped_count(self) -> int:
        return len(self._wrapper_profile_skipped_paths)

    # -- Restore-Points apply-pipeline helpers ------------------------------

    def _capture_restore_point_safe(
        self,
        trigger: RestorePointTrigger,
        *,
        title: str | None = None,
        presence_guard: Callable[[], bool] | None = None,
        reuse_identical: bool = False,
        firmware: str | None = None,
    ):
        """Capture a restore point without ever crashing the calling flow.

        Wraps :meth:`RestorePointService.capture` in a broad try/except —
        capture failures never raise through a user action. The caller owns the
        flow-specific policy: Safe Import fails closed, while normal applies may
        continue only after the user explicitly accepts the missing checkpoint.
        Returns the
        :class:`~zd_app.storage.restore_point_models.RestorePoint` on
        success, ``None`` on no-service or any exception.
        """

        service = getattr(self, "restore_point_service", None)
        if service is None:
            return None
        identity = self._current_device_identity(firmware)
        capture_stable_identifier = str(
            getattr(self.device_service.state, "stable_identifier", "unknown")
            or "unknown"
        )
        try:
            capture_kwargs = {
                "title": title,
                "device_identity": identity,
            }
            if presence_guard is not None:
                capture_kwargs["presence_guard"] = presence_guard
            if reuse_identical:
                capture_kwargs["reuse_identical"] = True
            rp = service.capture(trigger, **capture_kwargs)
            return rp
        except Exception:
            logger.exception(
                "Restore-point capture failed for trigger %r",
                trigger.type,
            )
            return None

    def _open_no_restore_point_confirm(
        self,
        *,
        on_continue: Callable[[], None],
        on_cancel: Callable[[], None] | None = None,
        macros: tuple[str, ...] = (),
        front: tuple[str, ...] = (),
        undoable: bool = False,
    ) -> None:
        """Ask before a normal apply proceeds without a restore point.

        Or before it replaces the ``macros``, keys and combos on those buttons, or the
        ones on ``front`` buttons that can't be put back. With a restore point
        (``undoable``) that's all it asks about.

        Render-thread-only. Job-side callers post it through
        :meth:`_defer_modal_swap`; an edit of one setting opens it once its
        job couldn't save one. Being render-side is not enough on its own: the modal
        law is thread-independent, so this follows the front-door rule
        (:meth:`_modal_open_needs_seam`). A fresh open builds inline; an open
        while another transition holds the create slot (or its own key is
        pending) takes the seam. This modal's titlebar X runs ``on_close``,
        which deletes it, so no stale copy normally survives; the stale-copy
        branch is defensive. A request the arbiter drops leaves the write
        unstarted, the same outcome as Cancel; ``user_request`` (an edit of one
        setting) also says so in the bar.

        What Continue sends is decided before this opens, so it doesn't matter
        which screen is showing by then.
        """

        cancel = on_cancel or (lambda: None)
        if not self._dpg_context_ready:
            # There is no visible confirmation surface in a headless path, so a
            # normal apply cannot silently proceed without the checkpoint.
            self.device_service.log_i18n_event("actions.cancel")
            cancel()
            return
        swap_key = "apply_no_restore_point_confirm"
        open_it = functools.partial(
            self._open_no_restore_point_confirm_now, on_continue, cancel,
            macros=macros, front=front, undoable=undoable,
        )
        if self._modal_open_needs_seam(APPLY_NO_RESTORE_POINT_MODAL, swap_key):
            self._defer_modal_swap(
                open_it,
                delete_tags=(APPLY_NO_RESTORE_POINT_MODAL,),
                key=swap_key,
            )
            return
        open_it()

    def _open_no_restore_point_confirm_now(
        self,
        on_continue: Callable[[], None],
        cancel: Callable[[], None],
        *,
        macros: tuple[str, ...] = (),
        front: tuple[str, ...] = (),
        undoable: bool = False,
    ) -> None:
        if dpg.does_item_exist(APPLY_NO_RESTORE_POINT_MODAL):
            dpg.delete_item(APPLY_NO_RESTORE_POINT_MODAL)

        def continue_without_restore_point() -> None:
            if dpg.does_item_exist(APPLY_NO_RESTORE_POINT_MODAL):
                dpg.delete_item(APPLY_NO_RESTORE_POINT_MODAL)
            on_continue()

        def cancel_without_restore_point() -> None:
            if dpg.does_item_exist(APPLY_NO_RESTORE_POINT_MODAL):
                dpg.delete_item(APPLY_NO_RESTORE_POINT_MODAL)
            self.device_service.log_i18n_event("actions.cancel")
            cancel()

        with dpg.window(
            tag=APPLY_NO_RESTORE_POINT_MODAL,
            label=t(
                "apply.no_restore_point.title" if not undoable
                else "apply.macros.title"
            ),
            modal=True,
            no_resize=True,
            width=520,
            autosize=True,
            on_close=cancel_without_restore_point,
        ):
            lines = [t("apply.macros.replaced", slots=format_slot_names(macros))] if macros else []
            if macros and undoable:
                lines.append(t("apply.macros.undo"))
            if front:
                lines.append(t("apply.front.replaced", slots=format_slot_names(front)))
            if not undoable:
                lines.append(t("apply.no_restore_point.body"))
            lines += [
                t("apply.goes_into_profile", number=self.edited_profile),
            ]
            dpg.add_text("\n".join(lines), wrap=480)
            dpg.add_spacer(height=10)
            with dpg.group(horizontal=True):
                dpg.add_button(
                    label=t(
                        "apply.macros.continue" if undoable else "apply.no_restore_point.continue"
                    ),
                    width=230,
                    callback=continue_without_restore_point,
                    tag=APPLY_NO_RESTORE_POINT_CONTINUE_BUTTON,
                )
                dpg.add_button(
                    label=t("actions.cancel"),
                    width=100,
                    callback=cancel_without_restore_point,
                    tag=APPLY_NO_RESTORE_POINT_CANCEL_BUTTON,
                )

    def _publish_apply_result_for_presence(
        self,
        apply_result: ApplyResult,
        presence_key: tuple[str, str, str],
        presence_generation: int,
    ) -> None:
        """Publish a result together with the controller token that owns it."""

        self._last_apply_result = apply_result
        self._last_apply_result_presence_key = presence_key
        self._last_apply_result_presence_generation = presence_generation

    def _capture_first_readable_connect(
        self,
        *,
        presence_guard: Callable[[], bool] | None = None,
        firmware: str | None = None,
    ) -> DeviceIdentity | None:
        """Capture the RP. For the HID worker, so no DearPyGui.

        Returns the device identity when a NEW restore point was captured,
        else ``None``.
        """

        if self.restore_point_service is None:
            return None
        identity = self._current_device_identity(firmware)
        key = identity.product_string or "__unknown__"
        if self.edited_profile != 1:
            key += f" Profile {self.edited_profile}"
        if key in self._first_connect_captured:
            return None
        rp = self._capture_restore_point_safe(
            RestorePointTrigger(
                type="first_readable_connect",
                source_label="First readable connect",
                reason=(
                    f"Created automatically after the first successful read for "
                    f"{key} this session"
                ),
            ),
            presence_guard=presence_guard,
            # Every launch used to add a copy, pushing out older, more useful ones.
            reuse_identical=True,
            firmware=firmware,
        )
        if rp is None:
            return None
        self._first_connect_captured.add(key)
        return identity

    def _manual_write_stable_identifier(self) -> str:
        """Return the device identity that currently owns a manual write."""

        state = self.device_service.state
        return str(getattr(state, "stable_identifier", "unknown") or "unknown")

    def _controller_presence_key(self) -> tuple[str, str, str]:
        """Return the current connection/class/identity tuple as plain values."""

        state = self.device_service.state
        return (
            str(getattr(state, "connection_state", "no_device") or "no_device"),
            str(getattr(state, "device_class", "none") or "none"),
            str(getattr(state, "stable_identifier", "unknown") or "unknown"),
        )

    def _controller_presence_token_is_current(
        self,
        presence_key: tuple[str, str, str],
        presence_generation: int,
    ) -> bool:
        return (
            presence_generation == self._controller_presence_generation
            and presence_key == self._controller_presence_key()
        )

    def _observe_controller_presence(
        self,
    ) -> tuple[tuple[str, str, str], tuple[str, str, str], bool]:
        """Advance the render-side generation when presence identity changes."""

        previous = self._observed_controller_presence_key
        current = self._controller_presence_key()
        changed = current != previous
        if changed:
            self._controller_presence_generation += 1
            self._observed_controller_presence_key = current
            self._forget_result_of_another_controller()
        return previous, current, changed

    def _forget_result_of_another_controller(self) -> None:
        """Once a controller is connected, don't show what an earlier one did.

        That something didn't work, or may have reached the controller that left,
        stays until the next result.
        """

        now = self._controller_presence_key()
        if now[0] != "connected":
            return
        message, worked, then = self._last_result_about
        unwritten, last_write = self._unwritten_receipt
        newest = self.device_service.last_apply_result
        if then != now or message is None or message not in (newest, unwritten):
            self.device_service.forget_last_write()
        if unwritten is not None and last_write is newest:
            newest = unwritten
        if message is newest and not worked and (then[:1] != ("connected",) or then == now):
            return
        self._unwritten_receipt = (None, None)
        self._pending_restore_receipt = (None, None)
        self.device_service.last_apply_result = None
        self._clear_apply_banner()

    def _clear_apply_banner(self) -> None:
        self._apply_status_message = None
        self._apply_status_success = False
        self._apply_status_clear_after = None

    @staticmethod
    def _presence_supports_settings_read(
        presence_key: tuple[str, str, str],
    ) -> bool:
        return presence_key[0] == "connected" and presence_key[1] == "zd_ultimate_legend"

    def _invalidate_cached_controller_settings(
        self, *, status: str = "", keep_last_apply: bool = False, other_profile: bool = False
    ) -> None:
        """Drop settings/cache state that cannot cross a controller boundary.

        ``keep_last_apply`` leaves the last Apply's result, and its window if that's
        open. Only for while nothing can be sent before the next read.
        ``other_profile`` is when it's the same connection, showing another profile.
        """

        rp_state = self.restore_points_screen_state
        if rp_state is not None and rp_state.view == restore_points.VIEW_CONFIRM:
            restore_points._invalidate_prepared_restore(rp_state)
            rp_state.view = restore_points.VIEW_DETAIL
            rp_state.status_text = (
                t("restore_points.confirm.other_profile", number=self.edited_profile)
                if other_profile
                else restore_points.session_ended_text(self, rp_state)
            )
            rp_state.status_kind = "warn"
        elif rp_state is not None and not other_profile:
            rp_state.result_is_from_before = True
        self.last_controller_snapshot = None
        self.last_snapshot_identity = None
        if not other_profile:
            self._profiles_read.clear()
            self._glances = {}
            if self._drafts_of == "unknown":
                self._drafts.clear()  # The next one could be another controller.
        self.last_snapshot_ts = None
        self.last_snapshot_skipped_fields = 0
        self.last_snapshot_status = status
        self._read_problem = None
        if not keep_last_apply:
            self._last_apply_result = None
            self._last_apply_result_presence_key = None
            self._last_apply_result_presence_generation = None
        if self._dpg_context_ready:
            # These surfaces contain controller-owned values, failures, or
            # continuations. Leaving A's modal over B would hide the changed-
            # device status and keep a repeat-clickable A action alive.
            for tag in (
                APPLY_NO_RESTORE_POINT_MODAL,
                changes_window.CHANGES_MODAL,
                REPLACE_PROFILE_MODAL,
                "apply_failure_modal",
            ):
                if tag == "apply_failure_modal" and keep_last_apply:
                    continue
                if dpg.does_item_exist(tag):
                    dpg.delete_item(tag)
            safe_import.close_modals()

    def _restart_settings_service_for_current_presence(self) -> None:
        """Close cached handles, then hydrate only for a currently verified ZD."""

        if self.settings_service is None:
            return
        self._needs_hydration = False
        if self._hid_job_in_flight:
            self._needs_service_restart = True
            return
        self._end_settings_session()
        self._needs_hydration = self._presence_supports_settings_read(
            self._controller_presence_key()
        )

    def _discard_stale_refresh_result(
        self,
        presence_key: tuple[str, str, str],
        presence_generation: int,
        *,
        sending: bool = False,
    ) -> None:
        """Discard a read whose controller identity/generation is no longer live.

        ``sending`` is for the read before a write that then wasn't sent.
        """

        _previous, _current, newly_observed = self._observe_controller_presence()
        # Before a restart below can clear the service's timeout flag.
        timeout_message = self.write_timeout_message(
            presence_key, presence_generation, writes_may_have_occurred=False
        )
        self._invalidate_cached_controller_settings(
            status=t(
                "apply.read.not_responding"
                if timeout_message
                else "apply.read.discarded_device_changed"
            )
        )
        self._clear_apply_banner()  # It may say that something is being sent.
        if newly_observed:
            self._restart_settings_service_for_current_presence()
            self._request_presence_rebuild()
        logger.info(
            "Discarded stale settings read for presence=%r generation=%s; "
            "current=%r generation=%s",
            presence_key,
            presence_generation,
            self._controller_presence_key(),
            self._controller_presence_generation,
        )
        self.refresh_shell()
        if sending and timeout_message:
            self._record_settings_apply_result(None, timeout_message)

    def _discard_stale_controller_operation(
        self,
        presence_key: tuple[str, str, str],
        presence_generation: int,
    ) -> None:
        """Refuse a multi-phase write when the confirmed controller changed."""

        _previous, _current, newly_observed = self._observe_controller_presence()
        # Before a restart below can clear the service's timeout flag.
        message = self.write_timeout_message(
            presence_key, presence_generation, writes_may_have_occurred=False
        ) or t("apply.device_changed")
        self._invalidate_cached_controller_settings()
        if newly_observed:
            self._restart_settings_service_for_current_presence()
            self._request_presence_rebuild()
        logger.info(
            "Profile apply refused after controller transition from %r generation=%s to %r generation=%s",
            presence_key,
            presence_generation,
            self._controller_presence_key(),
            self._controller_presence_generation,
        )
        self._record_settings_apply_result(None, message)

    def write_timeout_message(
        self,
        presence_key: tuple[str, str, str],
        presence_generation: int,
        *,
        writes_may_have_occurred: bool,
    ) -> str | None:
        """The message for an operation ended by a timeout, else None.

        A timeout ends the session exactly as a controller swap does, but shows
        no swap. If one was also observed it takes precedence, because settings
        may then have reached the previous controller.
        """

        if getattr(
            self.settings_service, "stopped_answering", False
        ) is not True or not self._controller_presence_token_is_current(
            presence_key, presence_generation
        ):
            return None
        return t(
            "apply.not_responding_after_write"
            if writes_may_have_occurred
            else "apply.not_responding_nothing_applied"
        )

    def _ended_after_writing(self, result: ApplyResult, session: _EditSession) -> bool:
        """Whether the connection was lost after everything was sent.

        What was confirmed may then not be about the controller that's there now.
        A failed write can be what ended it, and says so itself.
        """

        return not (
            result.failed or self._sent_nothing(result) or session.still_open()
        )

    def _discard_stale_result(
        self,
        result: ApplyResult,
        presence_key: tuple[str, str, str],
        presence_generation: int,
        *,
        no_restore_point: bool = False,
    ) -> None:
        """Discard a finished operation, saying it may have written only if it did."""

        if self._sent_nothing(result):
            self._discard_stale_controller_operation(presence_key, presence_generation)
        else:
            self._discard_stale_controller_operation_after_write(
                presence_key,
                presence_generation,
                no_restore_point=no_restore_point,
            )

    def _discard_stale_controller_operation_after_write(
        self,
        presence_key: tuple[str, str, str],
        presence_generation: int,
        *,
        no_restore_point: bool = False,
    ) -> None:
        """Clear A-owned state after a write job finishes stale against B."""

        _previous, _current, newly_observed = self._observe_controller_presence()
        # Before a restart below can clear the service's timeout flag.
        timeout_message = self.write_timeout_message(
            presence_key, presence_generation, writes_may_have_occurred=True
        )
        read_status = t(
            "apply.read.not_responding"
            if timeout_message
            else "apply.read.discarded_device_changed"
        )
        # Only after the worker is done, so nothing it returns is stored later.
        self._invalidate_cached_controller_settings(status=read_status)
        if newly_observed:
            self._restart_settings_service_for_current_presence()
            self._request_presence_rebuild()
        logger.info(
            "Discarded stale post-write controller operation for presence=%r "
            "generation=%s; current=%r generation=%s",
            presence_key,
            presence_generation,
            self._controller_presence_key(),
            self._controller_presence_generation,
        )
        self.refresh_shell()
        now = self._controller_presence_key()
        another_one = now[0] == "connected" and now[1:] != presence_key[1:]
        self._record_settings_apply_result(
            # Reports are about the controller that's connected, and it wasn't
            # the one written to.
            None if another_one else False,
            timeout_message or t("apply.device_changed_after_write"),
            confirmed=None,
            no_restore_point=no_restore_point,
        )

    def _current_device_identity(self, firmware: str | None = None) -> DeviceIdentity:
        """Build a :class:`DeviceIdentity` from the current device-service state.

        VID/PID are hard-coded for the ZD Ultimate Legend wrapper — this is
        a single-controller-family app and the existing device_service
        already filters by ``VID_413D&PID_2104``. Confidence is "readable"
        when both product_string and firmware are known, "partial" when one
        is missing, "unknown" when both are. ``firmware`` is what the controller
        just said, if the state doesn't have it yet. What an earlier connection
        said isn't used: it may have been another controller.
        """

        state = self.device_service.state
        product = state.product_name if state.product_name else None
        if firmware is None and trust_labels.refreshed_this_connection(
            self.device_service, "firmware"
        ):
            firmware = state.firmware_version
        if firmware in ("Unknown", ""):
            firmware = None
        if product and firmware:
            confidence = IdentityConfidence.READABLE
        elif product or firmware:
            confidence = IdentityConfidence.PARTIAL
        else:
            confidence = IdentityConfidence.UNKNOWN
        return DeviceIdentity(
            vid="413D",
            pid="2104",
            product_string=product,
            firmware_version=firmware,
            identity_confidence=confidence,
        )

    def manual_save_restore_point(
        self, on_done: Callable[[Any], None], *, title: str | None = None
    ) -> bool:
        """Save a restore point because the user asked for one.

        It reads the whole controller, so that runs as a HID job. ``on_done`` gets
        the :class:`RestorePoint`, or ``None`` if it couldn't be saved, and has to
        tell the user. Returns whether it was started. If not, the bar says why.
        """

        if not self._hid_available_or_refuse():
            return False
        presence = (self._controller_presence_key(), self._controller_presence_generation)

        def job():
            return self._capture_restore_point_safe(
                RestorePointTrigger(
                    type="manual",
                    source_label="Manual",
                    reason="Created from the Restore Points 'Save Restore Point' button",
                ),
                title=title,
                presence_guard=lambda: self._controller_presence_token_is_current(*presence),
            )

        return self._run_hid_job(
            job, lambda rp: on_done(None if isinstance(rp, BaseException) else rp)
        )

    def apply_changes(self) -> None:
        """Send what was changed on the pages. A restore point is saved first."""

        draft = self.draft
        if (
            draft is None
            or not draft.changes()
            or not self._hid_write_available_or_refuse()
        ):
            return
        number = self.edited_profile
        presence = (self._controller_presence_key(), self._controller_presence_generation)
        clicked = draft.edits()

        def job():
            # Only this part runs on the worker. What to ask is decided after it.
            return self._capture_restore_point_safe(
                RestorePointTrigger(
                    type="before_profile_apply",
                    source_label="Profile apply",
                    reason=f"Created automatically before changing Profile {number}",
                ),
                title=f"Before changing Profile {number}",
                presence_guard=lambda: self._controller_presence_token_is_current(*presence),
            )

        def on_done(saved) -> None:
            self._clear_apply_banner()
            if isinstance(saved, BaseException):
                raise saved
            if not self._controller_presence_token_is_current(*presence):
                self._discard_stale_controller_operation(*presence)
                return
            # The pages stayed open meanwhile. What was edited since waits for the next Apply.
            meant = {change for change, value in draft.edits().items() if clicked.get(change) == value}
            clashes = []
            if saved is not None:
                # Another app may have changed something since the page was read.
                clashes = [
                    change for change in draft.clashes(saved.snapshot)
                    if change in meant and not _asked_about_anyway(change, saved.snapshot)
                ]
                draft.update(saved.snapshot)
                if self.open_page is not None:
                    self.open_page.sync()
            if clashes or not meant:
                if clashes:
                    self._record_settings_apply_result(
                        None,
                        _make_log_entry(
                            "apply.changes.elsewhere",
                            names=listed(map(_change_label, clashes)),
                        ),
                        names_profile=True,
                    )
                self.refresh_shell()
                return
            sending = draft.to_send(meant)
            if sending == empty_controller_snapshot():
                self._record_settings_apply_result(
                    None, _make_log_entry("apply.changes.there_already"), names_profile=True
                )
                self.refresh_shell()
                return
            undoable = saved is not None and _restore_point_covers(
                saved, sending, self.settings_service
            )
            macros = _macros_replaced(draft.read, sending)
            front = _front_buttons_replaced(draft.read, sending)
            send = functools.partial(
                self._send_changes, sending, *presence, no_restore_point=not undoable,
                replacing=front | macros,
            )
            if undoable and not (macros or front):
                send()
                return

            def ask() -> None:
                if self._controller_presence_token_is_current(*presence):
                    self._open_no_restore_point_confirm(
                        on_continue=send, macros=macros, front=front, undoable=undoable
                    )

            self._defer_modal_swap(
                ask,
                delete_tags=(APPLY_NO_RESTORE_POINT_MODAL,),
                key="apply_profile_no_restore_point_confirm",
            )
            self.refresh_shell()

        self._run_hid_job(
            job,
            on_done,
            before_start=lambda: self._update_apply_status(
                _make_log_entry("apply.changes.saving"), None, until_done=True
            ),
        )

    def _send_changes(
        self,
        snapshot: ControllerSnapshot,
        presence_key: tuple[str, str, str],
        presence_generation: int,
        *,
        no_restore_point: bool = False,
        replacing: Mapping[str, Held] | None = None,
    ) -> None:
        """Send these settings to the profile that's shown, and read them back.

        Every gate is checked again here. A question can have been open since the click.
        """

        presence = (presence_key, presence_generation)
        if not self._zd_write_allowed_or_refuse():
            self.refresh_shell()
            return
        if not self._consent_pending_write_allowed_or_refuse():
            return
        if not self._controller_presence_token_is_current(*presence):
            self._discard_stale_controller_operation(*presence)
            return
        number = self.edited_profile

        def before_start() -> None:
            self._mark_sending(snapshot)
            self._update_apply_status(
                _make_log_entry("apply.changes.sending", number=number), None, until_done=True
            )

        def gone(result: ApplyResult | None = None, *, wrote: bool = False):
            """What to return if the controller isn't the one this is for any more."""

            if self._controller_presence_token_is_current(*presence):
                return None
            wrote = wrote or (result is not None and not self._sent_nothing(result))
            return _ControllerOperationDiscard(*presence, wrote)

        def job() -> ApplyResult | _ControllerOperationDiscard:
            if discard := gone():
                return discard
            session = _EditSession(self.settings_service)
            session.open()
            if discard := gone():
                return discard
            self.keep_edited_profile(*presence)
            result = session.run(
                lambda: self._apply_snapshot_to_controller(snapshot, replacing)
            )
            if discard := gone(result):
                return discard
            if not self._attach_profile_apply_readback_verification(snapshot, result):
                # It also waits for the controller to settle.
                time.sleep(POST_APPLY_READ_SETTLE_S)
            result.no_restore_point = no_restore_point
            if discard := gone(result):
                return discard
            # Runs inside this job. What it does to the screen is done first.
            self.refresh_from_controller(
                _presence_key=presence_key, _presence_generation=presence_generation
            )
            if self._ended_after_writing(result, session):
                return _ControllerOperationDiscard(*presence, True)
            return result

        def on_done(result) -> None:
            self._clear_apply_banner()
            if isinstance(result, BaseException):
                raise result
            if isinstance(result, _ControllerOperationDiscard):
                if result.writes_may_have_occurred:
                    self._discard_stale_controller_operation_after_write(
                        *presence, no_restore_point=no_restore_point
                    )
                else:
                    self._discard_stale_controller_operation(*presence)
                return
            if not self._controller_presence_token_is_current(*presence):
                self._discard_stale_result(result, *presence, no_restore_point=no_restore_point)
                return
            sent_nothing = self._sent_nothing(result)
            if not sent_nothing:
                self._record_wear_event(
                    PROFILE_APPLY,
                    summary=f"Changed Profile {number}",
                    details={
                        "controller_profile": number,
                        "succeeded": result.succeeded,
                        "total_attempted": result.sent,
                        "failed_count": result.count_problem("failed"),
                        "unknown_count": result.count_problem("unknown"),
                        "not_sent_count": result.count_problem("not_sent"),
                    },
                )
            self._publish_apply_result_for_presence(result, *presence)
            if self._wrote_nothing(result):
                self._record_settings_apply_result(
                    None, self._nothing_written_message(result), names_profile=True
                )
            elif not result.failed:
                self._record_settings_apply_result(
                    True,
                    self._with_sensitivity_downgrade_notice(
                        _make_log_entry(
                            f"apply.changes.{'success' if _all_read_back(result) else 'sent'}",
                            n=result.total_attempted,
                        ),
                        result,
                    ),
                    confirmed=_all_read_back(result),
                    no_restore_point=no_restore_point,
                )
            else:
                self._record_settings_apply_result(
                    None if sent_nothing else False,
                    self._with_sensitivity_downgrade_notice(
                        _partial_message("apply.changes.partial", result), result
                    ),
                    confirmed=_known_how_it_went(result),
                    no_restore_point=no_restore_point,
                    names_profile=True,
                )
            self._add_the_read_to_the_result()
            if _needs_a_look(result):
                self._open_profile_apply_readback_details_modal(result)
            self.refresh_shell()

        self._run_hid_job(
            job,
            on_done,
            before_start=before_start,
        )

    def _apply_snapshot_to_controller(
        self, snapshot: ControllerSnapshot, replacing: Mapping[str, Held] | None = None
    ) -> ApplyResult:
        result = self._apply_coordinator.apply_snapshot(snapshot, replacing=replacing)
        self._note_what_went_out(snapshot, result)
        return result

    def _read_back_after_retry(
        self,
        retry_result: ApplyResult,
        originating_result: ApplyResult | None,
        *,
        still_open: bool,
    ) -> None:
        """Look at everything the Apply asked for again, not only what was retried."""

        snapshot = retry_result.snapshot
        if originating_result is not None and snapshot is not None:
            retry_result.whole = with_retry(
                originating_result.whole or originating_result, retry_result
            )
            if self._sent_nothing(retry_result) and not still_open:
                # Nothing changed and there's nothing to ask, so what was found before stands.
                retry_result.readback_verification = originating_result.readback_verification
                return
            if self._attach_profile_apply_readback_verification(snapshot, retry_result):
                return
        # The quiet interval after a write burst, before the refresh that follows.
        time.sleep(POST_APPLY_READ_SETTLE_S)

    def _attach_profile_apply_readback_verification(
        self,
        snapshot: ControllerSnapshot,
        apply_result: ApplyResult,
    ) -> bool:
        """Attach a best-effort, zero-write post-profile-Apply verification.

        This deliberately lives outside ``SettingsApplyCoordinator.apply_snapshot``:
        Restore and Safe Import use that write burst and already own their final
        reads.  A verifier failure does NOT leave ``readback_verification`` as
        ``None`` (which would let the bar show a clean "write calls completed"
        result, hide Verification Details, and disclose nothing) — it synthesizes
        a summary marking every attempted field could-not-verify, so a
        whole-sweep failure can never present as a caveat-free success. The write
        result itself is preserved exactly as the pre-verification flow did.

        The sweep-DISABLED path is intentionally different: it returns early
        without touching ``readback_verification`` (staying ``None`` → legacy
        bar fallback). Disabled means the read-back feature is off and the app
        makes no read-back claim; a FAILURE means the feature is on but could not
        complete, which must disclose. (Disabled is not reached in production —
        the constructor defaults it True; only tests turn it off.)
        """

        if (
            not self._profile_apply_readback_verification_enabled
            or self.settings_service is None
        ):
            return False
        try:
            # Reuse the established quiet interval before the existing
            # post-apply refresh. The shared fresh reader only calls get_*;
            # it cannot send another controller write.
            time.sleep(POST_APPLY_READ_SETTLE_S)
            readback, _read_success, read_errors = fresh_read(self.settings_service)
            sent_snapshot = snapshot_as_sent(snapshot, apply_result.whole or apply_result)
            attempted_fields = attempted_fields_as_sent(
                attempted_fields_from_snapshot(snapshot), sent_snapshot
            )
            outcomes = build_field_outcomes(
                attempted_fields,
                sent_snapshot,
                readback,
                apply_result.whole or apply_result,
                read_errors,
            )
            apply_result.readback_verification = summarize_field_outcomes(outcomes)
            # A Retry carries these on, so leave out what this read confirmed.
            apply_result.unverified_writes = unverified_writes_after_final_read(
                apply_result.unverified_writes, outcomes, sent_snapshot
            )
        except Exception:  # noqa: BLE001 - verification must never break Apply
            logger.warning(
                "profile apply: post-apply read-back verification failed; "
                "reporting every attempted field as could-not-verify",
                exc_info=True,
            )
            self._attach_all_unverified_readback(snapshot, apply_result)
        return True

    def _attach_all_unverified_readback(
        self,
        snapshot: ControllerSnapshot,
        apply_result: ApplyResult,
    ) -> None:
        """Synthesize a could-not-verify summary after a whole-sweep failure.

        Marks every field the Apply attempted as could-not-verify so the
        three-valued bar disclosure fires and Verification Details stays
        reachable — the sweep failing must not silently read as success. Itself
        best-effort: if even this synthesis raises, leave the bare write result
        rather than break Apply (the last-resort None case, logged loudly).
        """

        try:
            sent_snapshot = snapshot_as_sent(snapshot, apply_result.whole or apply_result)
            attempted_fields = attempted_fields_as_sent(
                attempted_fields_from_snapshot(snapshot), sent_snapshot
            )
            outcomes = all_unverified_outcomes(
                attempted_fields,
                sent_snapshot,
                apply_result.whole or apply_result,
                reason="post-apply read-back sweep failed",
            )
            apply_result.readback_verification = summarize_field_outcomes(outcomes)
        except Exception:  # noqa: BLE001 - the fallback itself must never break Apply
            logger.exception(
                "profile apply: could-not-verify synthesis failed; "
                "retaining bare write result"
            )

    def _show_crash_review_modal_if_any(self) -> None:
        """Surface unread crash reports from prior runs in a modal dialog.

        Called once near the end of ``run()`` startup. If no unread reports
        exist (or crash_reporter wasn't installed in this process), the
        method is a no-op and the modal is never built.
        """

        if not self._dpg_context_ready:
            return
        try:
            from zd_app.services import crash_reporter
        except ImportError:
            return

        user_data_dir = self.settings_store.path.parent
        since: datetime.datetime | None = None
        if self.settings.last_reviewed_crash_timestamp:
            try:
                since = datetime.datetime.fromisoformat(
                    self.settings.last_reviewed_crash_timestamp.replace("Z", "+00:00")
                )
            except ValueError:
                since = None

        try:
            unread = crash_reporter.list_unread_crash_reports(user_data_dir, since=since)
        except Exception:  # noqa: BLE001 - never let the modal init fail the app launch
            logger.exception("crash review: list_unread_crash_reports failed")
            return

        if not unread:
            return

        most_recent = unread[-1]
        try:
            preview_body = crash_reporter.read_crash_report_preview(most_recent)
        except (OSError, UnicodeError, ValueError):
            preview_body = ""

        try:
            mtime = datetime.datetime.fromtimestamp(
                most_recent.stat().st_mtime, tz=datetime.timezone.utc
            )
            time_label = mtime.astimezone().strftime("%Y-%m-%d %H:%M")
        except OSError:
            time_label = "?"

        crashes_dir = user_data_dir / "crashes"
        unread_paths = list(unread)

        def _mark_all_reviewed() -> None:
            try:
                crash_reporter.mark_crashes_reviewed(user_data_dir, unread_paths)
            except Exception:  # noqa: BLE001
                logger.exception("crash review: mark_crashes_reviewed failed")
            self.settings.last_reviewed_crash_timestamp = datetime.datetime.now(
                datetime.timezone.utc
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
            self._guarded_settings_save("crash review")
            if dpg.does_item_exist("crash_review_modal"):
                dpg.delete_item("crash_review_modal")

        def _on_save() -> None:
            from zd_app.storage._output_guards import guarded_output_directory

            try:
                if hasattr(os, "startfile"):
                    with guarded_output_directory(
                        crashes_dir, user_data_dir, allow_fallback=False
                    ) as directory:
                        os.startfile(str(directory.path))  # type: ignore[attr-defined]
            except (OSError, ValueError):
                logger.exception("crash review: could not open crashes dir")
            _mark_all_reviewed()

        if dpg.does_item_exist("crash_review_modal"):
            dpg.delete_item("crash_review_modal")

        with dpg.window(
            tag="crash_review_modal",
            label=t("crash.review.title"),
            modal=True,
            no_close=False,
            no_resize=True,
            width=720,
            height=520,
            on_close=lambda *_args: _mark_all_reviewed(),
        ):
            dpg.add_text(
                t("crash.review.body").format(time=time_label),
                wrap=680,
            )
            dpg.add_spacer(height=6)
            dpg.add_input_text(
                multiline=True,
                readonly=True,
                default_value=preview_body,
                width=680,
                height=320,
                tag="crash_review_preview",
            )
            if len(unread_paths) > 1:
                dpg.add_text(
                    t("crash.review.preview_more").format(n=len(unread_paths) - 1),
                    wrap=680,
                )
            dpg.add_spacer(height=8)
            with dpg.group(horizontal=True):
                dpg.add_button(
                    label=t("crash.review.save_button"),
                    width=160,
                    callback=lambda *args: _on_save(),
                    tag="crash_review_save_button",
                )
                github_btn = dpg.add_button(
                    label=t("crash.review.github_button"),
                    width=160,
                    enabled=False,
                    tag="crash_review_github_button",
                )
                with dpg.tooltip(github_btn):
                    dpg.add_text(t("crash.review.github_disabled"), wrap=320)
                dpg.add_button(
                    label=t("crash.review.dismiss_button"),
                    width=110,
                    callback=lambda *args: _mark_all_reviewed(),
                    tag="crash_review_dismiss_button",
                )

    def _request_app_exit(self) -> None:
        """Stop the render loop so :meth:`run` falls through to clean shutdown.

        Used by the first-run acknowledgment gate's decline / title-bar-close
        paths: a user who does not affirmatively accept must not proceed into
        the app. While the render loop is live — the only time the gate is
        interactive — this ends it, and :meth:`run` then runs its normal
        teardown (session-end event, context destroy). Wrapped so a stop
        failure can never wedge the callback. Headless callers (tests) patch
        ``dpg.stop_dearpygui``; calling it without a live viewport is unsafe.
        """

        try:
            dpg.stop_dearpygui()
        except Exception:  # noqa: BLE001 - never let teardown failure wedge the gate
            logger.exception("first-run ack: stop_dearpygui failed")

    def _show_first_run_acknowledgment_modal_if_needed(self) -> bool:
        """Show the one-time first-run acknowledgment (clickwrap) gate.

        Returns True when the gate modal was built (acknowledgment still
        pending), False when it was skipped — the user already acknowledged
        on a prior run, or no DPG context is up (headless / sync paths). The
        caller in :meth:`run` uses the return value to suppress the
        crash-review modal for the one launch the gate shows on: two
        ``modal=True`` windows never render stacked (DPG modal law, benched
        in tools/diag_dpg_modal_thread_visibility.py + docs/ARCHITECTURE.md).

        Acceptance is the gate. The "I understand and accept" button sets
        ``settings.first_run_acknowledged`` and persists it through the
        settings store, so the gate shows exactly once per install and never
        nags again. The decline button and the title-bar close both treat the
        launch as not-accepted — they leave the flag unset (so the gate
        returns next launch) and exit via :meth:`_request_app_exit` rather
        than proceeding into the app. ``dpg.delete_item`` does not fire
        ``on_close``, so accept's teardown never trips the decline path.

        The compressed factual body gives the identity disclosure, reuses
        ``about.zd_disclaimer`` as the single source of truth for the
        ZD-required disclaimer, lists local reads / user-chosen writes / no
        telemetry, then keeps the legal as-is line. Its ``How to verify
        this`` link is a deliberate third path: it deletes this modal and
        opens the Diagnostics trust matrix without acknowledging, saving, or
        exiting. That lets a user inspect the proof surfaces before consent;
        because the flag stays unset, the gate returns on the next launch.
        The link creates no modal, so this direct screen switch needs no
        ``_defer_modal_swap``. The gate is ``modal=True`` while the
        per-session trust card is ``modal=False``, so they never fight over
        DPG's single modal slot.  That verify path leaves an in-memory pending
        state active: reads and proof surfaces remain open, while a controller
        write re-opens this gate until acceptance.

        Testable without a render loop: the method only creates the window
        and returns (it never spins a loop), and the accept/decline callbacks
        are plain closures the suite invokes directly.
        """

        if self.settings.first_run_acknowledged:
            return False
        if not self._dpg_context_ready:
            return False

        def _accept() -> None:
            self.settings.first_run_acknowledged = True
            self._consent_pending_verify = False
            self._guarded_settings_save("first-run ack")
            if dpg.does_item_exist("first_run_ack_modal"):
                dpg.delete_item("first_run_ack_modal")
            # Consented and staying in the app: bring back whatever the
            # re-offer hid, so a half-finished Safe Import is not lost.
            self._settle_consent_reoffer(reshow=True)
            # The "accept the first-run notice" refusal is now untrue.
            self._withdraw_consent_refusal_status()

        def _decline() -> None:
            # Not accepted: leave first_run_acknowledged unset so the gate
            # shows again on a future launch, and do not proceed into the app.
            if dpg.does_item_exist("first_run_ack_modal"):
                dpg.delete_item("first_run_ack_modal")
            # The app is exiting, so nothing needs restoring — but clear the
            # record rather than leaving stale state behind.
            self._consent_reoffer_hidden_tags = ()
            self._request_app_exit()

        def _verify() -> None:
            self._consent_pending_verify = True
            if dpg.does_item_exist("first_run_ack_modal"):
                dpg.delete_item("first_run_ack_modal")
            # Navigating away to the trust surface: a hidden Safe Import modal
            # left behind would be stranded with no route back on screen.
            self._settle_consent_reoffer(reshow=False)
            trust_front_door.open_trust_surface(self, "trust_matrix")

        if dpg.does_item_exist("first_run_ack_modal"):
            dpg.delete_item("first_run_ack_modal")

        with dpg.window(
            tag="first_run_ack_modal",
            label=t("first_run.title"),
            modal=True,
            no_close=False,
            no_resize=True,
            no_collapse=True,
            width=660,
            height=440,
            on_close=lambda *_args: _decline(),
        ):
            dpg.add_text(t("first_run.intro"), wrap=620, tag="first_run_ack_intro_text")
            dpg.add_spacer(height=8)
            dpg.add_text(
                t("about.zd_disclaimer"),
                wrap=620,
                tag="first_run_ack_disclaimer_text",
            )
            dpg.add_spacer(height=10)
            dpg.add_text(
                t("first_run.fact.reads"),
                wrap=600,
                bullet=True,
                tag="first_run_ack_fact_reads_text",
            )
            dpg.add_text(
                t("first_run.fact.writes"),
                wrap=600,
                bullet=True,
                tag="first_run_ack_fact_writes_text",
            )
            dpg.add_text(
                t("first_run.fact.telemetry"),
                wrap=600,
                bullet=True,
                tag="first_run_ack_fact_telemetry_text",
            )
            dpg.add_text(
                t("first_run.risk.as_is"),
                wrap=600,
                tag="first_run_ack_risk_as_is_text",
            )
            dpg.add_spacer(height=8)
            dpg.add_button(
                label=t("first_run.verify_link"),
                small=True,
                callback=lambda *_args: _verify(),
                tag="first_run_ack_verify_link",
            )
            dpg.add_spacer(height=14)
            with dpg.group(horizontal=True):
                dpg.add_button(
                    label=t("first_run.accept"),
                    width=260,
                    callback=lambda *_args: _accept(),
                    tag="first_run_ack_accept_button",
                )
                dpg.add_button(
                    label=t("first_run.decline"),
                    width=180,
                    callback=lambda *_args: _decline(),
                    tag="first_run_ack_decline_button",
                )
        return True

    def _show_apply_failure_modal(self, apply_result: ApplyResult) -> None:
        # A deferred opener may run after a presence transition cleared the
        # published result. Never recreate A's failure/Retry modal over B.
        if apply_result is not self._last_apply_result:
            return
        verification = getattr(apply_result, "readback_verification", None)
        renamed = getattr(apply_result, "maybe_renamed_paddles", ())
        retry_origin_key = (
            self._last_apply_result_presence_key
            if apply_result is self._last_apply_result
            else None
        )
        retry_origin_generation = (
            self._last_apply_result_presence_generation
            if apply_result is self._last_apply_result
            else None
        )
        if (
            not self._dpg_context_ready
            or (not apply_result.failed and verification is None and not renamed)
        ):
            return
        if dpg.does_item_exist("apply_failure_modal"):
            dpg.delete_item("apply_failure_modal")

        # Preserve the pre-Phase-2 Safe Import and no-sweep failure modal byte
        # for byte: this shared entry point is still called directly there.
        if verification is None:
            with dpg.window(
                tag="apply_failure_modal",
                label=(
                    t("apply.partial_failure_title")
                    if apply_result.failed
                    else t("apply.old_button_names.title")
                ),
                modal=True,
                no_close=False,
                no_resize=True,
                width=520,
                height=(300 if apply_result.failed else 80) + (100 if renamed else 0),
            ):
                self._render_old_button_names(renamed, wrap=480)
                if apply_result.failed:
                    subtitle = t(
                        "apply.in_profile",
                        number=self.edited_profile,
                        message=t("apply.partial_failure_subtitle").format(
                            count=len(apply_result.failed),
                        ),
                    )
                    dpg.add_text(subtitle, wrap=480)
                    dpg.add_spacer(height=8)
                    with dpg.child_window(height=150, border=True):
                        for failure in apply_result.failed:
                            dpg.add_text(
                                f"- {_format_apply_failure_row(failure)}",
                                wrap=460,
                            )
                    dpg.add_spacer(height=8)
                with dpg.group(horizontal=True):
                    if apply_result.failed:
                        dpg.add_button(
                            label=t("apply.retry_failed_button"),
                            width=150,
                            callback=lambda *args: self._retry_failed_settings(
                                list(apply_result.failed),
                                originating_result=apply_result,
                                _origin_presence_key=retry_origin_key,
                                _origin_presence_generation=retry_origin_generation,
                            ),
                        )
                    dpg.add_button(
                        label=t("apply.dismiss_button"),
                        width=110,
                        callback=lambda *args: dpg.delete_item(
                            "apply_failure_modal",
                        ),
                    )
            return

        with dpg.window(
            tag="apply_failure_modal",
            label=(
                t("apply.partial_failure_title")
                if apply_result.failed
                else t("apply.old_button_names.title")
                if renamed
                else t("apply.readback.details_action")
            ),
            modal=True,
            no_close=False,
            no_resize=True,
            width=720,
            height=680,
        ):
            self._render_old_button_names(renamed, wrap=680)
            if apply_result.failed:
                subtitle = t(
                    "apply.in_profile",
                    number=self.edited_profile,
                    message=t("apply.partial_failure_subtitle").format(
                        count=len(apply_result.failed),
                    ),
                )
                dpg.add_text(subtitle, wrap=680)
                dpg.add_spacer(height=8)
                with dpg.child_window(height=150, border=True):
                    for failure in apply_result.failed:
                        dpg.add_text(
                            f"- {_format_apply_failure_row(failure)}",
                            wrap=660,
                        )
                dpg.add_spacer(height=SPACE_MD)
            else:
                dpg.add_text(t("status.config.slot", slot=self.edited_profile))

            for note in _rate_not_kept(verification):
                dpg.add_text(render_log_message(note), color=self.COLORS["warn"], wrap=680)
            self._render_profile_apply_readback_details(verification)
            dpg.add_spacer(height=SPACE_MD)
            with dpg.group(horizontal=True):
                if apply_result.failed:
                    dpg.add_button(
                        label=t("apply.retry_failed_button"),
                        width=150,
                        callback=lambda *args: self._retry_failed_settings(
                            list(apply_result.failed),
                            originating_result=apply_result,
                            _origin_presence_key=retry_origin_key,
                            _origin_presence_generation=retry_origin_generation,
                        ),
                    )
                dpg.add_button(
                    label=t("apply.dismiss_button"),
                    width=110,
                    callback=lambda *args: dpg.delete_item(
                        "apply_failure_modal",
                    ),
                )

    def _has_profile_apply_readback_verification(self) -> bool:
        return getattr(self._last_apply_result, "readback_verification", None) is not None

    def _has_profile_apply_details(self) -> bool:
        # A window that was due while another was open may not have shown, so
        # the button stays for the names warning too.
        return self._has_profile_apply_readback_verification() or bool(
            getattr(self._last_apply_result, "maybe_renamed_paddles", ())
        )

    def has_apply_details(self) -> bool:
        return self._has_profile_apply_details()

    def show_changes(self) -> None:
        """Open the list of what Apply would change."""

        draft, number = self.draft, self.edited_profile
        if draft is None or not draft.changes() or not self._dpg_context_ready:
            return

        def close() -> None:
            if dpg.does_item_exist(changes_window.CHANGES_MODAL):
                dpg.delete_item(changes_window.CHANGES_MODAL)

        def open_it() -> None:
            # Another controller may have been plugged in since the click.
            if self.draft is draft and draft.changes():
                close()
                changes_window.open_changes(draft, number, close, self._viewport_client_height())

        self._defer_modal_swap(
            open_it, delete_tags=(changes_window.CHANGES_MODAL,), key="changes",
            notify_if_dropped=True,
        )

    def show_apply_details(self) -> None:
        self._open_profile_apply_readback_details_modal(user_request=True)

    def _open_profile_apply_readback_details_modal(
        self,
        apply_result: ApplyResult | None = None,
        *,
        user_request: bool = False,
    ) -> None:
        """Open profile Apply failures and read-back details through the modal seam."""

        apply_result = apply_result or self._last_apply_result
        if apply_result is None:
            return
        if (
            not apply_result.failed
            and getattr(apply_result, "readback_verification", None) is None
            and not getattr(apply_result, "maybe_renamed_paddles", ())
        ):
            return
        # There is no modal to render in headless/synchronous test paths. Keep
        # their direct callback contract while live DPG uses the frame-gap seam.
        if not self._dpg_context_ready:
            self._show_apply_failure_modal(apply_result)
            return
        self._defer_modal_swap(
            lambda: self._show_apply_failure_modal(apply_result),
            delete_tags=("apply_failure_modal",),
            key="profile_apply_details",
            # The bar button is a click; the apply/retry completions have
            # just written their own result line and must not be covered.
            notify_if_dropped=user_request,
        )

    def _render_old_button_names(self, slots: tuple[str, ...], *, wrap: int) -> None:
        # The bar cuts a long result off, so this says it where it all fits.
        if slots:
            dpg.add_text(
                t("apply.result.old_button_names", slots=format_slot_names(slots)),
                color=self.COLORS["warn"],
                wrap=wrap,
            )
            dpg.add_spacer(height=SPACE_MD)

    def _render_profile_apply_readback_details(self, verification) -> None:
        """Render the Phase-1 per-field sweep with Restore's result idioms."""

        with dpg.child_window(border=True, auto_resize_y=True, autosize_y=False):
            dpg.add_text(
                t("restore_points.result.counts.attempted", n=verification.attempted)
            )
            dpg.add_text(
                t(
                    "restore_points.result.counts.wrote_succeeded",
                    n=verification.wrote_succeeded,
                )
            )
            add_write_problem_counts(verification)
            dpg.add_text(
                t(
                    "restore_points.result.counts.verified_matched",
                    n=verification.verified_matched,
                )
            )
            dpg.add_text(
                t(
                    "restore_points.result.counts.could_not_verify",
                    n=verification.could_not_verify,
                )
            )
            dpg.add_text(
                t("restore_points.result.counts.mismatched", n=verification.mismatched)
            )

        dpg.add_spacer(height=SPACE_MD)
        dpg.add_text(
            t("apply.readback.detail_note"),
            color=self.COLORS["muted"],
            wrap=680,
        )
        if not verification.fields:
            return

        dpg.add_spacer(height=SPACE_MD)
        with card(fit=True):
            dpg.add_text(
                t("restore_points.result.field_details"),
                color=self.COLORS["text"],
            )
            for outcome in verification.fields:
                row, expected_observed = format_verification_outcome(outcome)
                dpg.add_text(row, color=self.COLORS["muted"])
                if expected_observed is not None:
                    dpg.add_text(
                        expected_observed,
                        color=self.COLORS["muted"],
                    )

    def _retry_failed_settings(
        self,
        failures: list[ApplyFailure] | None = None,
        *,
        originating_result: ApplyResult | None = None,
        _origin_presence_key: tuple[str, str, str] | None = None,
        _origin_presence_generation: int | None = None,
    ) -> ApplyResult | None:
        """Retry the failed subset of the last apply as a HID job.

        Jobbed like the profile apply: the retry write burst
        + post-burst settle run as the DPG-free job; status recording, the
        failure-modal re-show, and the chained refresh are the on_done half.
        Sync mode returns the :class:`ApplyResult` inline (pre-seam
        contract); threaded mode returns ``None`` immediately and reports
        through on_done when the completion drains.
        """

        retry_failures = list(
            failures
            if failures is not None
            else (self._last_apply_result.failed if self._last_apply_result else [])
        )
        if not retry_failures:
            return ApplyResult(total_attempted=0)
        originating_result = originating_result or self._last_apply_result
        if (
            _origin_presence_key is None
            and originating_result is self._last_apply_result
        ):
            _origin_presence_key = self._last_apply_result_presence_key
            _origin_presence_generation = (
                self._last_apply_result_presence_generation
            )
        if (
            _origin_presence_key is not None
            and _origin_presence_generation is not None
            and not self._controller_presence_token_is_current(
                _origin_presence_key,
                _origin_presence_generation,
            )
        ):
            # A failure modal/result belongs to the controller that produced
            # it. Never recapture a fresh B token for A's retry closures.
            self._discard_stale_controller_operation(
                _origin_presence_key,
                _origin_presence_generation,
            )
            return None
        # Refuse BEFORE touching the modal: the failure modal stays open so
        # the user can re-click Retry after a busy flow drains or after the
        # pending first-run acknowledgment is resolved.
        if not self._hid_write_available_or_refuse():
            return None

        retry_presence_key = (
            _origin_presence_key or self._controller_presence_key()
        )
        retry_presence_generation = (
            _origin_presence_generation
            if _origin_presence_generation is not None
            else self._controller_presence_generation
        )

        if self._dpg_context_ready and dpg.does_item_exist("apply_failure_modal"):
            dpg.delete_item("apply_failure_modal")

        def job() -> ApplyResult | _ControllerOperationDiscard:
            session = _EditSession(self.settings_service)
            session.open()
            if not self._controller_presence_token_is_current(
                retry_presence_key,
                retry_presence_generation,
            ):
                return _ControllerOperationDiscard(
                    retry_presence_key,
                    retry_presence_generation,
                    False,
                )
            retry_result = session.run(
                lambda: self._apply_coordinator.retry_failures(
                    retry_failures,
                    originating_result=originating_result,
                )
            )
            self._note_what_went_out(getattr(retry_result, "snapshot", None), retry_result)
            if not self._controller_presence_token_is_current(
                retry_presence_key,
                retry_presence_generation,
            ):
                return _ControllerOperationDiscard(
                    retry_presence_key,
                    retry_presence_generation,
                    not self._sent_nothing(retry_result),
                )
            self._read_back_after_retry(
                retry_result, originating_result, still_open=session.still_open()
            )
            if not self._controller_presence_token_is_current(
                retry_presence_key,
                retry_presence_generation,
            ) or self._ended_after_writing(retry_result, session):
                return _ControllerOperationDiscard(
                    retry_presence_key,
                    retry_presence_generation,
                    not self._sent_nothing(retry_result),
                )
            return retry_result

        completed: list[ApplyResult] = []

        def on_done(outcome) -> None:
            if isinstance(outcome, BaseException):
                raise outcome  # today's path has no catch at this level
            if isinstance(outcome, _ControllerOperationDiscard):
                if outcome.writes_may_have_occurred:
                    self._discard_stale_controller_operation_after_write(
                        outcome.presence_key,
                        outcome.presence_generation,
                    )
                else:
                    self._discard_stale_controller_operation(
                        outcome.presence_key,
                        outcome.presence_generation,
                    )
                return
            if not self._controller_presence_token_is_current(
                retry_presence_key,
                retry_presence_generation,
            ):
                # The retry burst completed under A, but its render-side result
                # arrived after B became current. Do not claim the recovery for B.
                self._discard_stale_result(
                    outcome,
                    retry_presence_key,
                    retry_presence_generation,
                )
                return
            retry_result: ApplyResult = outcome
            completed.append(retry_result)
            self._publish_apply_result_for_presence(
                retry_result,
                retry_presence_key,
                retry_presence_generation,
            )
            if self._wrote_nothing(retry_result):
                self._record_settings_apply_result(
                    None, self._nothing_written_message(retry_result), names_profile=True
                )
            elif retry_result.failed:
                message = _partial_message("apply.retry.partial", retry_result)
                message = self._with_sensitivity_downgrade_notice(message, retry_result)
                self._record_settings_apply_result(
                    None if self._sent_nothing(retry_result) else False,
                    message,
                    confirmed=_known_how_it_went(retry_result),
                    no_restore_point=retry_result.no_restore_point,
                    names_profile=True,
                )
            else:
                message = _make_log_entry(
                    "apply.retry.success",
                    n=retry_result.total_attempted,
                )
                message = self._with_sensitivity_downgrade_notice(message, retry_result)
                self._record_settings_apply_result(
                    True,
                    message,
                    confirmed=_all_read_back(retry_result),
                    no_restore_point=retry_result.no_restore_point,
                )
            if _needs_a_look(retry_result):
                # Through the seam, like the first apply's failure modal: this
                # completion drains in a tick where a user click may already
                # hold the create slot, and an inline build here would stand
                # when that transition's create lands.
                self._open_profile_apply_readback_details_modal(retry_result)
            # Chained post-retry refresh, itself a jobbed read: the drain
            # clears the busy flag before invoking on_done, so this starts
            # its own job instead of being refused by its predecessor.
            self.refresh_from_controller(
                after_write=True,
                _presence_key=retry_presence_key,
                _presence_generation=retry_presence_generation,
            )

        def before_start() -> None:
            if any(f.controller_profile in (None, self.edited_profile) for f in retry_failures):
                self._mark_sending(getattr(originating_result, "snapshot", None))

        self._run_hid_job(job, on_done, before_start=before_start)
        return completed[0] if completed else None

    def confirm_delete_named_wrapper_profile(self, name: str) -> None:
        self._ask_first(
            DELETE_PROFILE_MODAL, t("footer.delete_confirm.title"),
            t("footer.delete_confirm.body", name=name), t("footer.delete_confirm.confirm"),
            lambda: self._delete_wrapper_profile_confirmed(name),
        )

    def _delete_wrapper_profile_confirmed(self, name: str) -> None:
        try:
            deleted = self.wrapper_profile_store.delete(name)
        except WrapperProfileError as exc:
            self._record_local_result(False, t("apply.profile.delete.failed", reason=exc))
            self.refresh_shell()
            return
        if not deleted:
            self._record_local_result(False, t("apply.profile.delete.not_found", name=name))
            self.refresh_shell()
            return
        self._record_local_result(True, t("apply.profile.deleted", name=name))
        self.rebuild_current_screen()

    def _update_apply_status(
        self,
        message: str | LogEntry | ComposedLogEntry,
        success: bool | None,
        *,
        until_done: bool = False,
    ) -> None:
        """Show this next to Apply for a few seconds, or until something replaces it."""

        if not self._dpg_context_ready:
            return
        self._apply_status_message = message
        self._apply_status_success = success
        self._apply_status_clear_after = None if until_done else time.time() + 5.0
        frame.refresh_bar(self)

    def _tick_settings_service_tasks(self, now: float) -> None:
        # A reconnect that landed mid-job deferred its service restart (see
        # _tick's reconnect branch). Consume it only when no job is in
        # flight, mirroring the hydration deferral below: stop() closes the
        # cached handles so the next read re-opens against the new
        # connection, and the hydration request rides the same tick.
        if (
            self._needs_service_restart
            and self.settings_service is not None
            and not self._hid_job_in_flight
        ):
            self._needs_service_restart = False
            self._end_settings_session()
            self._needs_hydration = self._presence_supports_settings_read(
                self._controller_presence_key()
            )

        if (
            self._check_presence_before_hydration
            and self.settings_service is not None
            and not self._hid_job_in_flight
        ):
            # Its settings belong to the controller that's there now, not to what
            # the last poll saw, which can be another maker's gamepad.
            self._check_presence_before_hydration = False
            self.device_service.refresh_state(background=False, force_probe=True)
            self._handle_presence_change()
            self.settings_service.let_go_of_another_controller()
            self._lost_connection_noted = False
            self._needs_hydration = self._presence_supports_settings_read(
                self._controller_presence_key()
            )

        # While a HID job is in flight, DEFER (don't consume) a pending
        # hydration request: consuming it would start a refresh job that gets
        # refused, silently dropping a late-connect/reconnect hydration. The
        # flag survives to a later tick. Sync mode never observes the busy
        # flag, so this guard is invisible to the pre-seam behavior.
        if (
            self._needs_hydration
            and self.settings_service is not None
            and not self._hid_job_in_flight
        ):
            self._needs_hydration = False
            self.refresh_from_controller()

        if (
            self._apply_status_clear_after is not None
            and now >= self._apply_status_clear_after
        ):
            self._apply_status_message = None
            self._apply_status_success = False
            self._apply_status_clear_after = None

    def _set_last_controller_snapshot(
        self,
        snapshot: ControllerSnapshot | None,
        *,
        stable_identifier: str | None = None,
    ) -> None:
        """Replace the cached settings. Only on the render thread."""

        self.last_controller_snapshot = snapshot
        # Stamp the unit this snapshot was read from to tell
        # a same-session read of THIS controller from a stale read of a swapped
        # one. Clearing the snapshot clears the stamp.
        self.last_snapshot_identity = (
            (
                stable_identifier
                if stable_identifier is not None
                else self.device_service.state.stable_identifier
            )
            if snapshot is not None
            else None
        )

    def refresh_current_screen(self) -> None:
        if self._canonical_screen_id(self.current_screen) != "diagnostics":
            return
        for tag, text in (
            ("diag_health_summary", lambda: diagnostics.health_summary_text(self.device_service.state)),
            ("diag_connection_details", lambda: diagnostics.connection_details_text(self.device_service)),
            (
                "diag_event_log",
                lambda: "\n".join(self.device_service.recent_events(12))
                or t("diagnostics.event_log.empty"),
            ),
        ):
            if dpg.does_item_exist(tag):
                dpg.set_value(tag, text())

    def _tick(self) -> None:
        now = time.time()
        # Land worker-thread HID-job completions first: their on_done
        # callbacks (hydration, status text, restore state transitions) are
        # the render-thread half of the executor seam and should run before
        # this frame's other shell maintenance.
        self._drain_hid_job_completions()
        if self._show_if_asked is not None:
            # Dear PyGui also names the class that.
            self._show_if_asked(lambda: come_to_the_front(_DPG_SAFE_WINDOW_TITLE))
        # Then land one pass of deferred-UI calls (the modal-swap seam):
        # DPG never shows a modal created in the same pass another modal
        # was torn down, so swaps run teardown here this frame and the
        # create here next frame.
        self._drain_deferred_ui_calls()
        self._stop_stick_check_left_running()
        stick_check.tick(self)
        live_input.refresh(self)
        # Dear PyGui can invoke viewport callbacks from inside the native render
        # frame. Keep that callback as a coalescing signal, then apply layout
        # mutations here on the normal render-thread tick.
        self._drain_resize_shell_layout()
        self._center_new_windows()
        # Emit a pending geometry snapshot once its settle countdown elapses
        # (permanent diagnostic — see _log_geometry). Render-thread only.
        self._drain_geometry_log()
        # A job still in flight after the drain may be wedged — surface it.
        self._tick_hid_job_staleness()

        if now - self._last_presence_poll > 2.5:
            self._last_presence_poll = now
            if self._wants_dark() != self._dark_on_screen:
                self._show_wanted_colors()  # Changed in Windows' settings.
            previous_connection_state = self.device_service.state.connection_state
            previous_xinput_slot = self.device_service.state.xinput_slot
            # allow_probe=False keeps the per-frame presence poll off the
            # SetupDi presence probe: it reads the cache the background primer
            # keeps warm (started in run()) so the render thread never stalls
            # ~60ms on device enumeration. XInput still runs here, so
            # connect/disconnect is still detected within one poll interval.
            self.device_service.refresh_state(background=True, allow_probe=False)
            current_connection_state = self.device_service.state.connection_state

            if self.device_service.state.xinput_slot is not None:
                self._fast_disconnect_force_probe_armed = True
            xinput_slot_dropped = (
                previous_connection_state == "connected"
                and previous_xinput_slot is not None
                and current_connection_state == "connected"
                and self.device_service.state.device_class == "zd_ultimate_legend"
                and self.device_service.state.xinput_slot is None
            )
            if xinput_slot_dropped and self._fast_disconnect_force_probe_armed:
                self._fast_disconnect_force_probe_armed = False
                self.device_service.refresh_state(background=False, force_probe=True)
                current_connection_state = self.device_service.state.connection_state

            was_disconnected = self._last_connection_state in (None, "no_device")
            is_connected = current_connection_state == "connected"
            if was_disconnected and is_connected:
                self.device_service.refresh_state(background=False, force_probe=True)
                current_connection_state = self.device_service.state.connection_state

            # Bind generation changes only after every probe for this poll has
            # landed.  In particular, the reconnect force-probe can replace a
            # cache-level connected/unknown identity with the verified class
            # and stable identifier.  Observing before that probe would make a
            # hydration started below look stale on the next poll.
            self._handle_presence_change()

        self._note_a_lost_connection()
        self._look_at_the_profile_in_use(now)
        self._tick_settings_service_tasks(now)
        # This is a cached-token check only: never enumerate devices on every
        # render frame. Actual endpoint presence is checked at worker I/O.
        if restore_points.invalidate_if_session_changed(self) or restore_points.can_prepare_now(
            self
        ):
            self._request_presence_rebuild(only="restore_points")

        if now - self._last_tick > 0.15:
            self._last_tick = now
            self.refresh_shell()
            self.refresh_current_screen()

    def _handle_presence_change(self) -> None:
        """Let go of what belonged to a controller that's no longer there."""

        current_connection_state = self.device_service.state.connection_state
        was_disconnected = self._last_connection_state in (None, "no_device")
        is_connected = current_connection_state == "connected"
        previous_presence, current_presence, presence_changed = (
            self._observe_controller_presence()
        )
        connected_controller_changed = (
            presence_changed
            and previous_presence[0] == "connected"
            and current_presence[0] == "connected"
            and previous_presence[1:] != current_presence[1:]
        )

        if was_disconnected and is_connected:
            if (
                current_connection_state == "connected"
                and self.settings_service is not None
            ):
                # A worker job may still hold cached handles; the helper
                # defers stop() until it drains and hydrates only when the
                # final presence is still a verified ZD.
                self._restart_settings_service_for_current_presence()
                self.device_service.log_i18n_event(
                    "log.controller.reconnected_reading"
                    if self._presence_supports_settings_read(current_presence)
                    else "log.controller.reconnected"
                )
            # As in the branch below. The read only brings the settings.
            self._request_presence_rebuild()
        elif (
            self._last_connection_state == "connected"
            and current_connection_state == "no_device"
        ):
            # A disconnect is a controller boundary even when the same
            # physical unit later reconnects. Drop every controller-owned
            # value/pending UI write immediately and close SettingsService
            # handles (or defer that stop until the active worker drains).
            self._invalidate_cached_controller_settings()
            self._restart_settings_service_for_current_presence()
            self.device_service.log_i18n_event("log.controller.disconnected")
            self._request_presence_rebuild()
        elif connected_controller_changed:
            # A -> B and ZD -> generic transitions do not pass through the
            # reconnect branch. Drop A's cached settings/paddle state,
            # close SettingsService handles safely, and rebuild presence UI
            # before any hydration can label it as B.
            self._invalidate_cached_controller_settings()
            self._restart_settings_service_for_current_presence()
            self.device_service.log_i18n_event(
                "log.controller.connected_changed"
            )
            self._request_presence_rebuild()
        self._last_connection_state = current_connection_state

    def _switch_screen_callback(self, _sender, _app_data, user_data) -> None:
        # Re-clicking the nav button for the screen already on display would
        # tear down and rebuild an identical widget tree for no visible change
        # — pure work the operator feels as a hitch. Skip it; the per-frame
        # tick keeps live values current. Programmatic switch_screen() callers
        # (home quick-actions) are unaffected and still build.
        if self._is_active_screen_built(user_data):
            return
        self.switch_screen(user_data)

    def _open_section_callback(self, _sender, _app_data, section) -> None:
        """Open the page of that menu entry that was open last."""

        if section == self._section(self._canonical_screen_id(self.current_screen)):
            target = self.current_screen
        else:
            target = self._section_pages.get(section, self.NAV_SECTIONS[section][0])
        self._switch_screen_callback(None, None, target)

    def _is_active_screen_built(self, target: str) -> bool:
        """True when ``target`` is already the built, on-screen nav screen."""
        if self._canonical_screen_id(target) != self._canonical_screen_id(self.current_screen):
            return False
        if not self._dpg_context_ready or not dpg.does_item_exist("content_region"):
            return False
        return bool(dpg.get_item_children("content_region", 1))

    def _stop_stick_check_left_running(self, *, closing: bool = False) -> None:
        """Stop reading the sticks when that page isn't open, or the app is closing.

        Runs every frame, because a click on Start can be handled after the
        screen has already changed.
        """

        if closing or self._canonical_screen_id(self.current_screen) != "stick_check":
            self.stick_check.cancel()

    def switch_screen(self, screen: str) -> None:
        # A screen-scoped modal swap requested just before this navigation
        # captured the OLD screen's state; its create would open over the
        # destination and its Save would write back into the screen the user
        # left. Cancel it before the screen id changes.
        self._cancel_screen_owned_modal_swap()
        self._open_screen(screen)

    def _open_screen(self, screen: str) -> None:
        # Again, for one the old screen asked for before its turn came.
        self._cancel_screen_owned_modal_swap()
        self.current_screen = self._canonical_screen_id(screen)
        self._section_pages[self._section(self.current_screen)] = self.current_screen
        # Opening a page never asks the controller anything.
        self.rebuild_current_screen()

    # -- Fix B: save a changed step_size into the active profile -------------

    def _wrote_nothing(self, apply_result) -> bool:
        """Nothing was there to write, or every button was left alone."""

        return self._sent_nothing(apply_result) and not apply_result.failed

    def _nothing_written_message(self, apply_result) -> ComposedLogEntry:
        # Only what was left alone: a Retry also carries what the Apply before it disclosed.
        return self._with_sensitivity_downgrade_notice(
            _make_log_entry("apply.result.nothing_written"),
            ApplyResult(
                kept_bindings=apply_result.kept_bindings,
                left_out_curves=getattr(apply_result, "left_out_curves", ()),
                maybe_renamed_paddles=getattr(apply_result, "maybe_renamed_paddles", ()),
            ),
        )

    @staticmethod
    def _sent_nothing(apply_result) -> bool:
        return getattr(apply_result, "nothing_sent", False) is True

    # --- Safe Import -----------------------------------------------------------
    # Guarded import of external profile files. Nothing is written to disk or
    # the controller before the user picks an action on the preview; the
    # default action is Save as New Profile. See safe_import_model (the UI
    # contract) + screens/safe_import (preview modals).

    def open_safe_import(self) -> None:
        safe_import.open_file_select(self)

    def safe_import_scan_path(self) -> None:
        path = ""
        if dpg.does_item_exist(safe_import.PATH_INPUT):
            path = (dpg.get_value(safe_import.PATH_INPUT) or "").strip()
        if not path:
            safe_import.show_file_error(t("safe_import.file_select.empty_error"))
            return

        existing = {profile.name for profile in self.list_wrapper_profiles()}
        result = safe_import_model.prepare_import(path, existing_names=existing)
        if not result.ok:
            reason = t(result.error_key) if result.error_key else ""
            safe_import.show_file_error(t("safe_import.summary.failed", reason=reason))
            return

        self._safe_import_result = result
        self._safe_import_presence_key = self._controller_presence_key()
        self._safe_import_presence_generation = self._controller_presence_generation
        self._safe_import_selected = {
            category
            for category in DEFAULT_CHECKED_CATEGORIES
            if result.categories.get(category)
        }
        self._fill_safe_import_current_values(result)
        # Modal-swap hop: the showing FILE_MODAL must be torn down a
        # rendered frame BEFORE open_preview creates the preview, or DPG
        # never shows it (open_preview's own deletes become no-ops by
        # create time). The error paths above stay
        # synchronous: show_file_error only mutates the open file modal,
        # which is safe on any thread.
        def open_preview_if_current() -> None:
            if self._safe_import_presence_token_is_current():
                safe_import.open_preview(self)

        self._defer_modal_swap(
            open_preview_if_current,
            delete_tags=(safe_import.FILE_MODAL, safe_import.PREVIEW_MODAL),
            key="safe_import_open_preview",
            notify_if_dropped=True,
        )

    def _fill_safe_import_current_values(self, result) -> None:
        if (
            self.last_controller_snapshot is None
            or self.last_snapshot_identity != self._manual_write_stable_identifier()
        ):
            return
        current = snapshot_to_dict(self.last_controller_snapshot, for_display=True)
        for changes in result.categories.values():
            for change in changes:
                change.current_value = current_field_value(current, change.key)

    def _safe_import_presence_token_is_current(self) -> bool:
        return (
            self._safe_import_presence_key is not None
            and self._safe_import_presence_generation is not None
            and self._controller_presence_token_is_current(
                self._safe_import_presence_key,
                self._safe_import_presence_generation,
            )
        )

    def safe_import_toggle_category(self, category: RiskCategory, value: bool) -> None:
        if value:
            self._safe_import_selected.add(category)
        else:
            self._safe_import_selected.discard(category)

    def safe_import_select_all(self) -> None:
        result = self._safe_import_result
        if result is None:
            return
        self._safe_import_selected = set(result.selectable_present())
        for category in SELECTABLE_CATEGORIES:
            tag = f"safe_import_cat_{category.value}"
            if dpg.does_item_exist(tag):
                dpg.set_value(tag, category in self._safe_import_selected)

    def safe_import_request_apply_to_controller(self) -> None:
        # Save + Apply always confirms and creates a restore point first
        # (by design); the confirm modal emphasizes Device changes when present.
        # Modal-swap hop: two modals can never SHOW stacked (benched
        # 2026-06-11 — the second never renders, any thread), so the
        # preview is HIDDEN for a frame before the confirm is created.
        # Hidden, not deleted: its widget state (the typed profile name
        # safe_import_apply reads from NAME_INPUT) survives, and cancel
        # (safe_import_cancel_apply_confirm) re-shows it in place.
        # CONFIRM_MODAL is named here even though this hop's predecessor is
        # the preview: open_apply_confirm opens with a defensive
        # _delete_if_exists(CONFIRM_MODAL), and a hop that does not name the
        # tag its open_fn builds leaves that delete to run INSIDE the create
        # pass — a same-pass teardown+create nested in the seam. Naming it
        # here degrades the site's own delete to a no-op by create time,
        # which is the shape every sibling hop already has.
        if not self._safe_import_presence_token_is_current():
            if (
                self._safe_import_presence_key is not None
                and self._safe_import_presence_generation is not None
            ):
                self._discard_stale_controller_operation(
                    self._safe_import_presence_key,
                    self._safe_import_presence_generation,
                )
            return

        def open_confirm_if_current() -> None:
            if self._safe_import_presence_token_is_current():
                self._safe_import_macros_named = self.macros_an_import_replaces()
                safe_import.open_apply_confirm(self)

        self._defer_modal_swap(
            open_confirm_if_current,
            delete_tags=(safe_import.CONFIRM_MODAL,),
            hide_tags=(safe_import.PREVIEW_MODAL,),
            key="safe_import_open_confirm",
            notify_if_dropped=True,
        )

    def safe_import_cancel_apply_confirm(self) -> None:
        """Dismiss the Save + Apply confirm modal and bring the preview back.

        The reverse swap of :meth:`safe_import_request_apply_to_controller`,
        under the same modal law: delete CONFIRM in one pass, re-show the
        hidden preview after the rendered frame (the main-hide-roundtrip
        cell in tools/diag_dpg_modal_thread_visibility.py). Wired to both
        the confirm modal's Cancel button and its titlebar close so neither
        path can strand the preview hidden.
        """

        def reshow_preview() -> None:
            if dpg.does_item_exist(safe_import.PREVIEW_MODAL):
                dpg.configure_item(safe_import.PREVIEW_MODAL, show=True)

        self._defer_modal_swap(
            reshow_preview,
            delete_tags=(safe_import.CONFIRM_MODAL,),
            key="safe_import_cancel_confirm",
            notify_if_dropped=True,
        )

    def _safe_import_unique_name_for_save(self, requested_name: object) -> str:
        """Resolve a safe, non-overwriting identity from the live profile store.

        The scan preview's name is only a proposal: profiles can be created or
        renamed while the preview remains open, and the operator can type a new
        colliding name. Re-enumerate immediately before the write and include
        skipped/corrupt filenames so Safe Import never replaces an existing
        profile merely because that profile could not be decoded.
        """

        try:
            listed = self.wrapper_profile_store.list_profiles()
        except Exception as exc:
            raise WrapperProfileError(
                f"Could not enumerate existing profiles before import: {exc}"
            ) from exc

        skipped = []
        if isinstance(listed, tuple) and len(listed) == 2:
            profiles, skipped = listed
        else:
            profiles = listed
        existing_slugs = {
            slug
            for profile in profiles
            if (slug := slugify(getattr(profile, "name", "")))
        }
        existing_slugs.update(
            path.stem
            for path in skipped
            if isinstance(path, Path) and path.stem
        )
        return unique_display_name(requested_name, existing_slugs)

    @staticmethod
    def _record_safe_import_saved_identity(result, name: str) -> None:
        """Make the result modal describe the profile that reached disk."""

        result.generated_name = name
        result.audit.generated_profile_id = slugify(name)

    def macros_an_import_replaces(self) -> dict[str, Held]:
        """The macros, keys and combos an import would put something else over."""

        result = self._safe_import_result
        if result is None or result.profile is None:
            return {}
        writing = filtered_snapshot(result.profile.snapshot, set(self._safe_import_selected))
        return _macros_replaced(self.last_controller_snapshot, writing)

    def safe_import_apply(self, apply_to_controller: bool = False) -> None:
        """Save the imported profile; optionally apply + verify as a HID job.

        Jobbed like the profile apply: Safe Import captures its required
        restore point before any profile or controller write. The write burst,
        settle, and read-back verify remain DPG-free jobs; result rendering is
        always on the render thread.
        Plain Save (``apply_to_controller=False``) is store-only: no busy
        check, no job, today's inline path.
        """

        result = self._safe_import_result
        if result is None or result.profile is None:
            return

        # Save + Apply touches the controller three ways (pre-apply RP
        # capture, the write burst, the post-apply verify read-back).
        # Refuse the whole action while a threaded HID job is in flight or
        # first-run consent is pending, BEFORE the disk save, so a refusal
        # never half-completes (saved but unapplied); the confirm modal is left
        # untouched through a refusal. Plain Save
        # (apply_to_controller=False) is store-only and stays available.
        if apply_to_controller and self.settings_service is not None:
            import_presence_key = self._safe_import_presence_key
            import_presence_generation = self._safe_import_presence_generation
            # Compatibility for direct/internal callers that inject an import
            # result without going through safe_import_scan_path. Production
            # previews always arrive stamped by the scan above.
            if import_presence_key is None or import_presence_generation is None:
                import_presence_key = self._controller_presence_key()
                import_presence_generation = self._controller_presence_generation
                self._safe_import_presence_key = import_presence_key
                self._safe_import_presence_generation = import_presence_generation
            if (
                not self._controller_presence_token_is_current(
                    import_presence_key,
                    import_presence_generation,
                )
            ):
                if (
                    import_presence_key is not None
                    and import_presence_generation is not None
                ):
                    self._discard_stale_controller_operation(
                        import_presence_key,
                        import_presence_generation,
                    )
                return
            if not self._hid_write_available_or_refuse():
                return

        requested_name = result.generated_name
        if dpg.does_item_exist(safe_import.NAME_INPUT):
            entered = dpg.get_value(safe_import.NAME_INPUT) or ""
            if entered:
                requested_name = entered

        selected = set(self._safe_import_selected)
        snapshot = filtered_snapshot(result.profile.snapshot, selected)

        audit = result.audit
        audit.omitted_coupled_fields = coupled_field_omissions(
            result.profile.snapshot, selected
        )
        effective_categories = retained_categories(snapshot, result.categories)
        audit.selected_categories = [
            category
            for category in SELECTABLE_CATEGORIES
            if category in selected and category in effective_categories
        ]
        audit.skipped_categories = [
            category
            for category in SELECTABLE_CATEGORIES
            if result.categories.get(category) and category not in effective_categories
        ]

        if not (apply_to_controller and self.settings_service is not None):
            try:
                name = self._safe_import_unique_name_for_save(requested_name)
                profile = WrapperProfile(
                    name=name,
                    snapshot=snapshot,
                    current_button_names=result.profile.current_button_names,
                )
                audit.maybe_renamed_paddles = profile.maybe_renamed_paddles
                self.wrapper_profile_store.save_new(profile)
                name = profile.name
            except WrapperProfileError as exc:
                safe_import.close_modals()
                self._record_settings_apply_result(
                    None, t("safe_import.error.save_failed", reason=exc)
                )
                self.refresh_shell()
                return
            self._record_safe_import_saved_identity(result, name)
            # Plain Save (or no service wired): store-only — the render
            # thread never waits on the controller here, and the disk save
            # above already happened synchronously. Modal-swap hop: the
            # showing preview is torn down a rendered frame before the
            # tail's open_result creates the result modal (open_result's
            # own deletes become no-ops). The Save + Apply flow below is
            # routed through the same outcome-only seam below. The save-error
            # path above stays synchronous (delete-only teardown is safe;
            # nothing is created).
            #
            # The profile is ALREADY on disk at this point, so the tail's
            # bookkeeping -- status result, screen rebuild --
            # runs here, synchronously, and only the result modal goes through
            # the seam. Inside the seam the whole tail was cancellable: another
            # site's request arriving before the create pass could otherwise
            # discard the confirmation of a committed save.
            audit.controller_write = "not_performed"
            open_result_modal = self._commit_safe_import_apply_result(
                name, apply_to_controller=apply_to_controller
            )
            self._defer_modal_swap(
                open_result_modal,
                delete_tags=(
                    safe_import.CONFIRM_MODAL,
                    safe_import.PREVIEW_MODAL,
                    safe_import.RESULT_MODAL,
                ),
                key="safe_import_open_result",
            )
            return

        # Job start, render thread: the import modals step aside while the
        # device sequence runs. Closing the confirm modal acknowledges the
        # click; closing the preview underneath removes its store-only Save
        # button, the one non-busy-gated writer that could otherwise mutate
        # this import's audit mid-job. The on_done result modal (open_result)
        # deletes both tags anyway, so this is the same teardown a completed
        # apply always performed — just moved to the start of the window.
        # Feedback during the job is the existing seam machinery (disabled
        # HID-flow buttons + busy refusals + the stall ticker); the result
        # banner and modal land in on_done exactly as before.
        #
        # RESULT_MODAL is torn down here too: a stale result modal from a prior
        # completed apply is otherwise only deleted by open_result(), and the
        # on_done failure path shows the failure modal WITHOUT calling
        # open_result — so without this it would stack two modals (and per the
        # benched modal law the second never renders). Deleting at job start
        # leaves rendered frames before on_done re-creates a modal.
        if self._dpg_context_ready:
            for tag in (
                safe_import.CONFIRM_MODAL,
                safe_import.PREVIEW_MODAL,
                safe_import.RESULT_MODAL,
            ):
                if dpg.does_item_exist(tag):
                    dpg.delete_item(tag)

        audit.restore_point_name = None
        audit.aborted_no_restore_point = False
        # Save + Apply is bound to the controller that owned the preview.  The
        # early check above ran before disk/RP/device writes; keep that same
        # immutable token through every worker-side guard.
        import_presence_key = self._safe_import_presence_key
        import_presence_generation = self._safe_import_presence_generation
        if import_presence_key is None or import_presence_generation is None:
            raise AssertionError("Safe Import apply is missing its preview presence token")

        def presence_guard() -> bool:
            return self._controller_presence_token_is_current(
                import_presence_key,
                import_presence_generation,
            )

        saved_identity: dict[str, str] = {}
        readbacks: list[ControllerSnapshot] = []
        looked: list[bool] = []

        def job() -> tuple[str, WrapperProfileError | None, ApplyResult | None]:
            # Safe Import's checkpoint is a hard precondition. The same worker
            # owns capture, the now-post-capture profile save, and the device
            # sequence, so no other HID flow can interleave between them.
            if not presence_guard():
                return "device_changed_before_write", None, None
            audit.restore_point_name = self._create_safe_import_restore_point(
                snapshot, presence_guard=presence_guard
            )
            if audit.restore_point_name is None:
                if not presence_guard():
                    return "device_changed_before_write", None, None
                audit.controller_write = "aborted"
                audit.verified = False
                audit.aborted_no_restore_point = True
                return "aborted", None, None
            if not presence_guard():
                return "device_changed_before_write", None, None
            try:
                name = self._safe_import_unique_name_for_save(requested_name)
                profile = WrapperProfile(
                    name=name,
                    snapshot=snapshot,
                    current_button_names=result.profile.current_button_names,
                )
                self.wrapper_profile_store.save_new(profile)
                name = profile.name
            except WrapperProfileError as exc:
                return "save_failed", exc, None
            saved_identity["name"] = name
            self._record_safe_import_saved_identity(result, name)

            session = _EditSession(self.settings_service)
            session.open()
            if not presence_guard():
                return "device_changed_before_write", None, None
            self.keep_edited_profile(import_presence_key, import_presence_generation)

            # Audit writes are plain Python state and stay worker-owned. The
            # identity-less live ApplyResult publishes only in on_done.
            apply_result = session.run(
                lambda: self._apply_snapshot_to_controller(snapshot, self._safe_import_macros_named)
            )
            # Of what was saved, so not a category that was left out.
            apply_result.maybe_renamed_paddles = profile.maybe_renamed_paddles
            if not presence_guard():
                return "device_changed_after_write", None, apply_result
            audit.maybe_renamed_paddles = apply_result.maybe_renamed_paddles
            audit.sensitivity_downgrades = tuple(
                getattr(apply_result, "sensitivity_downgrades", ())
            )
            audit.left_out_curves = tuple(getattr(apply_result, "left_out_curves", ()))
            audit.kept_bindings = tuple(getattr(apply_result, "kept_bindings", ()))
            audit.unverified_writes = tuple(
                getattr(apply_result, "unverified_writes", ())
            )
            if apply_result.failed or self._sent_nothing(apply_result):
                # Nothing is sent if the chosen categories hold no settings.
                audit.controller_write = _import_write_state(apply_result)
                audit.verified = False
                if not self._sent_nothing(apply_result):
                    self._attach_profile_apply_readback_verification(snapshot, apply_result)
            else:
                looked.append(True)
                if not self._verify_safe_import_write(
                    snapshot,
                    audit,
                    apply_result,
                    presence_guard=presence_guard,
                    on_readback=readbacks.append,
                ):
                    return "device_changed_after_write", None, apply_result

            if not presence_guard():
                return "device_changed_after_write", None, apply_result
            return "applied", None, apply_result

        def on_done(outcome) -> None:
            if isinstance(outcome, BaseException):
                raise outcome  # today's path has no catch at this level
            state, save_error, apply_result = outcome
            if state == "device_changed_before_write":
                self._discard_stale_controller_operation(
                    import_presence_key,
                    import_presence_generation,
                )
                return
            if state == "device_changed_after_write":
                audit.controller_write = _import_write_state(apply_result)
                audit.verified = False
                self._discard_stale_result(
                    apply_result,
                    import_presence_key,
                    import_presence_generation,
                )
                return
            if not presence_guard():
                if state == "applied":
                    audit.controller_write = _import_write_state(apply_result)
                    audit.verified = False
                    self._discard_stale_result(
                        apply_result,
                        import_presence_key,
                        import_presence_generation,
                    )
                else:
                    self._discard_stale_controller_operation(
                        import_presence_key,
                        import_presence_generation,
                    )
                return
            if state == "aborted":
                self._finish_safe_import_abort()
                return
            if state == "save_failed":
                safe_import.close_modals()
                self._record_settings_apply_result(
                    None, t("safe_import.error.save_failed", reason=save_error)
                )
                self.refresh_shell()
                return
            if apply_result is None:
                raise AssertionError("Safe Import applied without an ApplyResult")
            name = saved_identity.get("name")
            if name is None:
                raise AssertionError(
                    "Safe Import applied without a persisted profile identity"
                )
            self._publish_apply_result_for_presence(
                apply_result,
                import_presence_key,
                import_presence_generation,
            )
            left_out = None
            if audit.controller_write != "not_performed":
                # The page is rebuilt from the cached settings. Values from
                # before the import must not be sent back by the next edit.
                if not readbacks:
                    self._forget_controller_values()
                if looked:
                    self._publish_restore_readback(
                        readbacks[0] if readbacks else None,
                        import_presence_key,
                        import_presence_generation,
                        keep_problem=True,
                    )
                    left_out = self._read_problem if readbacks else None
                else:
                    # Something wasn't sent, so nothing was read back either.
                    self.last_snapshot_status = t("controller.read_required")
                    self.request_settings_service_hydration()
            self._finish_safe_import_apply(name, apply_to_controller=True)
            if left_out is not None and left_out is self._read_problem:
                self._add_the_read_to_the_result()
                self.refresh_shell()

        self._run_hid_job(job, on_done, before_start=lambda: self._mark_sending(snapshot))

    def _commit_safe_import_apply_result(
        self, name: str, *, apply_to_controller: bool
    ) -> Callable[[], None]:
        """Record the finished Safe Import, and return its modal opener.

        The profile is already on disk when this runs, so the status
        and screen rebuild are mandatory and synchronous. Only modal creation
        rides the cancellable two-frame swap seam.
        """

        message: str | LogEntry | ComposedLogEntry = _make_log_entry(
            "safe_import.result.saved_as", name=name
        )
        apply_result = self._last_apply_result if apply_to_controller else None
        # Saving the profile isn't a write to the controller.
        wrote = apply_result is not None and not self._sent_nothing(apply_result)
        failed = wrote and bool(apply_result.failed)
        audit = getattr(self._safe_import_result, "audit", None)
        unconfirmed = wrote and not failed and getattr(audit, "verified", False) is not True
        if failed:
            message = _with_log_note_keys(
                _partial_message("apply.profile.partial", apply_result, name=name),
                note_entries=(message,),
            )
        if apply_result is not None:
            # Only an import that partly failed has these details. Otherwise hide
            # the button, so it can't point at an earlier Apply.
            message = self._with_sensitivity_downgrade_notice(
                message, apply_result
            )
        differs = getattr(audit, "verify_mismatched", None)
        if unconfirmed and differs:
            message = _with_log_note_keys(
                message,
                note_entries=(
                    _make_log_entry(
                        "safe_import.result.write_sent_mismatch", fields=listed(differs)
                    ),
                ),
            )
        elif unconfirmed:
            message = _with_log_note_keys(message, "apply.result.write_unverified")
        self._record_settings_apply_result(
            not failed if wrote else None,
            message,
            confirmed=(
                _known_how_it_went(apply_result) if failed else not unconfirmed
            ),
            # It can also say which buttons were left alone.
            names_profile=wrote or bool(getattr(apply_result, "kept_bindings", ())),
        )
        self.rebuild_current_screen()
        apply_failed = (
            apply_to_controller
            and apply_result is not None
            and apply_result.failed
        )
        if apply_failed:
            # A partial/failed apply must surface the per-field failure
            # breakdown + Retry. Match the regular profile-apply path, which
            # shows ONLY the failure modal: creating the "Saved as" result
            # modal in this same completion pass too would stack two modals,
            # and per the benched modal law (see _defer_modal_swap) the second
            # never renders — hiding the failure modal the user needs. The
            # "Saved as <name>" outcome is preserved in the result banner above.
            return lambda: self._show_apply_failure_modal(apply_result)
        import_result = self._safe_import_result
        if apply_to_controller:
            result_presence_key = self._last_apply_result_presence_key
            result_presence_generation = self._last_apply_result_presence_generation
            return lambda: self._open_controller_safe_import_result_if_current(
                import_result,
                apply_result,
                result_presence_key,
                result_presence_generation,
            )
        return lambda: self._open_frozen_safe_import_result(import_result)

    def _open_controller_safe_import_result_if_current(
        self,
        import_result,
        apply_result: ApplyResult | None,
        presence_key: tuple[str, str, str] | None,
        presence_generation: int | None,
    ) -> None:
        """Open a Save+Apply result only while its controller result is current."""

        if (
            apply_result is None
            or apply_result is not self._last_apply_result
            or presence_key is None
            or presence_generation is None
            or presence_key != self._last_apply_result_presence_key
            or presence_generation != self._last_apply_result_presence_generation
            or not self._controller_presence_token_is_current(
                presence_key,
                presence_generation,
            )
        ):
            return
        self._open_frozen_safe_import_result(import_result)

    def _open_frozen_safe_import_result(self, result) -> None:
        """Render the result modal for the import captured by its opener."""

        live = self._safe_import_result
        self._safe_import_result = result
        try:
            safe_import.open_result(self)
        finally:
            self._safe_import_result = live

    def _finish_safe_import_apply(
        self, name: str, *, apply_to_controller: bool
    ) -> None:
        """Commit a finished Safe Import, then defer only its outcome modal.

        A hidden stale failure modal still exists in Dear PyGui. Building a
        replacement in this completion pass would delete and recreate the tag
        without a rendered frame between, yielding an unviewable dialog. Both
        failure and success openers therefore name their tags on the swap seam.
        """

        open_outcome_modal = self._commit_safe_import_apply_result(
            name, apply_to_controller=apply_to_controller
        )
        self._defer_modal_swap(
            open_outcome_modal,
            delete_tags=(
                safe_import.RESULT_MODAL,
                "apply_failure_modal",
            ),
            key="safe_import_open_result",
        )

    def _finish_safe_import_abort(self) -> None:
        """Render the Safe Import fail-closed outcome after a missing checkpoint."""

        self._record_settings_apply_result(
            None,
            t("safe_import.apply.aborted_no_restore_point"),
        )
        self.rebuild_current_screen()
        # The committed status and rebuild stay out here; only the modal
        # create rides the seam, with the same key and teardown as the success
        # path, since this also runs from a job completion.
        self._defer_modal_swap(
            lambda: safe_import.open_result(self),
            delete_tags=(safe_import.RESULT_MODAL, "apply_failure_modal"),
            key="safe_import_open_result",
        )

    def _create_safe_import_restore_point(
        self,
        writing: ControllerSnapshot,
        *,
        presence_guard: Callable[[], bool] | None = None,
    ) -> str | None:
        """Capture a real Restore Point before Safe Import applies to the controller.

        Migrated from the old WrapperProfileStore-based bridge to the
        :class:`~zd_app.services.restore_point_service.RestorePointService`
        introduced by the restore-point storage rework. The design was explicit: the old
        bridge was a reasonable interim, but should not become the product
        model. The new service owns the fresh-read rule + coverage map +
        atomic-write semantics that the old bridge couldn't provide.

        Returns the restore-point title for ``audit.restore_point_name`` so
        the existing Safe Import result modal still displays it; returns
        ``None`` if no Restore Points service is wired, the capture could not
        produce a snapshot, or it's missing something in ``writing``.
        """

        if self.restore_point_service is None:
            return None
        rp = self._capture_restore_point_safe(
            RestorePointTrigger(
                type="before_safe_import_apply",
                source_label="Safe Import",
                reason="Created automatically before applying imported profile to controller",
            ),
            presence_guard=presence_guard,
        )
        if rp is None or not _restore_point_covers(rp, writing, self.settings_service):
            return None
        return rp.title

    @staticmethod
    def _unverified_writes_after_final_safe_import_read(
        unverified_writes: tuple[str, ...],
        mismatched: list[str],
        unverifiable: list[str],
    ) -> tuple[str, ...]:
        """Keep setter disclosures only when the final flow read also lacks proof.

        "unverified_writes" uses the apply-coordinator labels, whereas
        verify_applied_snapshot reports snapshot field names. Step size maps
        directly; each lighting setter label maps to its specific
        "lighting_zones[ZONE]" entry. Unknown labels stay disclosed because
        this flow has no proved mapping for them.
        """

        final_unverified = set(mismatched) | set(unverifiable)
        remaining: list[str] = []
        for label in unverified_writes:
            if label == "step_size":
                final_field = "step_size"
            elif label.startswith("lighting_"):
                zone_name = label.removeprefix("lighting_")
                final_field = f"lighting_zones[{zone_name}]"
            else:
                remaining.append(label)
                continue
            if final_field in final_unverified:
                remaining.append(label)
        return tuple(remaining)

    def _verify_safe_import_write(
        self,
        snapshot: ControllerSnapshot,
        audit: safe_import_model.ImportAudit,
        apply_result: ApplyResult,
        *,
        presence_guard: Callable[[], bool] | None = None,
        on_readback: Callable[[ControllerSnapshot], None] | None = None,
    ) -> bool:
        """Earn ``audit.controller_write = "verified"`` by read-back, never by
        a write outcome alone.

        A successful WriteFile call does not mean the firmware committed (the in-burst
        rejection family documented in settings_apply_coordinator), so after a
        Safe Import apply whose write calls succeeded the device is read back
        and compared against what was applied — the same honesty Restore Points
        already practices. Anything short of a clean comparison downgrades to
        "sent" with the reason stashed on the audit; verify is best-effort and
        must never crash the apply flow.
        """

        if presence_guard is not None and not presence_guard():
            return False

        audit.verify_mismatched = []
        audit.verify_unverifiable = []
        audit.verify_read_failed = False

        # Firmware wants a quiet interval after a write burst before the next
        # feature-report read batch (same rationale as the post-apply refresh
        # in _apply_wrapper_profile_snapshot).
        time.sleep(POST_APPLY_READ_SETTLE_S)
        if presence_guard is not None and not presence_guard():
            return False
        try:
            if self.restore_point_service is not None:
                readback, _read_success, _read_errors = (
                    self.restore_point_service.read_current_state_with_provenance()
                )
            else:
                readback = self.settings_service.get_all_settings()
        except Exception:  # noqa: BLE001 - best-effort: downgrade, never raise
            if presence_guard is not None and not presence_guard():
                return False
            logger.warning(
                "safe import: post-apply verify read failed", exc_info=True
            )
            audit.controller_write = "sent"
            audit.verified = False
            audit.verify_read_failed = True
            return True

        if presence_guard is not None and not presence_guard():
            return False

        if on_readback is not None:
            on_readback(readback)
        mismatched, unverifiable = verify_applied_snapshot(
            snapshot_as_sent(snapshot, apply_result), readback
        )
        audit.verify_mismatched = mismatched
        audit.verify_unverifiable = unverifiable
        audit.unverified_writes = self._unverified_writes_after_final_safe_import_read(
            audit.unverified_writes,
            mismatched,
            unverifiable,
        )
        # The bar says what's still open too, and this read has the last word.
        apply_result.unverified_writes = audit.unverified_writes
        if mismatched or unverifiable or audit.unverified_writes:
            audit.controller_write = "sent"
            audit.verified = False
        else:
            audit.controller_write = "verified"
            audit.verified = True
        return True

    def clear_diagnostic_logs(self) -> None:
        def cancel_callback(_sender=None, _app_data=None, _user_data=None) -> None:
            dpg.delete_item(CLEAR_DIAGNOSTIC_LOGS_CONFIRM_MODAL)

        def confirm_callback(_sender=None, _app_data=None, _user_data=None) -> None:
            self._clear_diagnostic_logs_confirmed()

        def open_fn() -> None:
            with dpg.window(
                tag=CLEAR_DIAGNOSTIC_LOGS_CONFIRM_MODAL,
                label=t("diagnostics.clear_logs_confirm.title"),
                modal=True,
                no_close=False,
                no_resize=True,
                width=420,
                height=170,
            ):
                dpg.add_text(
                    t("diagnostics.clear_logs_confirm.body"),
                    wrap=380,
                )
                dpg.add_spacer(height=8)
                with dpg.group(horizontal=True):
                    dpg.add_button(
                        label=t("actions.cancel"),
                        width=100,
                        callback=cancel_callback,
                    )
                    dpg.add_button(
                        label=t("diagnostics.clear_logs_confirm.confirm"),
                        width=120,
                        tag=CLEAR_DIAGNOSTIC_LOGS_CONFIRM_BUTTON,
                        callback=confirm_callback,
                    )

        self._defer_modal_swap(
            open_fn,
            delete_tags=CLEAR_DIAGNOSTIC_LOGS_MODAL_SWAP_DELETE_TAGS,
            key="clear_diagnostic_logs_confirm",
            notify_if_dropped=True,
        )

    def _clear_diagnostic_logs_confirmed(self) -> None:
        if dpg.does_item_exist(CLEAR_DIAGNOSTIC_LOGS_CONFIRM_MODAL):
            dpg.delete_item(CLEAR_DIAGNOSTIC_LOGS_CONFIRM_MODAL)
        self.device_service.clear_event_log()
        self.device_service.log_i18n_event("log.diagnostics.logs_cleared")
        self.refresh_shell()
        self.refresh_current_screen()

    def export_rich_diagnostic_bundle(self) -> None:
        bundle = self.diagnostic_bundle_service
        if not isinstance(bundle, DiagnosticBundleService):
            self.device_service.log_i18n_event("log.diagnostics.bundle_unavailable")
            self.refresh_shell()
            self.refresh_current_screen()
            return
        try:
            manifest = bundle.preview_bundle_manifest(
                include_archived=True,
                wear_ledger_days=90,
                device_identity=self._bundle_device_identity(),
            )
        except Exception:  # noqa: BLE001 — preview failure should not crash
            logger.exception("Diagnostics rich bundle: preview manifest raised")
            self.device_service.log_i18n_event("log.diagnostics.bundle_failed")
            self.refresh_shell()
            self.refresh_current_screen()
            return
        def open_preview() -> None:
            diagnostic_bundle_preview.open_preview_modal(
                self,
                manifest,
                on_export=lambda: self._export_rich_diagnostic_bundle_now(),
            )

        # Inline as before when nothing precedes it (its on_close deletes it,
        # so a stale copy is not the normal case). The Export button stays
        # enabled during HID jobs, so a click can land while a job's outcome
        # modal holds the create slot; then it takes the seam.
        swap_key = "diagnostics_bundle_preview"
        if self._modal_open_needs_seam(
            diagnostic_bundle_preview.PREVIEW_MODAL_TAG, swap_key
        ):
            self._defer_modal_swap(
                open_preview,
                delete_tags=(diagnostic_bundle_preview.PREVIEW_MODAL_TAG,),
                key=swap_key,
                owner_screen="diagnostics",
                notify_if_dropped=True,
            )
            return
        open_preview()

    def _export_rich_diagnostic_bundle_now(self) -> None:
        """Export the full DiagnosticBundleService ZIP from the Diagnostics screen.

        Writes a ZIP via ``diagnostic_bundle_service.generate_bundle_zip``
        (report.md + module passports + wear-ledger summary),
        records the wear-ledger event, and best-effort opens the folder. Guards
        a missing / wrong-typed service so the button degrades instead of
        crashing.
        """

        bundle = self.diagnostic_bundle_service
        if not isinstance(bundle, DiagnosticBundleService):
            self.device_service.log_i18n_event("log.diagnostics.bundle_unavailable")
            self.refresh_shell()
            self.refresh_current_screen()
            return
        target = (
            bundle.base_dir
            / f"diagnostic_bundle_{time.strftime('%Y-%m-%d_%H%M%S')}.zip"
        )
        try:
            result = bundle.generate_bundle_zip(
                target,
                include_archived=True,
                wear_ledger_days=90,
                device_identity=self._bundle_device_identity(),
            )
        except Exception:  # noqa: BLE001 — surface as a failed export, never crash
            logger.exception("Diagnostics rich bundle: generate_bundle_zip raised")
            result = None
        if result is None:
            self.device_service.log_i18n_event("log.diagnostics.bundle_failed")
            self.refresh_shell()
            self.refresh_current_screen()
            return
        self._last_diagnostic_bundle_path = result
        bundle.emit_generated_event(
            output_filename=result.name,
            bundle_format="zip",
            include_archived=True,
            wear_ledger_days=90,
        )
        self.device_service.log_i18n_event(
            "log.diagnostics.exported_bundle", path=result
        )
        self._try_open_bundle_folder(result)
        self.refresh_shell()
        self.refresh_current_screen()

    def _bundle_device_identity(self) -> dict:
        """Best-effort device identity for the rich bundle's Hardware section.

        Every missing field becomes
        "Unknown" downstream, so partial data is fine.
        """

        try:
            state = self.device_service.state
        except Exception:  # noqa: BLE001 — best-effort
            logger.exception("Diagnostics rich bundle: device state lookup raised")
            return {}
        firmware_version = getattr(state, "firmware_version", None) or None
        if firmware_version and firmware_version != "Unknown" and not (
            trust_labels.refreshed_this_connection(self.device_service, "firmware")
        ):
            firmware_version += " (last read)"  # The report is in English.
        summary_sources = getattr(state, "summary_sources", {}) or {}
        return {
            "product_string": getattr(state, "product_name", None) or None,
            "firmware_version": firmware_version,
            "firmware_source": summary_sources.get("firmware") if firmware_version else None,
            "connection": getattr(state, "connection_state", None) or None,
            "active_slot": self.profile_in_use,
        }

    def _try_open_bundle_folder(self, path) -> None:
        """Best-effort File Explorer open of the bundle's containing folder."""

        if not hasattr(os, "startfile"):
            return
        from zd_app.storage._output_guards import guarded_output_directory

        try:
            with guarded_output_directory(
                path.parent, path.parent, allow_fallback=False
            ) as directory:
                os.startfile(str(directory.path))  # type: ignore[attr-defined]
        except (OSError, ValueError):
            logger.exception("Diagnostics rich bundle: failed to open folder")

    def open_diagnostics_bundle_folder(self) -> None:
        """Best-effort File Explorer open for the configured diagnostics folder."""

        if not hasattr(os, "startfile"):
            return
        configured = self.settings.diagnostics_bundle_dir
        if _is_unc_path_value(configured):
            self.device_service.log_i18n_event(
                "log.diagnostics.open_folder_unc_rejected"
            )
            self.refresh_shell()
            self.refresh_current_screen()
            return
        try:
            with self.diagnostics_service.output_directory(configured) as directory:
                # Keep every ancestor pinned through shell dispatch. Explorer
                # owns any later asynchronous use after startfile returns.
                os.startfile(str(directory.path))  # type: ignore[attr-defined]
                if directory.used_fallback:
                    self.device_service.log_i18n_event(
                        "log.diagnostics.open_folder_safe_fallback"
                    )
        except Exception:  # noqa: BLE001 — opening a folder should never crash the app
            logger.exception("Diagnostics bundle folder: failed to open folder")
            self.device_service.log_i18n_event("log.diagnostics.open_folder_failed")
        finally:
            self.refresh_shell()
            self.refresh_current_screen()

    def update_setting(self, key: str, value) -> None:
        if key == "logging_verbosity":
            from zd_app.services.logging_setup import (
                apply_logging_verbosity,
                normalize_logging_verbosity,
            )

            value = normalize_logging_verbosity(value)
            setattr(self.settings, key, value)
            # Apply the live logging change even if saving preferences fails
            # (e.g. disk full), so switching Logging Verbosity to Off always
            # stops file writes immediately.
            self._guarded_settings_save("update logging verbosity")
            apply_logging_verbosity(self.settings.logging_verbosity)
        else:
            setattr(self.settings, key, value)
            self._guarded_settings_save(f"update {key}")
        self._log_setting_updated(key)
        self.refresh_shell()

    def _guarded_settings_save(self, context: str) -> bool:
        """Persist settings, telling the user (not raising) on OSError.

        A disk-full / locked-file save failure must not abort the caller before
        it applies the matching locale / router / UI changes — otherwise
        in-memory state diverges from what's persisted AND from what's on
        screen. Mirrors the first-run-ack + crash-review guarded saves. Returns
        whether the save succeeded.
        """

        try:
            self.settings_store.save(self.settings)
            return True
        except OSError:
            logger.exception("%s: settings save failed", context)
            self._report_settings_not_saved()
            return False

    def _report_settings_not_saved(self) -> None:
        self.device_service.log_i18n_event("settings.app.save_failed")
        self._update_apply_status(t("settings.app.save_failed"), False)

    def _wants_dark(self) -> bool:
        """Like Windows, until one is picked here."""

        picked = self.settings.colors
        return windows_is_dark() if picked == "system" else picked == "dark"

    def _show_wanted_colors(self) -> None:
        dark = self._wants_dark()
        if dark != self._dark_on_screen:
            self._dark_on_screen = dark
            repaint("dark" if dark else "light")
            dark_switch.refresh()
            frame.refresh_menu(self, self._section(self.current_screen))
            if self.open_page is not None:
                self.open_page.show_colors()
            preferences.refresh_colors(self)
        set_title_bar(dark)

    def update_colors(self, colors: str) -> None:
        """``colors`` is "light", "dark" or "system"."""

        self.settings.colors = colors
        self._guarded_settings_save("update colors")
        self._show_wanted_colors()
        preferences.refresh_colors(self)
        self._log_setting_updated("colors")

    def flip_dark(self) -> None:
        self.update_colors("light" if self._dark_on_screen else "dark")

    def update_language(self, locale: str) -> None:
        normalized = locale if locale in SUPPORTED_LOCALES else DEFAULT_LOCALE
        self.settings.language = normalized
        # Apply the locale regardless of save success so in-memory state, the
        # active locale, and the visible UI stay consistent (A4).
        self._guarded_settings_save("update language")
        self._locale_router.set_locale(normalized)
        self._log_setting_updated("language")

    def restore_app_defaults(self) -> None:
        from zd_app.services.logging_setup import apply_logging_verbosity

        # Some record what the user has already seen, so they aren't preferences.
        self.settings = AppSettings(
            first_run_acknowledged=self.settings.first_run_acknowledged,
            last_reviewed_crash_timestamp=self.settings.last_reviewed_crash_timestamp,
        )
        self._guarded_settings_save("restore defaults")
        apply_logging_verbosity(self.settings.logging_verbosity)
        self._locale_router.set_locale(self.settings.language)
        self.device_service.log_i18n_event("log.settings.restored_defaults")
        # LocaleRouter no-ops when the locale is already current, but Restore
        # Defaults flips other settings (logging verbosity, etc.) that the UI surfaces only after a rebuild. Always rebuild here;
        # the rebuild is idempotent so a second-from-_on_locale_changed call
        # on actual locale change is harmless.
        self._show_wanted_colors()
        self.rebuild_full_ui()

    def _on_locale_changed(self, old_locale: str, new_locale: str) -> None:
        bind_default_font(new_locale)
        self.rebuild_full_ui()

    def _log_setting_updated(self, key: str) -> None:
        label_key = SETTING_LABEL_KEYS.get(key)
        if label_key is None:
            self.device_service.log_i18n_event("log.setting.updated", label=key)
        else:
            self.device_service.log_i18n_event("log.setting.updated", label_key=label_key)


def _last_apply_result_text(device_service) -> str:
    value = getattr(device_service, "last_apply_result", None)
    if isinstance(value, str) and value:
        return value
    if isinstance(value, (LogEntry, ComposedLogEntry)):
        return render_log_message(value)
    return ""


def set_window_title_unicode(title: str) -> int:
    """Set this process window title through SetWindowTextW on Windows."""

    try:
        user32 = load_system_dll("user32")
    except OSError:
        return 0

    user32.SetWindowTextW.argtypes = [w.HWND, w.LPCWSTR]
    user32.SetWindowTextW.restype = w.BOOL

    found = own_windows(user32)
    for hwnd in found:
        user32.SetWindowTextW(hwnd, title)
    return len(found)
