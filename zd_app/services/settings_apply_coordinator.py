"""Coordinates the apply pipeline: per-setting dispatch, result aggregation,
retry-on-transient bookkeeping. DPG-free; the UI layer (AppShell) wires up
callbacks and renders modals.

Extracted from zd_app.ui.app_shell as part of decomposing AppShell into
DPG-free service helpers.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, replace
from typing import Callable, Literal

from zd_app.i18n import t
from zd_app.services.settings_service import (
    BackPaddleBinding,
    ButtonMapping,
    ButtonSlot,
    ControllerSessionAdmission,
    ControllerSnapshot,
    DISCONNECT_WIN32_ERRORS,
    ERROR_WRITE_TIMEOUT,
    MacroSlot,
    SettingsService,
    WRITE_QUIET_S,
    WriteOutcome,
    profile_number,
)
from zd_app.services.write_verification import (
    ApplyReadbackVerification,
    apply_label_for_entry,
    apply_labels_for,
)


logger = logging.getLogger(__name__)

# After this long, the check before an Apply starts no more button reads.
BINDING_CHECK_BUDGET_S = 3.0
_BINDING_LABEL_PREFIX = "binding_"
_PADDLE_LABEL_PREFIX = "back_paddle_"

Held = ButtonMapping | BackPaddleBinding  # What a button does now.


def _safe_invoke(callback: Callable[..., object] | None, *args, _name: str = "callback") -> None:
    # A misbehaving listener must not abort the apply pipeline; downstream
    # writes need to run regardless of upstream callback failures.
    if callback is None:
        return
    try:
        callback(*args)
    except Exception as exc:
        logger.warning("Coordinator listener %s raised: %s", _name, exc)


def outcome_is_success(outcome) -> bool:
    # None means the write_fn returned no outcome at all (a miswired stub or
    # service, e.g. a bare None return). That is a wiring bug, not a success —
    # count it as a failure so it can't silently masquerade as applied.
    if outcome is None:
        return False
    name = getattr(outcome, "name", None)
    value = getattr(outcome, "value", None)
    return name in {"OK", "OK_WITH_RETRY"} or value in {"ok", "ok_with_retry"}


def outcome_used_retry(outcome) -> bool:
    name = getattr(outcome, "name", None)
    value = getattr(outcome, "value", None)
    return name == "OK_WITH_RETRY" or value == "ok_with_retry"


def outcome_label(outcome) -> str:
    if outcome is None:
        return "ok"
    return str(getattr(outcome, "value", outcome))


_OUTCOME_ERROR_KEYS: dict[str, str] = {
    "write_failed": "apply.error.write_failed",
    "unknown": "apply.read.not_responding",
    "not_sent": "apply.error.not_sent",
    "verify_failed": "apply.error.verify_failed",
    "device_not_found": "apply.error.device_not_found",
    "ambiguous_device": "apply.error.ambiguous_device",
    "open_failed": "apply.error.open_failed",
}


def result_error_text(result) -> str:
    outcome = getattr(result, "outcome", None)
    if outcome is None:
        # outcome_is_success(None) is False, so a no-outcome result lands on
        # the failure path; name the wiring bug instead of labelling it "ok".
        return "write returned no outcome"
    label = outcome_label(outcome)
    error_key = _OUTCOME_ERROR_KEYS.get(label)
    message = t(error_key) if error_key is not None else label
    error_code = getattr(result, "error_code", None)
    if error_code == ERROR_WRITE_TIMEOUT:
        return t("apply.read.not_responding")
    if error_code is not None and outcome != WriteOutcome.UNKNOWN:
        message = t("apply.error.with_code", message=message, code=error_code)
    return message


def result_is_transient(result) -> bool:
    outcome = getattr(result, "outcome", None)
    return outcome_label(outcome) in ("write_failed", "not_sent", "unknown")


# The write never got as far as the controller.
NEVER_SENT = (
    WriteOutcome.DEVICE_NOT_FOUND, WriteOutcome.AMBIGUOUS_DEVICE, WriteOutcome.OPEN_FAILED,
    WriteOutcome.NOT_SENT,
)


def _writes_begun(settings_service) -> object:
    return getattr(settings_service, "setting_writes_begun", None)


#: How far a setting that didn't succeed got: the controller (or the connection)
#: turned it down, it never went out, or sending went wrong and nobody can tell.
WriteProblem = Literal["failed", "not_sent", "unknown"]


@dataclass
class ApplyFailure:
    setting_label: str
    error: str
    is_transient: bool
    retry_fn: Callable[[], object] | None = field(default=None, repr=False, compare=False)
    on_success: Callable[[], None] | None = field(default=None, repr=False, compare=False)
    sensitivity_downgrades_on_success: tuple[str, ...] = ()
    problem: WriteProblem = "failed"
    # Which of the controller's profiles it was for, from 1.
    controller_profile: int | None = None


@dataclass
class ApplyResult:
    total_attempted: int = 0
    succeeded: int = 0
    # Labels are evidence of dispatched setters, not requested-field counters.
    attempted_labels: tuple[str, ...] = ()
    succeeded_labels: tuple[str, ...] = ()
    retry_recoveries: int = 0
    failed: list[ApplyFailure] = field(default_factory=list)
    sensitivity_downgrades: tuple[str, ...] = ()
    # 8-point curves left out: no confirmed support, and no 3-point one to send.
    left_out_curves: tuple[str, ...] = ()
    unverified_writes: tuple[str, ...] = ()
    # Names of button slots left alone, because what the controller has there
    # is something this app could not put back.
    kept_bindings: tuple[str, ...] = ()
    # Those the user agreed to lose, by the name of their button.
    replaced_bindings: Mapping[str, Held] = field(default_factory=dict)
    # See ``WrapperProfile.maybe_renamed_paddles``.
    maybe_renamed_paddles: tuple[str, ...] = ()
    # Profile Apply attaches this best-effort, post-burst read-only result.  It
    # remains None when no sweep completed, so existing callers keep
    # their current result semantics.
    readback_verification: ApplyReadbackVerification | None = None
    no_restore_point: bool = False
    # What the Apply was asked to write, and after a Retry how all of that went.
    snapshot: ControllerSnapshot | None = field(default=None, repr=False, compare=False)
    whole: ApplyResult | None = field(default=None, repr=False, compare=False)

    @property
    def nothing_sent(self) -> bool:
        """Nothing got as far as the controller. ``total_attempted`` also counts skipped fields."""

        return not self.attempted_labels and len(self.failed) >= self.total_attempted

    def count_problem(self, problem: WriteProblem) -> int:
        return sum(1 for failure in self.failed if failure.problem == problem)

    @property
    def sent(self) -> int:
        """How many settings went out, or may have."""

        return self.total_attempted - self.count_problem("not_sent")


@dataclass
class _ApplyWriteState:
    abort_remaining: bool = False
    abort_error_key: str = "apply.error.identity_changed_not_written"
    operation_is_current: Callable[[], bool] | None = None
    run_operation: Callable[[Callable[[], object]], object] | None = None
    # The controller's profile all of it is for, from 1.
    controller_profile: int | None = None


def snapshot_as_sent(
    snapshot: ControllerSnapshot,
    apply_result: ApplyResult,
) -> ControllerSnapshot:
    """Return the snapshot that the coordinator actually sent.

    An unconfirmed cat-0x86 capability writes the existing 3-point host curve
    and records the matching ``sens_*`` downgrade label, here or with the failure. The original 8-point
    rider is intent, not sent bytes, so callers that persist or verify an
    applied snapshot must clear only those riders. Button slots that were left
    alone, and curves that were left out, were not sent either.
    """

    rider_by_label = {
        "sens_left": "sensitivity_left_8point",
        "sens_right": "sensitivity_right_8point",
    }
    updates: dict[str, object] = {
        rider_name: None
        for label, rider_name in rider_by_label.items()
        if label
        in (
            *getattr(apply_result, "sensitivity_downgrades", ()),
            *(
                failed
                for failure in getattr(apply_result, "failed", ())
                for failed in getattr(failure, "sensitivity_downgrades_on_success", ())
            ),
            *getattr(apply_result, "left_out_curves", ()),
        )
        and getattr(snapshot, rider_name) is not None
    }
    kept = getattr(apply_result, "kept_bindings", ())
    bindings = snapshot.button_bindings or {}
    if isinstance(kept, tuple) and any(slot.name in kept for slot in bindings):
        updates["button_bindings"] = {
            slot: mapping for slot, mapping in bindings.items() if slot.name not in kept
        }
    paddles = snapshot.back_paddle_bindings or {}
    if isinstance(kept, tuple) and any(slot.name in kept for slot in paddles):
        updates["back_paddle_bindings"] = {
            slot: binding for slot, binding in paddles.items() if slot.name not in kept
        }
    return replace(snapshot, **updates) if updates else snapshot


def snapshot_that_went_out(
    snapshot: ControllerSnapshot,
    apply_result: ApplyResult,
) -> ControllerSnapshot:
    """Of :func:`snapshot_as_sent`, only what got to the controller, or may have."""

    sent = snapshot_as_sent(snapshot, apply_result)
    out = set(apply_result.attempted_labels)
    updates: dict[str, object] = {}
    for name in (f.name for f in fields(sent)):
        value = getattr(sent, name)
        if isinstance(value, dict):
            updates[name] = {
                slot: one for slot, one in value.items() if apply_label_for_entry(name, slot) in out
            }
        elif out.isdisjoint(apply_labels_for(name, sent)):
            updates[name] = None
    return replace(sent, **updates)


def _merge_unique_labels(*groups: object) -> tuple[str, ...]:
    """Union string labels across tuple/list groups in first-seen order."""

    merged: list[str] = []
    for group in groups:
        if not isinstance(group, (tuple, list)):
            continue
        for label in group:
            if isinstance(label, str) and label not in merged:
                merged.append(label)
    return tuple(merged)


def kept_untried(kept: tuple[str, ...], earlier: Mapping[str, str]) -> tuple[str, ...]:
    """Which of the buttons a Retry left alone were never written before it either.

    ``earlier`` is the problem each label had. One that was tried and went wrong
    could have changed, so leaving it alone now doesn't settle how that went.
    """

    return tuple(
        name
        for name in kept
        if all(
            earlier.get(f"{prefix}{name}", "not_sent") == "not_sent"
            for prefix in (_BINDING_LABEL_PREFIX, _PADDLE_LABEL_PREFIX)
        )
    )


def with_retry(before: ApplyResult, again: ApplyResult) -> ApplyResult:
    """How an Apply went as a whole, after a Retry of what had failed.

    A Retry that didn't send a setting says nothing new about it, so the earlier
    problem stands.
    """

    earlier = {failure.setting_label: failure for failure in before.failed}
    retried = {failure.setting_label: failure for failure in again.failed}
    failed = [
        earlier.get(label, failure) if failure.problem == "not_sent" else failure
        for label, failure in retried.items()
    ]
    kept = kept_untried(
        again.kept_bindings, {label: failure.problem for label, failure in earlier.items()}
    )
    left = [
        failure
        for label, failure in earlier.items()
        if label not in retried and label not in again.succeeded_labels
    ]
    return replace(
        before,
        attempted_labels=_merge_unique_labels(before.attempted_labels, again.attempted_labels),
        succeeded_labels=_merge_unique_labels(before.succeeded_labels, again.succeeded_labels),
        failed=left + failed,
        sensitivity_downgrades=again.sensitivity_downgrades,
        left_out_curves=again.left_out_curves,
        kept_bindings=kept,
        readback_verification=None,
        whole=None,
    )


def _merge_sensitivity_downgrades(*groups: object) -> tuple[str, ...]:
    """Union supported downgrade labels in deterministic first-seen order."""

    return _merge_unique_labels(*groups)


def _merge_unverified_writes(*groups: object) -> tuple[str, ...]:
    """Union unverified-write labels in deterministic first-seen order."""

    return _merge_unique_labels(*groups)


def _failed_binding_slot(failure: ApplyFailure) -> ButtonSlot | MacroSlot | None:
    for prefix, slots in ((_BINDING_LABEL_PREFIX, ButtonSlot), (_PADDLE_LABEL_PREFIX, MacroSlot)):
        if failure.setting_label.startswith(prefix):
            return slots.__members__.get(failure.setting_label.removeprefix(prefix))
    return None


def _macros_to_keep(
    settings_service: SettingsService,
    writing: Mapping[MacroSlot, BackPaddleBinding | None],
    on_read: Callable[[MacroSlot, BackPaddleBinding], None] | None = None,
    *,
    agreed: Mapping[str, Held],
) -> tuple[str, ...]:
    """Names of the extra buttons that have a macro ``writing`` would replace.

    Not if it's the one in ``agreed``. One that an earlier try sent only a part of is
    kept too: nothing tells it from a macro that another app put there.
    Like in :func:`_bindings_to_keep`, one that can't be read now goes by what it was
    last read as, and isn't kept if that isn't known.
    """

    last_seen = getattr(settings_service, "last_seen_back_paddle_binding", lambda _slot: None)
    kept: list[str] = []
    unread = 0
    deadline = time.monotonic() + BINDING_CHECK_BUDGET_S
    for slot, binding in writing.items():
        held = None
        if unread < 2 and time.monotonic() <= deadline:
            try:
                held = settings_service.get_back_paddle_binding(slot)
            except Exception as exc:  # noqa: BLE001 - this check must not stop an Apply
                logger.warning("apply: could not check extra button %s first: %s", slot, exc)
            unread = 0 if isinstance(held, BackPaddleBinding) else unread + 1
        if not isinstance(held, BackPaddleBinding):
            held = last_seen(slot)
        if not isinstance(held, BackPaddleBinding):
            continue
        if on_read is not None:
            on_read(slot, held)
        if held.macro is not None and held not in (binding, agreed.get(slot.name)):
            kept.append(slot.name)
    return tuple(kept)


def _bindings_to_keep(
    settings_service: SettingsService,
    writing: Mapping[ButtonSlot, ButtonMapping | None],
    on_read: Callable[[ButtonSlot, ButtonMapping], None] | None = None,
    *,
    agreed: Mapping[str, Held],
) -> tuple[str, ...]:
    """Names of the slots with a combo, key or macro that ``writing`` would replace.

    Not if it's the one in ``agreed``. ``on_read`` gets each mapping that can be written back.

    A slot that can't be read now goes by what it was last read as on this
    connection. Without that nothing is known about it, and it isn't kept. One last
    read with something that can't be put back is kept, whatever it reads as now:
    no restore point has it, so a single wrong answer would lose it. Two
    unread in a row, or running out of time, means the controller isn't
    answering, so stop asking.
    """

    last_seen = getattr(settings_service, "last_seen_button_binding", lambda _slot: None)
    kept = {
        slot.name: seen
        for slot, new in writing.items()
        if (seen := last_seen(slot)) is not None
        and not seen.is_plain
        and seen not in (new, agreed.get(slot.name))
    }
    unread = 0
    deadline = time.monotonic() + BINDING_CHECK_BUDGET_S
    for slot, new in writing.items():
        if time.monotonic() > deadline:
            break
        try:
            mapping = settings_service.get_button_binding(slot)
        except Exception as exc:  # noqa: BLE001 - this check must not stop an Apply
            logger.warning("apply: could not check binding %s first: %s", slot, exc)
            mapping = None
        if not isinstance(mapping, ButtonMapping):
            unread += 1
            if unread == 2:
                break
            continue
        unread = 0
        if mapping.is_writable and on_read is not None:
            on_read(slot, mapping)
        if not (mapping.is_plain or mapping in (new, agreed.get(slot.name))):
            kept[slot.name] = mapping
        elif slot.name in kept and kept[slot.name].is_writable:
            del kept[slot.name]
    return tuple(slot.name for slot in writing if slot.name in kept)


# Declarative trailer steps preserving hardware-validated write order.
# Each tuple is (setting_label, snapshot_attr, settings_service_method_name).
_PRE_SENSITIVITY_TRAILER_STEPS: tuple[tuple[str, str, str], ...] = (
    ("vibration", "vibration", "set_vibration"),
    ("deadzones", "deadzones", "set_all_deadzones"),
    ("axis_inv_left", "axis_inversion_left", "set_left_stick_inversion"),
    ("axis_inv_right", "axis_inversion_right", "set_right_stick_inversion"),
)

# Each tuple is (setting_label, attr_8point, setter_8point, attr_3point, setter_3point).
_SENSITIVITY_TRAILER_STEPS: tuple[tuple[str, str, str, str, str], ...] = (
    (
        "sens_left",
        "sensitivity_left_8point",
        "set_left_stick_sensitivity_curve_8point",
        "sensitivity_left",
        "set_left_stick_sensitivity_curve",
    ),
    (
        "sens_right",
        "sensitivity_right_8point",
        "set_right_stick_sensitivity_curve_8point",
        "sensitivity_right",
        "set_right_stick_sensitivity_curve",
    ),
)

_POST_SENSITIVITY_TRAILER_STEPS: tuple[tuple[str, str, str], ...] = (
    ("trigger_left", "trigger_left", "set_left_trigger_settings"),
    ("trigger_right", "trigger_right", "set_right_trigger_settings"),
)


def bind_operation_admission(
    settings_service: SettingsService | None,
    admission: ControllerSessionAdmission | None = None,
) -> tuple[
    Callable[[], bool] | None,
    Callable[[Callable[[], object]], object] | None,
]:
    """Bind one logical operation to ``admission``, or the service's current session."""

    if settings_service is None:
        return None, None
    service_type = type(settings_service)
    admit_operation = getattr(service_type, "admit_write_operation", None)
    admission_is_current = getattr(service_type, "session_admission_is_current", None)
    if not (callable(admit_operation) and callable(admission_is_current)):
        return None, None
    operation_admission = admission or admit_operation(settings_service)
    operation_is_current: Callable[[], bool] = lambda: (
        operation_admission is not None
        and admission_is_current(settings_service, operation_admission)
    )
    run_operation: Callable[[Callable[[], object]], object] | None = None
    operation_runner = getattr(service_type, "run_write_operation", None)
    if callable(operation_runner) and operation_admission is not None:
        run_operation = lambda callback: operation_runner(
            settings_service,
            operation_admission,
            callback,
        )
    return operation_is_current, run_operation


