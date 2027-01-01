"""Single-record store for the last wrapper-profile apply (Phase 2).

Records what the wrapper last *sent* to the controller — the snapshot after
device-field filtering and any coordinator-selected 8-point-to-3-point
fallback, plus the apply outcome's failed-field labels — so the
Device-vs-Profile screen can answer *"has my controller drifted since I applied
last week?"* across app restarts.

Honesty notes (mirrors the apply pipeline's claims, never exceeds them):

* The record is written by the **named-profile apply** and **Safe Import
  apply** paths only. Restore Points and per-field writes deliberately do NOT
  record — post-apply drift (including drift caused by a restore) is exactly
  what the Last-Applied column exists to show.
* ``failed_fields`` carries the apply coordinator's ``setting_label`` tokens
  (``"vibration"``, ``"sens_left"``, ``"binding_A"``, …) verbatim: a field in
  this list was *attempted but not ACKed*, so its recorded value must never be
  presented as on-device truth.
* Storage is **best-effort** at the call sites: a write failure here must never
  affect an apply result (see ``AppShell._record_last_applied_safe``).
* Before schema v3, six buttons had the wrong names (LT was really Back, and
  so on). Loading an older record gives its failed fields and extra buttons
  the names of what was really sent.
* Since schema v2 the record is bound to the controller through an installation-keyed
  HMAC of DeviceService's stable identifier. The raw identifier is never
  persisted. Legacy v1, unknown/mismatched v2, and unusable live identity all
  suppress the record; the screen never falls back to model-level evidence.

On-disk layout: one ``last_applied.json`` in the user-data root (a sibling of
``settings.json`` / ``wrapper_profiles/`` — deliberately NOT inside
``wrapper_profiles/`` where the ``*.json`` profile glob would disclose it as a
skipped file). Atomic temp-then-replace writes mirroring
:meth:`RestorePointStore.save` / :meth:`WrapperProfileStore.save`; a corrupt or
missing file loads as ``None`` with a logged warning, never a crash and never a
disclosure card. ``controller_identity_key_v1.bin`` is a local,
installation-scoped HMAC key; losing or rotating it makes old records
non-comparable and therefore suppressed.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from zd_app.services.settings_service import ControllerSnapshot
from zd_app.storage._import_guards import read_guarded_json
from zd_app.storage.atomic_write import atomic_write_bytes
from zd_app.storage.last_applied_identity import (
    STABLE_IDENTIFIER_DIGEST_VERSION,
    DigestComparison,
    LastAppliedIdentity,
    compare_bindings,
)
from zd_app.storage.settings_store import initialize_user_data_dir
from zd_app.storage.snapshot_codec import snapshot_from_dict, snapshot_to_dict


logger = logging.getLogger(__name__)


LEGACY_SCHEMA_VERSION = 1
SCHEMA_VERSION = 3
_SUPPORTED_SCHEMA_VERSIONS = (LEGACY_SCHEMA_VERSION, 2, SCHEMA_VERSION)
# The name a button had before v3, and the button it really was. Slots and
# targets were mixed up the same way.
_BUTTON_NAMES_BEFORE_V3 = {
    "LT": "BACK",
    "RT": "START",
    "BACK": "LS",
    "START": "RS",
    "LS": "LT",
    "RS": "RT",
}
_BINDING_LABEL_PREFIX = "binding_"
FILENAME = "last_applied.json"
_HEX_64 = re.compile(r"[0-9a-f]{64}\Z")
_HEX_12 = re.compile(r"[0-9a-f]{12}\Z")
_UNUSABLE_STABLE_IDENTIFIERS = frozenset({"", "unknown", "none"})


def utc_now_iso_z() -> str:
    """ISO-8601 UTC with ``Z`` suffix — same shape the Restore Points rows show."""

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class LastAppliedControllerBinding:
    """Privacy-safe equality evidence for one installation/controller pair."""

    instance_digest: str
    digest_scope_id: str
    digest_version: str = STABLE_IDENTIFIER_DIGEST_VERSION


@dataclass(frozen=True)
class LastAppliedRecord:
    """One apply event: who, when, and exactly what was sent."""

    profile_name: str
    applied_at: str  # UTC ISO-8601 ``Z`` (see utc_now_iso_z)
    include_device: bool  # device-global fields (polling/step) were part of it
    failed_fields: tuple[str, ...]  # coordinator setting_labels whose write did not succeed
    snapshot: ControllerSnapshot  # as-sent (post filtering and fallback)
    # ``None`` exists only for a decoded legacy-v1 record. Schema-v2 writes
    # reject it, and controller-scoped reads suppress it.
    controller_binding: LastAppliedControllerBinding | None = None


def record_to_dict(record: LastAppliedRecord) -> dict:
    binding = record.controller_binding
    if binding is None:
        raise ValueError("last-applied schema v2 requires a controller binding")
    _validate_binding(binding)
    return {
        "schema_version": SCHEMA_VERSION,
        "profile_name": record.profile_name,
        "applied_at": record.applied_at,
        "include_device": record.include_device,
        "failed_fields": list(record.failed_fields),
        "snapshot": snapshot_to_dict(record.snapshot),
        "controller_binding": {
            "instance_digest": binding.instance_digest,
            "digest_scope_id": binding.digest_scope_id,
            "digest_version": binding.digest_version,
        },
    }


def record_from_dict(payload: dict) -> LastAppliedRecord:
    """Parse a stored record; raises ``ValueError`` on any shape problem.

    Strict-ish on purpose: the caller (:meth:`LastAppliedStore.load`) maps any
    failure to ``None`` + a warning, so a half-believable file never produces a
    half-believable record.
    """

    if not isinstance(payload, dict):
        raise ValueError(f"last-applied record must be a JSON object, got {type(payload).__name__}")
    schema_version = payload.get("schema_version")
    if type(schema_version) is not int or schema_version not in _SUPPORTED_SCHEMA_VERSIONS:
        raise ValueError(
            f"unsupported last-applied schema_version: {schema_version!r}"
        )
    profile_name = payload.get("profile_name")
    applied_at = payload.get("applied_at")
    if not isinstance(profile_name, str) or not profile_name:
        raise ValueError("last-applied record has no usable profile_name")
    if not isinstance(applied_at, str) or not applied_at:
        raise ValueError("last-applied record has no usable applied_at")
    failed_raw = payload.get("failed_fields", [])
    if not isinstance(failed_raw, list) or not all(isinstance(f, str) for f in failed_raw):
        raise ValueError("last-applied record failed_fields must be a list of strings")
    snapshot_payload = payload.get("snapshot")
    if not isinstance(snapshot_payload, dict):
        raise ValueError("last-applied record has no snapshot object")
    binding = None
    if schema_version < 3:
        failed_raw = [_failed_field_since_v3(label) for label in failed_raw]
        snapshot_payload = _snapshot_since_v3(snapshot_payload)
    if schema_version != LEGACY_SCHEMA_VERSION:
        binding = _binding_from_dict(payload.get("controller_binding"))
    return LastAppliedRecord(
        profile_name=profile_name,
        applied_at=applied_at,
        include_device=bool(payload.get("include_device", False)),
        failed_fields=tuple(failed_raw),
        snapshot=snapshot_from_dict(snapshot_payload),
        controller_binding=binding,
    )


def _failed_field_since_v3(label: str) -> str:
    name = label.removeprefix(_BINDING_LABEL_PREFIX)
    if name == label:
        return label
    return _BINDING_LABEL_PREFIX + _BUTTON_NAMES_BEFORE_V3.get(name, name)


def _snapshot_since_v3(snapshot: dict) -> dict:
    """Rename extra-button targets. Everything else is stored by number."""

    paddles = snapshot.get("back_paddle_bindings")
    if not isinstance(paddles, dict):
        return snapshot
    renamed = {}
    for slot, binding in paddles.items():
        target = binding.get("target") if isinstance(binding, dict) else None
        if isinstance(target, str):
            binding = {**binding, "target": _BUTTON_NAMES_BEFORE_V3.get(target, target)}
        renamed[slot] = binding
    return {**snapshot, "back_paddle_bindings": renamed}


def _binding_from_dict(payload: object) -> LastAppliedControllerBinding:
    if not isinstance(payload, dict):
        raise ValueError("last-applied schema v2 has no controller_binding object")
    binding = LastAppliedControllerBinding(
        instance_digest=payload.get("instance_digest"),
        digest_scope_id=payload.get("digest_scope_id"),
        digest_version=payload.get("digest_version"),
    )
    _validate_binding(binding)
    return binding


def _validate_binding(binding: LastAppliedControllerBinding) -> None:
    if (
        not isinstance(binding.instance_digest, str)
        or _HEX_64.fullmatch(binding.instance_digest) is None
    ):
        raise ValueError(
            "last-applied controller digest must be 64 lowercase hex characters"
        )
    if (
        not isinstance(binding.digest_scope_id, str)
        or _HEX_12.fullmatch(binding.digest_scope_id) is None
    ):
        raise ValueError(
            "last-applied digest scope must be 12 lowercase hex characters"
        )
    if binding.digest_version != STABLE_IDENTIFIER_DIGEST_VERSION:
        raise ValueError(
            "unsupported last-applied controller digest version: "
            f"{binding.digest_version!r}"
        )


def _stable_identifier_is_usable(stable_identifier: object) -> bool:
    if not isinstance(stable_identifier, str):
        return False
    normalized = stable_identifier.strip().casefold()
    return (
        normalized not in _UNUSABLE_STABLE_IDENTIFIERS
        and not normalized.startswith("xinput-slot-")
    )


class LastAppliedStore:
    """File-backed single-record store (``<user_data_dir>/last_applied.json``)."""

    def __init__(self, base_dir: str | Path | None = None) -> None:
        if base_dir is None:
            self.base_dir = initialize_user_data_dir()
        else:
            self.base_dir = Path(base_dir)

    @property
    def path(self) -> Path:
        return self.base_dir / FILENAME

    def save(self, record: LastAppliedRecord) -> Path:
        """Persist (overwrite) the record with an atomic temp-then-replace.

        A crash mid-write leaves either the previous record or a ``.tmp``
        straggler (invisible to every ``*.json`` glob), never a half-written file.
        """

        payload = json.dumps(record_to_dict(record), indent=2)
        # Best-effort fsync: it can be unavailable (e.g. Windows network shares).
        return atomic_write_bytes(
            self.path,
            payload.encode("utf-8"),
            on_fsync_error=lambda temp_path: logger.debug(
                "fsync unavailable for %s", temp_path, exc_info=True
            ),
        )

    def binding_for_controller(
        self, stable_identifier: object
    ) -> LastAppliedControllerBinding | None:
        """Derive local equality evidence, or abstain for weak identities."""

        if not _stable_identifier_is_usable(stable_identifier):
            return None
        try:
            digest, scope_id = LastAppliedIdentity(self.base_dir).binding(
                stable_identifier
            )
            return LastAppliedControllerBinding(
                instance_digest=digest,
                digest_scope_id=scope_id,
            )
        except Exception:  # noqa: BLE001 - identity evidence is best-effort
            logger.warning(
                "could not derive last-applied controller binding; suppressing record"
            )
            logger.debug("last-applied controller binding failure", exc_info=True)
            return None

    def save_for_controller(
        self,
        record: LastAppliedRecord,
        stable_identifier: object,
    ) -> Path | None:
        """Bind and save ``record``; unknown/slot identities record nothing."""

        binding = self.binding_for_controller(stable_identifier)
        if binding is None:
            logger.info("last-applied record suppressed: controller identity unavailable")
            return None
        return self.save(
            LastAppliedRecord(
                profile_name=record.profile_name,
                applied_at=record.applied_at,
                include_device=record.include_device,
                failed_fields=record.failed_fields,
                snapshot=record.snapshot,
                controller_binding=binding,
            )
        )

    def load(self) -> LastAppliedRecord | None:
        """Return the stored record, or ``None`` when there isn't a usable one.

        Missing file → ``None`` silently (the normal first-run state).
        Unreadable / corrupt / wrong-shape file → ``None`` + a logged warning —
        never a raise, never a UI disclosure (the screen just renders its
        "no apply recorded" hint).
        """

        path = self.path
        try:
            payload = read_guarded_json(path)
        except FileNotFoundError:
            return None
        except OSError as exc:
            logger.warning("could not read last-applied record %s: %s", path, exc)
            return None
        except (ValueError, RecursionError, json.JSONDecodeError) as exc:
            logger.warning("corrupt last-applied record %s: %s", path, exc)
            return None
        try:
            return record_from_dict(payload)
        except ValueError as exc:
            logger.warning("corrupt last-applied record %s: %s", path, exc)
            return None

    def load_for_controller(
        self, stable_identifier: object
    ) -> LastAppliedRecord | None:
        """Load only when schema-v2 evidence matches the current controller."""

        record = self.load()
        if record is None or record.controller_binding is None:
            return None
        live = self.binding_for_controller(stable_identifier)
        if live is None:
            return None
        stored = record.controller_binding
        if compare_bindings(
            stored_digest=stored.instance_digest,
            stored_scope_id=stored.digest_scope_id,
            stored_version=stored.digest_version,
            live_digest=live.instance_digest,
            live_scope_id=live.digest_scope_id,
            live_version=live.digest_version,
        ) is not DigestComparison.SAME:
            return None
        return record


__all__ = [
    "FILENAME",
    "LEGACY_SCHEMA_VERSION",
    "SCHEMA_VERSION",
    "LastAppliedControllerBinding",
    "LastAppliedRecord",
    "LastAppliedStore",
    "record_from_dict",
    "record_to_dict",
    "utc_now_iso_z",
]
