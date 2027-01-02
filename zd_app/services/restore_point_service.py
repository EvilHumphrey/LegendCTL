"""Restore-point capture and restore service.

Implements the apply-coordinator-interaction and fresh-read-rule flows for
restore points.

Capture flow:
    1. Try a fresh read by invoking the individual ``settings_service.get_*``
       methods (per-call None signal = read failure; this is the per-field
       success signal that the coverage map needs).
    2. If fresh read produces enough fields, build a snapshot at
       ``CaptureSource.FRESH_READ``.
    3. Otherwise log and return ``None``.

Restore flow:
    1. Create a ``before_restore`` restore point of current state.
    2. Filter the captured snapshot to writable + (optionally) selected
       fields.
    3. Apply through the injected :class:`SettingsApplyCoordinator`.
    4. Read controller back via fresh reads.
    5. Compare expected vs read-back per attempted field.
    6. Build a :class:`RestoreResult` and persist a
       :class:`RestoreAttemptRecord` onto the restore point.

The service is UI-free and takes the apply coordinator as a constructor
dependency so the restore-point UI-integration follow-up work can share one coordinator
instance with the rest of the apply pipeline.
"""

from __future__ import annotations

import logging
import secrets
import time
from dataclasses import replace
from datetime import datetime, timezone
from typing import Callable, Collection, Iterable, Mapping, Optional

from zd_app.services.restore_field_formatting import format_field_value
from zd_app.services.settings_apply_coordinator import (
    SettingsApplyCoordinator,
    snapshot_as_sent,
)
from zd_app.services.write_verification import (
    SENSITIVITY_8POINT_RIDERS as _SENSITIVITY_8POINT_RIDERS,
    apply_label_for_entry,
    shows_another_curve,
    attempted_fields_as_sent as _attempted_fields_as_sent,
    build_field_outcomes as _build_field_outcomes,
    count_write_problems,
    fresh_read,
    label_for_restore_result as _label_for,
    mismatched_collection_entries as _mismatched_collection_entries,
    readback_differs as _readback_differs,
    unverified_writes_after_final_read as _unverified_writes_after_final_restore_read,
    unwritable_slots,
)
from zd_app.services.wear_ledger import WearLedgerService
from zd_app.services.wear_ledger.models import RP_CAPTURE, RP_DELETE, RP_RESTORE
from zd_app.services.settings_service import (
    ButtonSlot,
    ControllerSnapshot,
    LightingZone,
    MacroSlot,
    SettingsService,
    profile_number,
    empty_controller_snapshot,
)
from zd_app.storage.restore_point_models import (
    KIND,
    OTHER_PROFILE_SCHEMA_VERSION,
    SCHEMA_VERSION,
    CaptureSource,
    CoverageCategory,
    CoverageState,
    DeviceIdentity,
    FieldCoverage,
    IdentityConfidence,
    PreparedRestore,
    RestoreAttemptRecord,
    RestoreFieldDelta,
    RestorePoint,
    RestorePointCoverage,
    RestorePointTrigger,
    RestorePreview,
    RestoreResult,
    SkippedFile,
    restore_point_to_dict,
)
from zd_app.storage.restore_point_store import RestorePointStore


logger = logging.getLogger(__name__)


class ControllerPresenceChangedError(RuntimeError):
    """A restore crossed the immutable controller-presence boundary.

    ``writes_may_have_occurred`` distinguishes a pre-write refusal from a
    completion that went stale after the coordinator had begun its burst.  The
    UI localizes the two outcomes; this exception deliberately carries no
    controller identity or user-facing prose.
    """

    def __init__(self, *, writes_may_have_occurred: bool) -> None:
        super().__init__("controller presence changed during restore")
        self.writes_may_have_occurred = writes_may_have_occurred


class RestorePreviewOutdatedError(RuntimeError):
    """A setting changed between the preview and the restore. Nothing was sent."""


def _presence_guard_allows(presence_guard: Callable[[], bool] | None) -> bool:
    return presence_guard is None or presence_guard()


def _require_restore_presence(
    presence_guard: Callable[[], bool] | None,
    *,
    writes_may_have_occurred: bool,
) -> None:
    if not _presence_guard_allows(presence_guard):
        raise ControllerPresenceChangedError(
            writes_may_have_occurred=writes_may_have_occurred
        )


_BEFORE_RESTORE_TITLE_MAX_CHARS = 256


# Static field classification (per the "Field category model" rule). Restore
# eligibility uses ``writable`` — ``motion_settings`` is captured for record
# but never restored because the wrapper has no supported write path
# (documented at ``ControllerSnapshot.motion_settings``).
_SCALAR_FIELDS: tuple[tuple[str, CoverageCategory, bool], ...] = (
    ("polling_rate", CoverageCategory.DEVICE, True),
    ("step_size", CoverageCategory.DEVICE, True),
    # Rumble strength is presentation, so
    # vibration sits in COSMETIC matching the Safe-Import buckets. This is
    # what groups its rows in a restore point under Cosmetic.
    ("vibration", CoverageCategory.COSMETIC, True),
    ("deadzones", CoverageCategory.FEEL, True),
    ("axis_inversion_left", CoverageCategory.FEEL, True),
    ("axis_inversion_right", CoverageCategory.FEEL, True),
    ("sensitivity_left", CoverageCategory.FEEL, True),
    ("sensitivity_right", CoverageCategory.FEEL, True),
    ("trigger_left", CoverageCategory.FEEL, True),
    ("trigger_right", CoverageCategory.FEEL, True),
    ("motion_settings", CoverageCategory.UNSUPPORTED, False),
)

_COLLECTION_FIELDS: tuple[tuple[str, CoverageCategory, bool, int], ...] = (
    # name, category, writable, expected_size
    ("button_bindings", CoverageCategory.LAYOUT, True, len(ButtonSlot)),
    ("back_paddle_bindings", CoverageCategory.LAYOUT, True, len(MacroSlot)),
    ("lighting_zones", CoverageCategory.COSMETIC, True, len(LightingZone)),
)

# Persisted coverage describes what capture observed; it is not authorization
# to dispatch a write.  Keep restore eligibility rooted in this code-owned
# policy so a locally modified restore-point JSON cannot promote a read-only
# field (notably ``motion_settings``) into the apply/verification pipeline.
_STATIC_WRITABLE_FIELDS: frozenset[str] = frozenset(
    name for name, _category, writable in _SCALAR_FIELDS if writable
) | frozenset(
    name for name, _category, writable, _expected in _COLLECTION_FIELDS if writable
)