def _bind_operation_to_profile(
    settings_service: SettingsService | None,
) -> tuple[
    Callable[[], bool] | None,
    Callable[[Callable[[], object]], object] | None,
    int,
]:
    """Bind one operation to the current session, and say which profile that's for.

    Picking another profile ends the session, so nothing of it goes there.
    """

    while True:
        profile = profile_number(settings_service)
        bound = bind_operation_admission(settings_service)
        if profile_number(settings_service) == profile:
            return *bound, profile


def _session_timed_out(settings_service: object) -> bool:
    """Whether the session ended on a timeout rather than a lost device."""

    return getattr(settings_service, "stopped_answering", False) is True


def _failure_with_error(
    failure: ApplyFailure,
    error: str,
    *,
    is_transient: bool,
    problem: WriteProblem = "failed",
) -> ApplyFailure:
    """Copy retry metadata from an existing failure with an updated error."""

    return ApplyFailure(
        setting_label=failure.setting_label,
        error=error,
        is_transient=is_transient,
        problem=problem,
        retry_fn=failure.retry_fn,
        on_success=failure.on_success,
        sensitivity_downgrades_on_success=failure.sensitivity_downgrades_on_success,
        controller_profile=failure.controller_profile,
    )


class SettingsApplyCoordinator:
    """Drives the apply pipeline against a SettingsService and aggregates outcomes.

    The coordinator is i18n-aware (via ``zd_app.i18n.t``) but DPG-free; rendering
    failure modals + recording log entries lives in the UI layer.
    """

    def __init__(
        self,
        settings_service: SettingsService | None,
        on_apply_started: Callable[[], None] | None = None,
        on_apply_finished: Callable[[ApplyResult], None] | None = None,
        step_size_trailer_delay_s: float = WRITE_QUIET_S,
        field_trailer_delay_s: float = WRITE_QUIET_S,
    ) -> None:
        self._settings_service = settings_service
        self._on_apply_started = on_apply_started
        self._on_apply_finished = on_apply_finished
        # Settings sent back to back are not always kept by the controller, and
        # this is not specific to one category. Each write is preceded by
        # WRITE_QUIET_S of quiet time. SettingsService enforces the same gap for
        # every caller, so the wait is not added twice. Configurable so tests can
        # drive trailers with zero delay.
        self._step_size_trailer_delay_s = step_size_trailer_delay_s
        self._field_trailer_delay_s = field_trailer_delay_s

    def set_settings_service(self, settings_service: SettingsService | None) -> None:
        """Late-bind the settings service when the controller connects after startup."""

        self._settings_service = settings_service

    def apply_snapshot(
        self,
        snapshot: ControllerSnapshot,
        on_binding_read: Callable[[ButtonSlot, ButtonMapping], None] | None = None,
        *,
        replacing: Mapping[str, Held] | None = None,
    ) -> ApplyResult:
        """Send ``snapshot``.

        ``on_binding_read`` is told what a button does now, before anything is
        sent. If it raises, nothing is. ``replacing`` has the combos, keyboard keys
        and macros that may be replaced, by the name of their button. One with
        something else by now is left alone.
        """

        _safe_invoke(self._on_apply_started, _name="on_apply_started")

        if self._settings_service is None:
            result = ApplyResult(
                total_attempted=0,
                succeeded=0,
                failed=[
                    ApplyFailure(
                        setting_label="settings_service",
                        error="apply.failure.error.not_available",
                        is_transient=False,
                    )
                ],
            )
            _safe_invoke(self._on_apply_finished, result, _name="on_apply_finished")
            return result

        # Not a copy: ``on_binding_read`` may add to it.
        result = ApplyResult(
            snapshot=snapshot, replaced_bindings={} if replacing is None else replacing
        )
        write_state = _ApplyWriteState()
        write = self._make_writer(result, write_state)
        settings_service = self._settings_service
        field_delay = self._field_trailer_delay_s

        # Bind the whole operation before any service call, including the
        # capability probe below.  A probe can overlap a stop/start; admitting
        # only after it returns would accidentally bless the replacement
        # session and let it inherit the original snapshot.
        (
            write_state.operation_is_current,
            write_state.run_operation,
            write_state.controller_profile,
        ) = _bind_operation_to_profile(settings_service)

        # Probe the 8-point capability ONCE, up front, before any write in this
        # apply can disconnect + latch the controller binding (which nulls the
        # cached verdict). A lazy mid-pipeline probe — after the burst — would,
        # on a flaky just-reconnected device, fire a fresh ~500ms device probe
        # that could return a DIFFERENT verdict than the one the snapshot was
        # built against, selecting the wrong sensitivity-curve branch. The
        # short-circuit is preserved: a snapshot with no 8-point curve never
        # touches the device probe (keeps the 3-point path byte-for-byte and
        # leaves mock services unburdened — see the sensitivity dispatch below).
        has_8point_curve = (
            snapshot.sensitivity_left_8point is not None
            or snapshot.sensitivity_right_8point is not None
        )
        use_8point = has_8point_curve and settings_service.supports_8point_sensitivity()

        # Nobody was asked about a combo, keyboard key or macro that isn't in
        # ``replacing``, so look before the first write.
        result.kept_bindings = _bindings_to_keep(
            settings_service,
            snapshot.button_bindings or {},
            on_binding_read,
            agreed=result.replaced_bindings,
        ) + _macros_to_keep(
            settings_service,
            snapshot.back_paddle_bindings or {},
            on_binding_read,
            agreed=result.replaced_bindings,
        )

        def trailer_write(
            label,
            fn,
            *,
            on_success=None,
            sensitivity_downgrades_on_success=(),
        ):
            if write_state.abort_remaining:
                # The field is still part of the requested Apply, but it must
                # not touch the device after identity proof is lost. Route it
                # through the writer so the result records an explicit
                # not-written failure (and preserves its safe Retry closure).
                return write(
                    label,
                    fn,
                    on_success=on_success,
                    sensitivity_downgrades_on_success=(
                        sensitivity_downgrades_on_success
                    ),
                )
            # Per-field trailer: sleep first so the firmware is in a quiet
            # state before the next write hits, then fire the write.
            if field_delay > 0:
                time.sleep(field_delay)
            return write(
                label,
                fn,
                on_success=on_success,
                sensitivity_downgrades_on_success=(
                    sensitivity_downgrades_on_success
                ),
            )

        # --- First write, then the paddles ---
        # Only polling_rate remains in the burst: it is the first write into a
        # quiet firmware. back_paddle_bindings keeps its position right after it,
        # but each paddle now waits like every other field.
        if snapshot.polling_rate is not None:
            write(
                "polling",
                lambda: settings_service.set_polling_rate(snapshot.polling_rate),
            )
        for slot, binding in (snapshot.back_paddle_bindings or {}).items():
            if getattr(slot, "name", None) in result.kept_bindings:
                continue
            slot_label = slot.name if hasattr(slot, "name") else str(slot)
            trailer_write(
                f"{_PADDLE_LABEL_PREFIX}{slot_label}",
                lambda slot=slot, binding=binding: settings_service.set_back_paddle_binding(
                    slot, binding
                ),
            )

        # --- Vulnerable-field trailers (each preceded by field_delay sleep) ---
        # Safe pattern: one isolated write per firmware-quiet window
        # (WRITE_QUIET_S). Order
        # within the trailer is stable for predictable diagnostics; no field
        # is written in both the main burst and the trailer.
        #
        # axis_inversion needs the quiet time like the other fields and keeps
        # its original position (after deadzones, before sensitivities).
        for label, attr_name, setter_name in _PRE_SENSITIVITY_TRAILER_STEPS:
            value = getattr(snapshot, attr_name)
            if value is not None:
                trailer_write(
                    label,
                    lambda setter_name=setter_name, value=value: getattr(
                        settings_service, setter_name
                    )(value),
                )
        # Sensitivity writer dispatch (additive, capability-gated). On a capable
        # 1.2.9 / fw-1.24 device the snapshot carries the richer 8-point curve
        # alongside the legacy 3-point one; we write 0x86 then. The capability
        # probe (device-touching, cached on the service) is consulted ONLY when
        # the snapshot actually has an 8-point curve to write — short-circuit so
        # a legacy snapshot / mock service is never asked about 0x86 and the
        # 3-point path stays byte-for-byte unchanged. Either path goes through
        # trailer_write, so the per-field burst-rejection settle is preserved.
        # Per-stick fallback to 3-point if a stick lacks an 8-point curve.
        # ``use_8point`` was fixed at the start of this apply (see the up-front
        # capability probe) so a mid-burst disconnect can't flip the verdict
        # under us here.
        for label, attr_8pt, setter_8pt, attr_3pt, setter_3pt in _SENSITIVITY_TRAILER_STEPS:
            curve_8pt = getattr(snapshot, attr_8pt)
            curve_3pt = getattr(snapshot, attr_3pt)
            if use_8point and curve_8pt is not None:
                trailer_write(
                    label,
                    lambda setter_8pt=setter_8pt, curve_8pt=curve_8pt: getattr(
                        settings_service, setter_8pt
                    )(curve_8pt),
                )
            elif curve_3pt is not None:
                trailer_write(
                    label,
                    lambda setter_3pt=setter_3pt, curve_3pt=curve_3pt: getattr(
                        settings_service, setter_3pt
                    )(curve_3pt),
                    sensitivity_downgrades_on_success=(
                        (label,) if not use_8point and curve_8pt is not None else ()
                    ),
                )
            elif curve_8pt is not None:
                result.left_out_curves += (label,)
        for label, attr_name, setter_name in _POST_SENSITIVITY_TRAILER_STEPS:
            value = getattr(snapshot, attr_name)
            if value is not None:
                trailer_write(
                    label,
                    lambda setter_name=setter_name, value=value: getattr(
                        settings_service, setter_name
                    )(value),
                )
        for slot, mapping in (snapshot.button_bindings or {}).items():
            if getattr(slot, "name", None) in result.kept_bindings:
                continue
            slot_label = slot.name if hasattr(slot, "name") else str(slot)
            trailer_write(
                f"{_BINDING_LABEL_PREFIX}{slot_label}",
                lambda slot=slot, mapping=mapping: settings_service.set_button_binding(
                    slot,
                    mapping,
                ),
            )
        # Lighting zones go through the VERIFIED setter (write + settle +
        # read-back + re-write on confirmed mismatch), not the plain one. Three
        # same-category 0x10 writes fire back-to-back here (HOME -> LEFT ->
        # RIGHT), and sometimes WriteFile returns OK but the last zone still reads
        # back as it was, so a plain set_zone_lighting counts a false success and
        # nothing re-writes it.
        # Hardware repro 2026-06-27 (fw 1.24): re-applying a profile with
        # LEFT/RIGHT off/FLOW left RIGHT_LIGHT stuck at on/FADE on the first apply
        # (LEFT committed), converging only on a second apply. set_zone_lighting_
        # verified notices that and retries within one apply, as the step_size
        # trailer does.
        for zone, settings_obj in (snapshot.lighting_zones or {}).items():
            zone_label = zone.name if hasattr(zone, "name") else str(zone)
            trailer_write(
                f"lighting_{zone_label}",
                lambda zone=zone, settings_obj=settings_obj: settings_service.set_zone_lighting_verified(
                    zone,
                    settings_obj,
                ),
            )

        # --- step_size trailer (unchanged from prior work) ---
        # step_size (cat 0x0d) was the first field characterized with this
        # quirk. Kept as its own configurable delay.
        if snapshot.step_size is not None:
            if (
                not write_state.abort_remaining
                and self._step_size_trailer_delay_s > 0
            ):
                time.sleep(self._step_size_trailer_delay_s)
            # Verified write: this is the LAST write of the apply, after all the
            # others, and there a step_size sometimes read back as 1 although
            # WriteFile returned OK. So read back and re-write on a mismatch. If
            # it's still different then, that shows as a failed row.
            write(
                "step_size",
                lambda: settings_service.set_step_size_verified(snapshot.step_size),
            )

        _safe_invoke(self._on_apply_finished, result, _name="on_apply_finished")
        return result

    def retry_failures(
        self,
        failures: list[ApplyFailure],
        *,
        originating_result: ApplyResult | None = None,
    ) -> ApplyResult:
        # A retry click is one logical operation, not a set of independent
        # writes.  Bind it once so a stop/start between retry callbacks cannot
        # split the failed fields across two physical controllers.
        # A setting only goes back into the profile it was for.
        operation_is_current, run_operation, profile = (
            _bind_operation_to_profile(self._settings_service)
            if failures
            else (None, None, None)
        )
        retry_failures: list[ApplyFailure] = []
        elsewhere: list[ApplyFailure] = []
        for failure in failures:
            here = failure.controller_profile in (None, profile)
            (retry_failures if here else elsewhere).append(failure)
        retry_result = ApplyResult(
            total_attempted=len(failures),
            failed=[
                _failure_with_error(
                    failure,
                    t("apply.error.other_profile", number=failure.controller_profile),
                    is_transient=True,
                    problem="not_sent",
                )
                for failure in elsewhere
            ],
            sensitivity_downgrades=_merge_sensitivity_downgrades(
                getattr(originating_result, "sensitivity_downgrades", ())
            ),
            left_out_curves=_merge_unique_labels(
                getattr(originating_result, "left_out_curves", ())
            ),
            unverified_writes=_merge_unverified_writes(
                getattr(originating_result, "unverified_writes", ())
            ),
            kept_bindings=_merge_unique_labels(
                getattr(originating_result, "kept_bindings", ())
            ),
            replaced_bindings=getattr(originating_result, "replaced_bindings", {}),
            maybe_renamed_paddles=_merge_unique_labels(
                getattr(originating_result, "maybe_renamed_paddles", ())
            ),
            no_restore_point=bool(
                getattr(originating_result, "no_restore_point", False)
            ),
            snapshot=getattr(originating_result, "snapshot", None),
        )
        if not retry_failures:
            return retry_result

        # One of these may have been given a macro or key since, or couldn't be
        # read the first time. Look again before writing it.
        slots = [
            slot
            for failure in retry_failures
            if failure.retry_fn is not None
            and (slot := _failed_binding_slot(failure)) is not None
        ]
        if slots and self._settings_service is not None:
            whole = getattr(retry_result.snapshot, "back_paddle_bindings", None) or {}
            front = getattr(retry_result.snapshot, "button_bindings", None) or {}
            found = _bindings_to_keep(
                self._settings_service,
                {slot: front.get(slot) for slot in slots if isinstance(slot, ButtonSlot)},
                agreed=retry_result.replaced_bindings,
            ) + _macros_to_keep(
                self._settings_service,
                {slot: whole.get(slot) for slot in slots if isinstance(slot, MacroSlot)},
                agreed=retry_result.replaced_bindings,
            )
            retry_failures = [
                failure
                for failure in retry_failures
                if (slot := _failed_binding_slot(failure)) is None
                or slot.name not in found
            ]
            retry_result.total_attempted = len(elsewhere) + len(retry_failures)
            retry_result.kept_bindings = _merge_unique_labels(
                retry_result.kept_bindings, found
            )

        for failure in retry_failures:
            if failure.retry_fn is None:
                retry_result.failed.append(failure)
                continue
            if operation_is_current is not None and not operation_is_current():
                retry_result.failed.append(
                    _failure_with_error(
                        failure,
                        t(
                            "apply.error.not_responding_not_written"
                            if _session_timed_out(self._settings_service)
                            else "apply.error.device_not_found"
                        ),
                        is_transient=True,
                        problem="not_sent",
                    )
                )
                continue
            attempted, begun = retry_result.attempted_labels, _writes_begun(self._settings_service)

            def attempt_retry():
                retry_result.attempted_labels += (failure.setting_label,)
                return failure.retry_fn()

            try:
                result = (
                    run_operation(attempt_retry)
                    if run_operation is not None
                    else attempt_retry()
                )
            except Exception as exc:
                retry_result.failed.append(
                    _failure_with_error(
                        failure, str(exc), is_transient=False, problem="unknown"
                    )
                )
                continue

            retry_result.sensitivity_downgrades = _merge_sensitivity_downgrades(
                retry_result.sensitivity_downgrades,
                getattr(result, "sensitivity_downgrades", ()),
            )
            retry_result.unverified_writes = _merge_unverified_writes(
                retry_result.unverified_writes,
                getattr(result, "unverified_writes", ()),
                (failure.setting_label,)
                if getattr(result, "verify_inconclusive", False) is True
                else (),
            )
            retry_result.no_restore_point = (
                retry_result.no_restore_point
                or bool(getattr(result, "no_restore_point", False))
            )

            outcome = getattr(result, "outcome", None)
            if outcome_is_success(outcome):
                retry_result.sensitivity_downgrades = _merge_sensitivity_downgrades(
                    retry_result.sensitivity_downgrades,
                    failure.sensitivity_downgrades_on_success,
                )
                retry_result.succeeded += 1
                retry_result.succeeded_labels += (failure.setting_label,)
                if outcome_used_retry(outcome):
                    retry_result.retry_recoveries += 1
                _safe_invoke(failure.on_success, _name="failure.on_success")
                continue

            problem: WriteProblem = "failed"
            if outcome in NEVER_SENT and _writes_begun(self._settings_service) == begun:
                retry_result.attempted_labels = attempted
                problem = "not_sent"
            if outcome == WriteOutcome.UNKNOWN:
                problem = "unknown"
            retry_result.failed.append(
                _failure_with_error(
                    failure,
                    result_error_text(result),
                    is_transient=result_is_transient(result),
                    problem=problem,
                )
            )

        return retry_result

    def _make_writer(
        self,
        result: ApplyResult,
        write_state: _ApplyWriteState,
    ) -> Callable[..., bool]:
        def write(
            label: str,
            write_fn: Callable[[], object],
            *,
            on_success: Callable[[], None] | None = None,
            sensitivity_downgrades_on_success: tuple[str, ...] = (),
        ) -> bool:
            def record_failure(
                error: str, *, is_transient: bool, problem: WriteProblem = "failed"
            ) -> bool:
                result.failed.append(
                    ApplyFailure(
                        setting_label=label,
                        error=error,
                        is_transient=is_transient,
                        problem=problem,
                        retry_fn=write_fn,
                        on_success=on_success,
                        sensitivity_downgrades_on_success=(
                            sensitivity_downgrades_on_success
                        ),
                        controller_profile=write_state.controller_profile,
                    )
                )
                return False

            if write_state.abort_remaining:
                # This label was applicable to the requested snapshot, but no
                # device write was attempted after the earlier disconnect or
                # write timeout.
                # Keep it out of write-success / verification baselines and in
                # the Retry set without invoking its setter on a stale session.
                result.total_attempted += 1
                return record_failure(
                    t(write_state.abort_error_key),
                    is_transient=True,
                    problem="not_sent",
                )
            if (
                write_state.operation_is_current is not None
                and not write_state.operation_is_current()
            ):
                write_state.abort_remaining = True
                result.total_attempted += 1
                error_key = "apply.error.device_not_found"
                if _session_timed_out(self._settings_service):
                    # For example, a setter's own verification query timed out.
                    error_key = "apply.error.not_responding_not_written"
                    write_state.abort_error_key = error_key
                return record_failure(t(error_key), is_transient=True, problem="not_sent")
            result.total_attempted += 1
            attempted, begun = result.attempted_labels, _writes_begun(self._settings_service)

            def attempt_write():
                result.attempted_labels += (label,)
                return write_fn()

            try:
                outcome_result = (
                    write_state.run_operation(attempt_write)
                    if write_state.run_operation is not None
                    else attempt_write()
                )
            except Exception as exc:
                return record_failure(str(exc), is_transient=False, problem="unknown")

            outcome = getattr(outcome_result, "outcome", None)
            if outcome_is_success(outcome):
                result.sensitivity_downgrades = _merge_sensitivity_downgrades(
                    result.sensitivity_downgrades,
                    sensitivity_downgrades_on_success,
                )
                if getattr(outcome_result, "verify_inconclusive", False) is True:
                    result.unverified_writes = _merge_unverified_writes(
                        result.unverified_writes,
                        (label,),
                    )
                result.succeeded += 1
                result.succeeded_labels += (label,)
                if outcome_used_retry(outcome):
                    result.retry_recoveries += 1
                _safe_invoke(on_success, _name="on_success")
                return True
            problem: WriteProblem = "failed"
            if outcome in NEVER_SENT and _writes_begun(self._settings_service) == begun:
                result.attempted_labels = attempted
                problem = "not_sent"
            if outcome == WriteOutcome.UNKNOWN:
                problem = "unknown"
            record_failure(
                result_error_text(outcome_result),
                is_transient=result_is_transient(outcome_result),
                problem=problem,
            )
            if getattr(outcome_result, "error_code", None) in DISCONNECT_WIN32_ERRORS:
                # The service has lost proof that later setters still target
                # the controller this Apply was admitted against. Do not even
                # invoke them: a replacement device must never inherit the
                # remainder of the burst.
                write_state.abort_remaining = True
                if outcome_result.error_code == ERROR_WRITE_TIMEOUT:
                    # Nothing showed that the controller changed.
                    write_state.abort_error_key = (
                        "apply.error.not_responding_not_written"
                    )
            return False

        return write