def _utc_now_iso() -> str:
    """ISO-8601 UTC timestamp with ``Z`` suffix to match the documented JSON shape."""

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _generate_id(now: Optional[datetime] = None) -> str:
    """Compute a restore-point id: ``rp_YYYYMMDD_HHMMSS_<6char>``.

    The 6-char tail is a cryptographically random hex string so two captures
    that land in the same second don't collide on filename.
    """

    moment = now if now is not None else datetime.now(timezone.utc)
    stamp = moment.strftime("%Y%m%d_%H%M%S")
    return f"rp_{stamp}_{secrets.token_hex(3)}"


class RestorePointService:
    """Owns the fresh-read rule for captures and the apply+verify flow for
    restores. UI-free — callers in the restore-point UI wire the buttons.
    """

    def __init__(
        self,
        *,
        store: RestorePointStore,
        settings_service: SettingsService,
        apply_coordinator: SettingsApplyCoordinator,
        app_version: str,
        app_build_commit: Optional[str] = None,
        clock: Callable[[], float] = time.monotonic,
        utc_now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        id_factory: Callable[[datetime], str] = _generate_id,
        wear_ledger: Optional[WearLedgerService] = None,
        prune_on_capture: bool = True,
        batch_read_budget_s: float = 8.0,
        post_apply_read_settle_s: float = 0.25,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._store = store
        self._settings_service = settings_service
        self._apply_coordinator = apply_coordinator
        self._app_version = app_version
        self._app_build_commit = app_build_commit
        self._clock = clock
        self._utc_now = utc_now
        self._id_factory = id_factory
        self._wear_ledger = wear_ledger
        # Retention: capture() runs store.prune() with the store's default
        # caps after every successful save (prune() otherwise has no callers,
        # so the vault would grow unbounded). Tests / bulk flows can opt out.
        self._prune_on_capture = prune_on_capture
        # Wall-clock cap for one _do_fresh_read batch — same rationale as
        # SettingsService.get_all_settings (a misbehaving device burns the
        # full per-read timeout on every getter). Skipped fields are recorded
        # in read_errors (see _BATCH_BUDGET_SKIP_ERROR) so coverage and the
        # the app see them as unreadable, not absent.
        # 0 or negative disables the budget.
        self._batch_read_budget_s = batch_read_budget_s
        # Settle between restore()'s apply burst and its verify fresh-read.
        # The firmware wants a quiet interval after write bursts before it
        # answers feature-report reads again (see the per-field trailer
        # rationale in SettingsApplyCoordinator); without it the first verify
        # read can hit a transient HID timeout (observed on hardware
        # 2026-06-10) and pollute the result with a spurious
        # could-not-verify. 0 or negative disables. ``sleep`` is injectable
        # for tests, mirroring SettingsService's seam.
        self._post_apply_read_settle_s = post_apply_read_settle_s
        self._sleep = sleep
        # Construction-identity logging while we investigate the load-by-id
        # bug behind the "service unavailable" / "not found" wrapper
        # symptom. Correlates with RestorePointStore's construction log
        # and the _safe_load identity print in the screen module.
        logger.debug(
            "RestorePointService ready: base_dir=%s",
            getattr(self._store, "base_dir", None),
        )

    # -- read-only -----------------------------------------------------------

    def list_with_skipped(self) -> tuple[list[RestorePoint], list[SkippedFile]]:
        """Pass-through to :meth:`RestorePointStore.list`."""

        return self._store.list()

    def read_current_state_with_provenance(
        self,
    ) -> tuple[ControllerSnapshot, dict[str, object], dict[str, str]]:
        """Public wrapper over :meth:`_do_fresh_read` for non-capture callers.

        Who shows it needs the ``(snapshot, read_success,
        read_errors)`` triple — not just the snapshot — so it can honestly
        distinguish a field that was *unreadable* (HID timeout / error) from one
        that is *legitimately absent*. ``_do_fresh_read`` already produces the
        triple; this is a no-behavior-change passthrough so the screen does not
        reach into a private method.
        """

        return self._do_fresh_read()

    # -- delete --------------------------------------------------------------

    def delete(self, rp_id: str) -> bool:
        """Pass-through to :meth:`RestorePointStore.delete`.

        Returns True when a stored restore point with this id was removed.
        On success, appends an ``rp_delete`` wear-ledger event (when a
        ledger is wired) so the maintenance log keeps a record of the vault
        edit. The title is resolved before the unlink purely for the ledger
        summary; a missing or corrupt file falls back to the raw id.
        """

        title: Optional[str] = None
        try:
            title = self._store.load(rp_id).title
        except Exception:  # noqa: BLE001 - summary falls back to the id
            title = None
        deleted = self._store.delete(rp_id)
        if deleted and self._wear_ledger is not None:
            self._wear_ledger.append(
                RP_DELETE,
                summary=f"Deleted restore point: {title or rp_id}",
                details={"rp_id": rp_id, "title": title},
            )
        return deleted

    # -- capture -------------------------------------------------------------

    def capture(
        self,
        trigger: RestorePointTrigger,
        *,
        title: Optional[str] = None,
        device_identity: Optional[DeviceIdentity] = None,
        presence_guard: Callable[[], bool] | None = None,
        reuse_identical: bool = False,
        keep: Iterable[str] = (),
    ) -> Optional[RestorePoint]:
        """Capture a restore point. Returns ``None`` if no usable snapshot.

        Making room for the new one never removes the ids in ``keep``.

        With ``reuse_identical``, a launch copy that already holds exactly the
        same settings is returned instead of saving another.

        Tries a fresh-read first (calls each public ``settings_service.get_*``
        method and tracks per-field success). If the fresh read returns
        anything at all, the restore point uses
        :attr:`CaptureSource.FRESH_READ` even when some fields fail (the
        coverage map honestly reflects which fields didn't read). If nothing
        was read, logs + returns None: an older read isn't a copy of now.

        When ``prune_on_capture`` is enabled (default), store retention
        pruning runs after the save + wear-ledger append; a prune failure is
        logged and never fails the capture.
        """

        snapshot, read_success, _read_errors = self._do_fresh_read()
        # A capture may be initiated for controller A and finish after the
        # presence monitor has observed B.  Never persist that read as a
        # checkpoint: restore points are later write inputs, so merely
        # discarding the UI result is not enough.
        if not _presence_guard_allows(presence_guard):
            logger.info(
                "restore-point capture discarded after controller transition "
                "(trigger=%s)",
                trigger.type,
            )
            return None
        capture_source = CaptureSource.FRESH_READ
        read_success = _restorable_reads(snapshot, read_success)
        if not _any_restorable(read_success):
            logger.warning(
                "restore-point capture: the read returned nothing (trigger=%s)",
                trigger.type,
            )
            return None

        moment = self._utc_now()
        rp_id = self._id_factory(moment)
        rp_title = title if title else _default_title(trigger, moment)
        coverage = _build_coverage(snapshot, read_success, capture_source)
        controller_profile = profile_number(self._settings_service)
        rp = RestorePoint(
            schema_version=(
                SCHEMA_VERSION if controller_profile == 1 else OTHER_PROFILE_SCHEMA_VERSION
            ),
            kind=KIND,
            id=rp_id,
            created_at=_iso_from_datetime(moment),
            app_version=self._app_version,
            app_build_commit=self._app_build_commit,
            title=rp_title,
            trigger=trigger,
            device_identity=device_identity or _unknown_device_identity(),
            snapshot=snapshot,
            coverage=coverage,
            last_restore_attempt=None,
            controller_profile=controller_profile,
        )
        existing = self._find_identical(rp) if reuse_identical else None
        # Final commit guard: reads and object construction above are harmless;
        # the durable restore input begins here.
        if not _presence_guard_allows(presence_guard):
            logger.info(
                "restore-point capture refused at commit after controller "
                "transition (trigger=%s)",
                trigger.type,
            )
            return None
        if existing is not None:
            return existing
        self._store.save(rp)
        if self._wear_ledger is not None:
            self._wear_ledger.append(
                RP_CAPTURE,
                summary=f"Captured restore point: {rp_title}",
                details={
                    "rp_id": rp.id,
                    "title": rp_title,
                    "trigger_type": trigger.type,
                    "capture_source": coverage.capture_source.value,
                    "captured_supported_count": coverage.captured_supported_count,
                    "total_supported_count": coverage.total_supported_count,
                },
            )
        if self._prune_on_capture:
            # Retention runs at capture level (not store.save) so every hook
            # path + restore's internal before_restore capture share one
            # enforcement point. Explicitly keep the returned checkpoint: if
            # manual points fill the count cap, or protected baselines fill
            # the disk cap, even the newest auto point is a prune candidate.
            # Callers use this object to admit their dependent write operation.
            # A prune failure must never fail or roll back this saved capture.
            try:
                pruned = self._store.prune(protect={rp.id, *keep})
            except Exception:  # noqa: BLE001
                logger.warning(
                    "restore-point retention prune failed after capture %s",
                    rp.id,
                    exc_info=True,
                )
            else:
                if pruned:
                    logger.info(
                        "restore-point retention pruned %d restore point(s): %s",
                        len(pruned),
                        ", ".join(pruned),
                    )
        return rp

    def _find_identical(self, rp: RestorePoint) -> Optional[RestorePoint]:
        """The device's oldest or newest launch copy, if it matches exactly.

        Cleanup never removes those two, so the match stays available. Only
        points from this app version count, so how the settings are stored and
        interpreted is the same too.
        """

        wanted = _comparable_content(rp)
        try:
            saved, skipped = self._store.list()
        except OSError:
            logger.warning("could not look for an identical restore point", exc_info=True)
            return None
        if skipped:
            # One it can't read might be the newest, or share the match's id.
            return None
        launches = sorted(
            (
                other
                for other in saved
                if other.trigger.type == "first_readable_connect"
                and other.device_identity.product_string
                == rp.device_identity.product_string
                and other.controller_profile == rp.controller_profile
            ),
            key=lambda other: other.created_at,
        )
        ids = [other.id for other in saved]
        for other in (launches[-1:] + launches[:1]):
            # Restoring looks a point up by id, so a shared one may be another file.
            if ids.count(other.id) == 1 and _comparable_content(other) == wanted:
                return other
        return None

    def _do_fresh_read(
        self,
    ) -> tuple[ControllerSnapshot, dict[str, object], dict[str, str]]:
        """Delegate the shared fresh-read implementation with Restore's seam."""

        return fresh_read(
            self._settings_service,
            batch_read_budget_s=self._batch_read_budget_s,
            clock=self._clock,
            log=logger,
            log_prefix="restore-point",
        )

    # -- restore -------------------------------------------------------------

    def restore(
        self,
        prepared: PreparedRestore,
        *,
        acknowledge_identity_unknown: bool = False,
        presence_guard: Callable[[], bool] | None = None,
    ) -> RestoreResult:
        """Apply the exact content previously prepared for confirmation.

        Flow per the "Apply coordinator interaction" design:

        1. Save a ``before_restore`` restore point of current state. If it has
           another value than the preview showed, stop there with
           :class:`RestorePreviewOutdatedError`.
        2. Filter the captured snapshot to writable + (not-excluded) fields
           that the original capture actually recorded.
        3. Apply via the injected :class:`SettingsApplyCoordinator`.
        4. Read controller back with fresh reads (the same per-field success
           pass used in :meth:`capture`).
        5. Compare expected vs read-back per attempted field.
        6. Persist a content-bound :class:`RestoreAttemptRecord` sidecar.

        ``prepared`` owns the canonical serialized restore point used for the
        preview.  The service deliberately does not accept a restore-point id:
        reloading an id here would reopen a confirmation-to-write race.

        Every supported restore format lacks trustworthy per-unit identity.
        ``acknowledge_identity_unknown`` must be literal ``True`` before any
        capture, device read, or write. It acknowledges intent to apply to the
        connected compatible controller; it does not establish unit identity.

        Returns a :class:`RestoreResult` describing the outcome.
        """

        if not isinstance(prepared, PreparedRestore):
            raise TypeError("restore() requires a PreparedRestore")
        if acknowledge_identity_unknown is not True:
            raise PermissionError("unknown controller identity requires explicit acknowledgement")
        _require_restore_presence(presence_guard, writes_may_have_occurred=False)
        if not self.prepared_session_is_current(prepared):
            raise ControllerPresenceChangedError(writes_may_have_occurred=False)

        def session_guard() -> bool:
            return (
                _presence_guard_allows(presence_guard)
                and self.prepared_session_is_current(prepared)
            )

        return self._run_in_prepared_session(
            prepared,
            lambda: self._restore_in_session(prepared, presence_guard=session_guard),
        )

    def _restore_in_session(
        self,
        prepared: PreparedRestore,
        *,
        presence_guard: Callable[[], bool],
    ) -> RestoreResult:
        _require_restore_presence(presence_guard, writes_may_have_occurred=False)
        target_rp = prepared.materialize()
        excluded = set(prepared.excluded_fields)
        filtered, attempted_fields = _filter_snapshot_for_restore(
            target_rp.snapshot,
            target_rp.coverage,
            excluded,
        )
        # The confirmation said these would be left alone. That holds even if the
        # check right before the writes can't read them.
        promised = tuple(prepared.preview.kept_bindings)
        if promised:
            filtered = replace(
                filtered,
                button_bindings={
                    slot: mapping
                    for slot, mapping in (filtered.button_bindings or {}).items()
                    if slot.name not in promised
                },
            )

        # 1. before_restore safety snapshot.
        # Historical titles can fill most of a valid source record. Copying one
        # twice into generated metadata must not make the new checkpoint exceed
        # the store's read ceiling. Preserve the original record and short titles.
        title_fragment = target_rp.title
        if len(title_fragment) > _BEFORE_RESTORE_TITLE_MAX_CHARS:
            title_fragment = (
                title_fragment[:_BEFORE_RESTORE_TITLE_MAX_CHARS - 1] + "\u2026"
            )
        before_trigger = RestorePointTrigger(
            type="before_restore",
            source_label="Before restore",
            reason=f"Created automatically before restoring '{title_fragment}'",
        )
        before_rp = self.capture(
            before_trigger,
            title=f"Before restoring {title_fragment}",
            # This service reads settings, not current device metadata. The
            # target's historical identity cannot describe this fresh capture
            # after a firmware change or an intentional cross-device restore.
            device_identity=_unknown_device_identity(),
            presence_guard=presence_guard,
            keep=(target_rp.id,),
        )
        before_id = before_rp.id if before_rp is not None else None
        if before_rp is not None and not _shows_what_is_there(
            prepared.preview,
            _build_restore_preview(
                target_rp, before_rp.snapshot, {}, excluded_fields=excluded
            ),
        ):
            raise RestorePreviewOutdatedError("a setting changed since the preview")
        shown = {delta.field_name: delta.current_value for delta in prepared.preview.fields}

        def macro_not_shown(slot, binding) -> bool:
            # The preview couldn't read it, so nobody was told there's a macro, keyboard
            # key or combo.
            if isinstance(slot, MacroSlot):
                return (
                    binding.macro is not None
                    and shown.get(f"back_paddle_bindings[{slot.name}]") is None
                )
            return not binding.is_plain and shown.get(f"button_bindings[{slot.name}]") is None

        before = before_rp.snapshot if before_rp is not None else empty_controller_snapshot()
        # Front buttons whose combo or key was shown, and can be put back.
        replacing = [
            slot for slot, mapping in (before.button_bindings or {}).items()
            if slot in (filtered.button_bindings or {})
            and mapping.is_writable and not mapping.is_plain
        ]
        writing = filtered.back_paddle_bindings or {}
        if any(
            macro_not_shown(slot, held[slot])
            for held, slots in (
                (before.back_paddle_bindings or {}, writing),
                (before.button_bindings or {}, replacing),
            )
            for slot in slots
            if slot in held
        ):
            raise RestorePreviewOutdatedError("there's a macro the preview didn't show")

        _require_restore_presence(
            presence_guard,
            writes_may_have_occurred=False,
        )

        if before_rp is None:
            # Flaky-controller case: capture() returned None (live read failed,
            # no fresh cached snapshot), so this restore will overwrite the
            # controller with NO recoverable before-snapshot. Surface it BEFORE
            # the apply (it was previously only visible post-apply). We do NOT
            # abort — restore proceeding is by design — but the caller/UI can
            # warn: the returned RestoreResult's before_restore_point_id is None,
            # the machine-readable "no rollback point" signal it already keys on.
            logger.warning(
                "restore: before-restore safety snapshot could not be captured "
                "for restore of '%s'; proceeding WITHOUT a rollback point (no "
                "recoverable pre-restore controller state).",
                target_rp.title,
            )

        # 3. Apply through the coordinator.
        _require_restore_presence(
            presence_guard,
            writes_may_have_occurred=False,
        )
        # Before it sends anything, the coordinator reads the buttons once more. It
        # leaves one alone that has another macro, key or combo by then.
        agreed = {
            slot.name: held[slot]
            for held, slots in (
                (before.back_paddle_bindings or {}, writing),
                (before.button_bindings or {}, replacing),
            )
            for slot in slots
            if slot in held
        }

        def button_read(slot, mapping) -> None:
            field = "back_paddle_bindings" if isinstance(slot, MacroSlot) else "button_bindings"
            name = f"{field}[{slot.name}]"
            saved = (getattr(before_rp.snapshot, field) or {}) if before_rp is not None else {}
            known = format_field_value(name, saved[slot]) if slot in saved else shown.get(name)
            if macro_not_shown(slot, mapping) or known not in (
                None, format_field_value(name, mapping)
            ):
                raise RestorePreviewOutdatedError("a button changed since the preview")
            if isinstance(slot, MacroSlot):
                # Nothing could be read right before this, but it's what the preview showed.
                agreed.setdefault(slot.name, mapping)

        apply_result = self._apply_coordinator.apply_snapshot(
            filtered, on_binding_read=button_read,
            replacing=agreed,
        )
        # Not if every button was left alone, or nothing could be sent.
        may_have_written = apply_result.nothing_sent is not True
        _require_restore_presence(
            presence_guard,
            writes_may_have_occurred=may_have_written,
        )

        # Quiet interval between the apply burst and the verify read — see
        # the ``post_apply_read_settle_s`` constructor comment.
        if self._post_apply_read_settle_s > 0:
            self._sleep(self._post_apply_read_settle_s)

        # 4. Read controller back via fresh reads.
        _require_restore_presence(
            presence_guard,
            writes_may_have_occurred=may_have_written,
        )
        readback, read_success, read_errors = self._do_fresh_read()
        _require_restore_presence(
            presence_guard,
            writes_may_have_occurred=may_have_written,
        )

        # 5. Build per-field outcomes. An unconfirmed capability may have
        # substituted a 3-point host write for an 8-point rider, so compare the
        # snapshot and field names the coordinator actually sent, not the
        # captured intent.
        verified_snapshot = snapshot_as_sent(filtered, apply_result)
        verified_fields = _attempted_fields_as_sent(
            attempted_fields, verified_snapshot
        )
        field_outcomes = _build_field_outcomes(
            verified_fields,
            verified_snapshot,
            readback,
            apply_result,
            read_errors,
        )
        unverified_writes = _unverified_writes_after_final_restore_read(
            getattr(apply_result, "unverified_writes", ()),
            field_outcomes,
            verified_snapshot,
        )

        wrote_succeeded = sum(1 for f in field_outcomes if f.write_succeeded)
        problems = count_write_problems(field_outcomes)
        verified_matched = sum(1 for f in field_outcomes if f.verify_matched is True)
        # A write-failed field was not written by this Restore, so an absent
        # read-back must not inflate the "written but could not verify" count.
        # Its write failure is already the honest outcome.
        could_not_verify = sum(
            1
            for f in field_outcomes
            if f.write_succeeded and f.verify_matched is None
        )
        mismatched = sum(1 for f in field_outcomes if f.verify_matched is False)
        label = _label_for(
            attempted=len(field_outcomes),
            write_failed=sum(problems.values()),
            mismatched=mismatched,
            could_not_verify=could_not_verify,
        )

        kept_bindings = promised + tuple(
            name for name in apply_result.kept_bindings if name not in promised
        )
        completed_at = _iso_from_datetime(self._utc_now())
        result = RestoreResult(
            label=label,
            attempted=len(field_outcomes),
            wrote_succeeded=wrote_succeeded,
            **problems,
            verified_matched=verified_matched,
            could_not_verify=could_not_verify,
            mismatched=mismatched,
            fields=tuple(field_outcomes),
            before_restore_point_id=before_id,
            completed_at=completed_at,
            sensitivity_downgrades=apply_result.sensitivity_downgrades,
            unverified_writes=unverified_writes,
            kept_bindings=kept_bindings,
            left_out_curves=apply_result.left_out_curves,
            missing_before=(
                _not_in(
                    before_rp.snapshot,
                    [f.field_name for f in field_outcomes if f.write_problem != "not_sent"],
                    verified_snapshot,
                    {f.setting_label for f in apply_result.failed if f.problem == "not_sent"},
                )
                if before_rp is not None
                else ()
            ),
            nothing_sent=not may_have_written,
            readback_snapshot=(readback if any_read_succeeded(read_success) else None),
            controller_profile=target_rp.controller_profile,
        )

        # 6. Persist RestoreAttemptRecord onto the restore point.
        record = RestoreAttemptRecord(
            attempted_at=completed_at,
            label=label,
            attempted=len(field_outcomes),
            wrote_succeeded=wrote_succeeded,
            **problems,
            verified_matched=verified_matched,
            could_not_verify=could_not_verify,
            mismatched=mismatched,
        )
        # Presence loss still takes the public recovery path. Bookkeeping after
        # a committed write is best effort and never rewrites source content.
        _require_restore_presence(presence_guard, writes_may_have_occurred=may_have_written)
        if result.nothing_written:
            return result  # Nothing reached the controller, so there's no restore to record.
        try:
            self._store.record_restore_attempt(target_rp, record)
        except Exception:  # noqa: BLE001 - preserve the committed result/rollback
            logger.exception(
                "restore: attempt bookkeeping failed after apply (rp_id=%s)",
                target_rp.id,
            )
        if self._wear_ledger is not None:
            _require_restore_presence(
                presence_guard,
                writes_may_have_occurred=may_have_written,
            )
            self._wear_ledger.append(
                RP_RESTORE,
                summary=f"Restored '{target_rp.title}' ({label.value})",
                details={
                    "rp_id": target_rp.id,
                    "title": target_rp.title,
                    "result_label": label.value,
                    "attempted": len(field_outcomes),
                    "wrote_succeeded": wrote_succeeded,
                    **problems,
                    "verified_matched": verified_matched,
                    "could_not_verify": could_not_verify,
                    "mismatched": mismatched,
                    "before_restore_point_id": before_id,
                },
            )
        return result

    def prepared_session_is_current(self, prepared: PreparedRestore) -> bool:
        """Check endpoint-session continuity, never historical physical identity."""

        current = getattr(type(self._settings_service), "session_admission_is_current", None)
        if not callable(current):
            return True  # Non-device test services expose no admission capability.
        return (
            prepared.session_admission is not None
            and current(self._settings_service, prepared.session_admission)
        )

    def prepared_session_matches_cached(self, prepared: PreparedRestore) -> bool:
        """Cheap display invalidation only; restore authorizes with a fresh check."""

        current = getattr(type(self._settings_service), "session_admission_matches_cached", None)
        if callable(current):
            return prepared.session_admission is not None and current(
                self._settings_service, prepared.session_admission
            )
        return not callable(getattr(type(self._settings_service), "session_admission_is_current", None))

    def _run_in_prepared_session(self, prepared: PreparedRestore, callback):
        runner = getattr(type(self._settings_service), "run_session_operation", None)
        current = getattr(type(self._settings_service), "session_admission_is_current", None)
        if not callable(current):
            return callback()
        if not callable(runner) or not self.prepared_session_is_current(prepared):
            raise ControllerPresenceChangedError(writes_may_have_occurred=False)
        return runner(self._settings_service, prepared.session_admission, callback)

    # -- pre-restore preview -------------------------------------------------

    def prepare_restore(
        self,
        rp_id: str,
        *,
        excluded_fields: Optional[Iterable[str]] = None,
    ) -> PreparedRestore:
        """Freeze one restore point together with the preview shown for it.

        The store is loaded exactly once.  Later source-file rewrites cannot
        change the canonical payload held by the returned object.
        """

        admission = None
        admit = getattr(type(self._settings_service), "admit_read_batch", None)
        current = getattr(type(self._settings_service), "session_admission_is_current", None)
        runner = getattr(type(self._settings_service), "run_session_operation", None)
        if callable(current):
            if not callable(admit) or not callable(runner):
                raise ControllerPresenceChangedError(writes_may_have_occurred=False)
            admission = admit(self._settings_service)
            if admission is None or not current(self._settings_service, admission):
                raise ControllerPresenceChangedError(writes_may_have_occurred=False)

        def prepare():
            return self._prepare_restore_in_session(rp_id, excluded_fields, admission)

        return runner(self._settings_service, admission, prepare) if callable(current) else prepare()

    def _prepare_restore_in_session(self, rp_id, excluded_fields, admission) -> PreparedRestore:
        excluded = set(excluded_fields or ())
        target_rp = self._store.load(rp_id)
        if target_rp.controller_profile != profile_number(self._settings_service):
            # What's there now would be another profile's, and so would the restore.
            raise ValueError(f"restore point is from profile {target_rp.controller_profile}")
        current_snapshot, _read_success, read_errors = self._do_fresh_read()
        preview = _build_restore_preview(
            target_rp,
            current_snapshot,
            read_errors,
            excluded_fields=excluded,
        )
        prepared = PreparedRestore.from_restore_point(
            target_rp,
            preview=preview,
            excluded_fields=tuple(excluded),
            session_admission=admission,
        )
        if not self.prepared_session_is_current(prepared):
            raise ControllerPresenceChangedError(writes_may_have_occurred=False)
        return prepared

    def compute_restore_preview(self, rp_id: str) -> RestorePreview:
        """Compute a pre-restore preview comparing the captured RP snapshot
        to the live controller state.

        Reads the live controller via the same :meth:`_do_fresh_read`
        machinery used by :meth:`capture` and :meth:`restore`, then walks
        the same writable-and-captured field set :func:`_filter_snapshot_for_restore`
        identifies for the restore.

        On a per-field read failure (HID timeout, exception, or a clean
        ``None`` return), the impacted entry's ``current_value`` is ``None``
        and ``note`` carries the short exception text (mirroring the
        :class:`RestoreFieldOutcome.verify_note` pattern). The preview NEVER
        raises — read failures are reflected in field-level notes, not
        propagated to the caller. Symmetric with the result-page UX in
        :func:`zd_app.ui.screens.restore_points._build_result`.
        """

        return self.prepare_restore(rp_id).preview


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def any_read_succeeded(read_success: Mapping[str, object]) -> bool:
    for value in read_success.values():
        if isinstance(value, bool):
            if value:
                return True
        elif isinstance(value, set):
            if value:
                return True
    return False


def _any_restorable(read_success: Mapping[str, object]) -> bool:
    """Whether a restore point of these reads could put anything back."""

    return any_read_succeeded(
        {k: v for k, v in read_success.items() if k in _STATIC_WRITABLE_FIELDS}
    )


def _restorable_reads(
    snapshot: ControllerSnapshot, read_success: Mapping[str, object]
) -> dict[str, object]:
    """``read_success`` for what can be put back.

    Buttons this app can't write back were read, but the saved file leaves them
    out. And a stick's curve can be put back if only the 8-point one was read.
    """

    reads = dict(read_success)
    for rider, host in _SENSITIVITY_8POINT_RIDERS:
        if getattr(snapshot, rider, None) is not None:
            reads[host] = True
    slots = reads.get("button_bindings")
    if isinstance(slots, set):
        reads["button_bindings"] = {
            slot for slot in slots if slot.name not in unwritable_slots(snapshot)
        }
    return reads


def _comparable_content(rp: RestorePoint) -> dict[str, object]:
    payload = restore_point_to_dict(rp)
    return {
        key: payload[key]
        for key in ("app_version", "app_build_commit", "device_identity", "snapshot", "coverage")
    }


def _build_coverage(
    snapshot: ControllerSnapshot,
    read_success: Mapping[str, object],
    capture_source: CaptureSource,
) -> RestorePointCoverage:
    fields: dict[str, FieldCoverage] = {}
    for name, category, writable in _SCALAR_FIELDS:
        captured = bool(read_success.get(name, False))
        if category == CoverageCategory.UNSUPPORTED:
            state = CoverageState.CAPTURED if captured else CoverageState.UNSUPPORTED
            note = (
                "Captured for record only; no supported write path in this app."
                if captured
                else "No supported write path in this app."
            )
        else:
            state = CoverageState.CAPTURED if captured else CoverageState.NOT_CAPTURED
            note = None
        fields[name] = FieldCoverage(
            state=state,
            readable=captured,
            writable=writable,
            category=category,
            note=note,
        )

    for name, category, writable, expected in _COLLECTION_FIELDS:
        captured_keys = read_success.get(name, set())
        if not isinstance(captured_keys, set):
            captured_keys = set()
        captured_count = len(captured_keys)
        if captured_count == 0:
            state = CoverageState.NOT_CAPTURED
            note = None
        elif captured_count < expected:
            state = CoverageState.PARTIAL
            note = (
                f"Captured {captured_count} of {expected} supported entries."
            )
        else:
            state = CoverageState.CAPTURED
            note = None
        fields[name] = FieldCoverage(
            state=state,
            readable=(captured_count > 0),
            writable=writable,
            category=category,
            note=note,
        )

    total_supported = sum(
        1 for coverage in fields.values()
        if coverage.category not in (CoverageCategory.UNSUPPORTED, CoverageCategory.METADATA)
    )
    captured_supported = sum(
        1 for coverage in fields.values()
        if coverage.category not in (CoverageCategory.UNSUPPORTED, CoverageCategory.METADATA)
        and coverage.state in (CoverageState.CAPTURED, CoverageState.PARTIAL)
    )
    return RestorePointCoverage(
        captured_supported_count=captured_supported,
        total_supported_count=total_supported,
        fields=fields,
        capture_source=capture_source,
    )


def _filter_snapshot_for_restore(
    snapshot: ControllerSnapshot,
    coverage: RestorePointCoverage,
    excluded: set[str],
) -> tuple[ControllerSnapshot, list[str]]:
    """Drop fields that aren't writable, weren't captured, or are excluded.

    Returns the filtered snapshot and the list of attempted field names so
    the verification pass knows which fields to compare.
    """

    def _keep(name: str) -> bool:
        if name in excluded:
            return False
        if name not in _STATIC_WRITABLE_FIELDS:
            return False
        field_coverage = coverage.fields.get(name)
        if field_coverage is None:
            return False
        return field_coverage.state in (CoverageState.CAPTURED, CoverageState.PARTIAL)

    attempted: list[str] = []
    kwargs: dict[str, object] = {
        "polling_rate": None,
        "vibration": None,
        "deadzones": None,
        "axis_inversion_left": None,
        "axis_inversion_right": None,
        "sensitivity_left": None,
        "sensitivity_right": None,
        "sensitivity_left_8point": None,
        "sensitivity_right_8point": None,
        "trigger_left": None,
        "trigger_right": None,
        "button_bindings": {},
        "lighting_zones": {},
        "motion_settings": None,
        "back_paddle_bindings": {},
        "step_size": None,
    }
    for name, _, _ in _SCALAR_FIELDS:
        if not _keep(name):
            continue
        value = getattr(snapshot, name)
        if value is None:
            continue
        kwargs[name] = value
        attempted.append(name)
    for name, _, _, _ in _COLLECTION_FIELDS:
        if not _keep(name):
            continue
        value = getattr(snapshot, name) or {}
        if not value:
            continue
        kwargs[name] = value
        attempted.append(name)

    # 8-point sensitivity riders (see _SENSITIVITY_8POINT_RIDERS). A rider is
    # carried and initially verified when the capture recorded an 8-point curve for
    # that stick and its host isn't excluded. A capture can have missed the 3-point
    # one; then there is just no fallback. When it applies,
    # the rider REPLACES the host in ``attempted`` so the verify pass compares
    # the 0x86 read-back the coordinator normally writes; a later recorded
    # downgrade converts the verification target back to the host. The host's
    # 3-point value already sits in ``kwargs`` as the coordinator's per-stick
    # fallback. Honoring the rider name in ``excluded`` lets a caller force the
    # 3-point path for a stick.
    for rider_name, host_name in _SENSITIVITY_8POINT_RIDERS:
        if rider_name in excluded or host_name in excluded:
            continue
        rider_value = getattr(snapshot, rider_name)
        if rider_value is None:
            continue
        kwargs[rider_name] = rider_value
        if host_name in attempted:
            attempted[attempted.index(host_name)] = rider_name
        else:
            attempted.append(rider_name)

    filtered = ControllerSnapshot(**kwargs)  # type: ignore[arg-type]
    return filtered, attempted


def _not_in(
    saved: ControllerSnapshot,
    names: Iterable[str],
    sent: ControllerSnapshot,
    not_sent: Collection[str] = (),
) -> tuple[str, ...]:
    """Which of the fields that were sent ``saved`` can't put back.

    ``not_sent`` has the labels of the buttons and zones that never went out.
    """

    collections = {name for name, *_ in _COLLECTION_FIELDS}
    missing: list[str] = []
    for name in names:
        if name in collections:
            held = getattr(saved, name) or {}
            missing += [
                f"{name}[{key.name}]"
                for key in getattr(sent, name)
                if key not in held and apply_label_for_entry(name, key) not in not_sent
            ]
            continue
        stick = name.removesuffix("_8point")
        if getattr(saved, stick) is None and getattr(saved, f"{stick}_8point", None) is None:
            missing.append(name)
    return tuple(missing)


def restorable_field_names(rp: RestorePoint) -> tuple[str, ...]:
    """Expose the code-owned write plan for the detail screen's disclosure."""
    _snapshot, names = _filter_snapshot_for_restore(rp.snapshot, rp.coverage, set())
    return tuple(names)


def verify_applied_snapshot(
    applied: ControllerSnapshot,
    readback: ControllerSnapshot,
) -> tuple[list[str], list[str]]:
    """Compare a just-applied snapshot against a post-apply device read-back.

    The reusable honest-measurement core for "verified" claims outside
    ``restore()``: WriteFile success does NOT mean the firmware committed (the
    in-burst rejection family documented in
    :mod:`zd_app.services.settings_apply_coordinator`), so a caller that
    applied ``applied`` and re-read the device as ``readback`` calls this to
    learn which written fields actually took.

    Walks exactly the fields the apply pipeline would have written: writable
    :data:`_SCALAR_FIELDS` with a non-``None`` applied value plus non-empty
    :data:`_COLLECTION_FIELDS` entries. ``motion_settings`` is not writable
    and is never compared. 8-point riders dispatch like the coordinator: a
    stick whose ``applied`` carries a ``sensitivity_*_8point`` curve was
    written via cat 0x86, so the rider is compared and the 3-point host
    compare for that stick is skipped (mirrors the attempted-set substitution
    in :func:`_filter_snapshot_for_restore`).

    Returns ``(mismatched_fields, unverifiable_fields)``:

    * mismatched — the device read back a value that differs from what was
      applied;
    * unverifiable — no honest read-back exists: a scalar (or rider), slot or
      zone read back nothing.

    Both lists empty == every written field was positively confirmed.
    """

    mismatched: list[str] = []
    unverifiable: list[str] = []

    # Sticks written via cat 0x86 this apply: rider present in ``applied``.
    riders_by_host = {
        host_name: rider_name
        for rider_name, host_name in _SENSITIVITY_8POINT_RIDERS
        if getattr(applied, rider_name) is not None
    }

    def _compare_scalar(name: str) -> None:
        read_value = getattr(readback, name, None)
        if read_value is None:
            unverifiable.append(name)
        elif _readback_differs(name, getattr(applied, name), read_value):
            mismatched.append(name)
        elif shows_another_curve(name, readback):
            unverifiable.append(name)

    for name, _category, writable in _SCALAR_FIELDS:
        if not writable:
            continue  # motion_settings: captured for record, never written
        rider_name = riders_by_host.get(name)
        if rider_name is not None:
            _compare_scalar(rider_name)
        elif getattr(applied, name) is not None:
            _compare_scalar(name)

    for name, _category, _writable, _expected in _COLLECTION_FIELDS:
        applied_entries = getattr(applied, name) or {}
        if not applied_entries:
            continue
        read_entries = getattr(readback, name, None) or {}
        for key, _applied_value, read_value in _mismatched_collection_entries(
            name, applied_entries, read_entries
        ):
            (unverifiable if read_value is None else mismatched).append(
                f"{name}[{key.name}]"
            )

    return mismatched, unverifiable


def _build_restore_preview(
    rp: RestorePoint,
    current_snapshot: ControllerSnapshot,
    read_errors: Mapping[str, str],
    *,
    excluded_fields: Optional[set[str]] = None,
) -> RestorePreview:
    """Walk the field surface restore() would write and compare RP vs live.

    Collections (``button_bindings``, ``back_paddle_bindings``,
    ``lighting_zones``) expand to one delta per RP-captured slot/zone so
    the modal can call out exactly which binding or zone changed —
    aggregate-level "button_bindings: <huge dict> -> <huge dict>" would
    be visually useless. Unreadable entries carry ``current_value=None``
    + a ``note`` (read-error text or "device not readable" fallback).
    """

    target_snapshot = rp.snapshot
    _, attempted_fields = _filter_snapshot_for_restore(
        target_snapshot,
        rp.coverage,
        excluded=set(excluded_fields or ()),
    )

    deltas: list[RestoreFieldDelta] = []
    kept: list[str] = []
    finer_curves = {host: rider for rider, host in _SENSITIVITY_8POINT_RIDERS}
    rough_curves = dict(_SENSITIVITY_8POINT_RIDERS)
    for name in attempted_fields:
        rough = rough_curves.get(name)
        if (
            rough is not None
            and getattr(current_snapshot, name) is None
            and getattr(current_snapshot, rough) is not None
            and getattr(target_snapshot, rough) is not None
        ):
            # A fresh read only has that one alone if the controller has no 8-point
            # curves. Then it's also the one that will be replaced.
            name = rough
        if name == "button_bindings":
            target_collection = target_snapshot.button_bindings or {}
            current_collection = current_snapshot.button_bindings or {}
            agg_err = read_errors.get("button_bindings")
            for slot, target_value in target_collection.items():
                live = current_collection.get(slot)
                if live is not None and not live.is_writable:
                    kept.append(slot.name)
                    continue
                deltas.append(
                    _collection_field_delta(
                        field_name=f"button_bindings[{slot.name}]",
                        target_value=target_value,
                        current_value=current_collection.get(slot),
                        current_present=slot in current_collection,
                        aggregate_read_error=agg_err,
                    )
                )
        elif name in ("back_paddle_bindings", "lighting_zones"):
            current_collection = getattr(current_snapshot, name) or {}
            for key, target_value in (getattr(target_snapshot, name) or {}).items():
                deltas.append(
                    _collection_field_delta(
                        field_name=f"{name}[{key.name}]",
                        target_value=target_value,
                        current_value=current_collection.get(key),
                        current_present=key in current_collection,
                        aggregate_read_error=read_errors.get(name),
                    )
                )
        else:
            # A 3-point curve also replaces the 8-point one, which has more in it.
            finer = getattr(current_snapshot, finer_curves.get(name, name))
            deltas.append(
                _scalar_field_delta(
                    field_name=name,
                    target_value=getattr(target_snapshot, name),
                    current_value=(
                        finer if finer is not None else getattr(current_snapshot, name)
                    ),
                    read_error=read_errors.get(name),
                )
            )

    fields_changing = sum(1 for d in deltas if d.will_change)
    fields_unreadable = sum(1 for d in deltas if d.current_value is None)
    fields_unchanged = len(deltas) - fields_changing - fields_unreadable
    return RestorePreview(
        fields=tuple(deltas),
        fields_changing=fields_changing,
        fields_unchanged=fields_unchanged,
        fields_unreadable=fields_unreadable,
        kept_bindings=tuple(kept),
    )


def _shows_what_is_there(shown: RestorePreview, now: RestorePreview) -> bool:
    """Whether each setting that could be read both times still has the value shown."""

    def values(preview: RestorePreview) -> dict[str, Optional[str]]:
        # A stick has one curve, whichever kind was read.
        return {
            delta.field_name.removesuffix("_8point"): delta.current_value
            for delta in preview.fields
        }

    before = values(shown)
    return all(
        None in (value, before.get(name)) or value == before[name]
        for name, value in values(now).items()
    )


def _scalar_field_delta(
    *,
    field_name: str,
    target_value: object,
    current_value: object,
    read_error: Optional[str],
) -> RestoreFieldDelta:
    target_str = (
        format_field_value(field_name, target_value)
        if target_value is not None
        else None
    )
    if current_value is None or read_error:
        note = (
            f"device read failed: {read_error}"
            if read_error
            else "device not readable"
        )
        return RestoreFieldDelta(
            field_name=field_name,
            will_change=False,
            current_value=None,
            target_value=target_str,
            note=note,
        )
    current_str = format_field_value(field_name, current_value)
    try:
        will_change = current_value != target_value
    except Exception:  # noqa: BLE001
        # Defensive fallback for any dataclass whose __eq__ raises — compare
        # the rendered string forms instead so the preview still produces
        # a usable answer.
        will_change = current_str != target_str
    return RestoreFieldDelta(
        field_name=field_name,
        will_change=will_change,
        current_value=current_str,
        target_value=target_str,
        note=None,
    )


def _collection_field_delta(
    *,
    field_name: str,
    target_value: object,
    current_value: object,
    current_present: bool,
    aggregate_read_error: Optional[str],
) -> RestoreFieldDelta:
    target_str = (
        format_field_value(field_name, target_value)
        if target_value is not None
        else None
    )
    if not current_present or current_value is None:
        note = (
            f"device read failed: {aggregate_read_error}"
            if aggregate_read_error
            else "device not readable"
        )
        return RestoreFieldDelta(
            field_name=field_name,
            will_change=False,
            current_value=None,
            target_value=target_str,
            note=note,
        )
    current_str = format_field_value(field_name, current_value)
    try:
        will_change = current_value != target_value
    except Exception:  # noqa: BLE001
        will_change = current_str != target_str
    return RestoreFieldDelta(
        field_name=field_name,
        will_change=will_change,
        current_value=current_str,
        target_value=target_str,
        note=None,
    )


def _default_title(trigger: RestorePointTrigger, moment: datetime) -> str:
    stamp = moment.strftime("%Y-%m-%d %H:%M")
    label = trigger.source_label or trigger.type.replace("_", " ").title()
    return f"{label} — {stamp}"


def _iso_from_datetime(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _unknown_device_identity() -> DeviceIdentity:
    return DeviceIdentity(
        vid=None,
        pid=None,
        product_string=None,
        firmware_version=None,
        identity_confidence=IdentityConfidence.UNKNOWN,
    )


__all__ = [
    "RestorePointService",
    "RestorePreviewOutdatedError",
    "verify_applied_snapshot",
]
