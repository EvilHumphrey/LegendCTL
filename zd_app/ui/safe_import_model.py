"""UI-facing Safe Import contract, backed by the import risk classifier.

The services module ``zd_app.services.import_classifier`` is the source of truth
for foreign-key risk classification — the deep, pattern-based scan that flags
automation / safety-sensitive / unknown keys at any depth. This module adapts
that classifier to the shape the preview UI consumes and owns the parts the
services contract deliberately does not carry:

* ``RiskCategory`` is re-exported from the services module (identical values),
  so the UI and the classifier share one enum identity.
* ``ImportResult`` / ``ImportAudit`` / ``FieldChange`` keep the UI shape: a
  mutable ``FieldChange`` (the UI fills ``current_value`` for the diff), an
  ``ImportAudit`` the apply flow mutates, and an ``ImportResult`` carrying
  ``error_key`` / ``error_detail`` for hard-fail display plus the convenience
  members the screens read.
* display helpers, name generation, and the file-loading glue
  (``prepare_import``) are UI-owned and stay here. The services classifier's
  field-level category registry is canonical for both preview and filtering.

``classify_import`` is the adapter: it delegates blocked / unknown / automation
detection to the services classifier, then presents the outcome in the UI
contract. A literal re-export is not possible — the services ``ImportResult``
reports ``ok=False`` whenever any key is blocked (so any automation key fails the
import outright), whereas the UI treats a blocked-but-otherwise-valid profile as
a successful import with the automation stripped and discarded.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from zd_app.i18n import t
from zd_app.models import WrapperProfile
from zd_app.services import import_classifier
from zd_app.services.import_classifier import DEVICE_SETTING_KEYS, RiskCategory
from zd_app.services.settings_service import MacroSlot
from zd_app.storage.snapshot_codec import snapshot_to_dict
from zd_app.storage.wrapper_profile_store import (
    MAX_PROFILE_NAME_LEN as MAX_DISPLAY_NAME_LEN,
    sanitize_display_name,
    slugify,
    unique_display_name,
)

logger = logging.getLogger(__name__)

# True now that ``classify_import`` delegates risk classification to the
# ``zd_app.services.import_classifier`` module and ``RiskCategory`` is re-exported from it.
USING_RISK_CLASSIFIER = True


# --- Import guards (size / depth) -------------------------------------------
from zd_app.storage._import_guards import (
    MAX_IMPORT_BYTES,
    MAX_IMPORT_JSON_DEPTH,
    ImportFileTooLargeError,
    UnsafeImportPathError,
    _max_json_depth as _max_json_depth_text,
    read_guarded_text,
)


# Categories the user can choose to import (Automation/Blocked are never
# importable — they are discarded). Device is supported but unchecked by
# default for external imports.
SELECTABLE_CATEGORIES = (
    RiskCategory.FEEL,
    RiskCategory.LAYOUT,
    RiskCategory.COSMETIC,
    RiskCategory.DEVICE,
)
DEFAULT_CHECKED_CATEGORIES = (
    RiskCategory.FEEL,
    RiskCategory.LAYOUT,
    RiskCategory.COSMETIC,
)


# Canonical field-level registry. Trigger frames are deliberately split into
# range (Feel) and mode (Layout); filtering later treats the serialized trigger
# object as indivisible and retains it only when both categories are selected.
FIELD_CATEGORY_MAP = import_classifier.FIELD_CATEGORY_MAP
# Compatibility name retained for callers/tests while its semantics move from
# top-level fields to the canonical field-level registry.
SNAPSHOT_FIELD_CATEGORY = FIELD_CATEGORY_MAP


def _top_level_field_categories() -> dict[str, frozenset[RiskCategory]]:
    categories: dict[str, set[RiskCategory]] = {}
    for field_key, category in FIELD_CATEGORY_MAP.items():
        categories.setdefault(field_key.split(".", 1)[0], set()).add(category)
    return {key: frozenset(values) for key, values in categories.items()}


TOP_LEVEL_FIELD_CATEGORIES = _top_level_field_categories()

# Serialized snapshot fields backed by a dict (empty == absent).
_DICT_SNAPSHOT_FIELDS = ("button_bindings", "lighting_zones", "back_paddle_bindings")

# i18n label keys for each known field (used by the diff + result screens).
FIELD_LABEL_KEYS: dict[str, str] = {
    key: f"safe_import.field.{key}" for key in FIELD_CATEGORY_MAP
}

_POLLING_HZ = {
    1: "250Hz",
    2: "500Hz",
    3: "1000Hz",
    4: "2000Hz",
    5: "4000Hz",
    6: "8000Hz",
}


@dataclass
class FieldChange:
    """A single recognized setting change surfaced in the diff."""

    category: RiskCategory
    key: str
    label_key: str
    imported_value: Any
    current_value: Any = None  # filled by the UI against the live profile


@dataclass
class ImportAudit:
    """Audit trail for an import, rendered on the result screen.

    Partially filled by the classifier (source filename, generated id, blocked
    field names/counts) and completed by the UI when the user applies (selected
    / skipped categories, controller-write status).
    """

    source_filename: str = ""
    generated_profile_id: str = ""
    selected_categories: list[RiskCategory] = field(default_factory=list)
    skipped_categories: list[RiskCategory] = field(default_factory=list)
    omitted_coupled_fields: list[str] = field(default_factory=list)
    blocked_field_names: list[str] = field(default_factory=list)
    blocked_automation_count: int = 0
    controller_write: str = "not_performed"  # not_performed | unknown | sent | verified | aborted
    verified: bool = False
    restore_point_name: str | None = None
    aborted_no_restore_point: bool = False
    sensitivity_downgrades: tuple[str, ...] = ()
    left_out_curves: tuple[str, ...] = ()
    unverified_writes: tuple[str, ...] = ()
    kept_bindings: tuple[str, ...] = ()
    maybe_renamed_paddles: tuple[str, ...] = ()
    # Post-apply read-back verification detail, filled by the apply flow after
    # every write reported a successful outcome: "verified" is earned only by a clean read-back
    # comparison (both lists empty); otherwise the result modal renders the
    # "sent" reason from these. ``verify_read_failed`` means the read-back
    # itself raised, so no comparison happened at all.
    verify_mismatched: list[str] = field(default_factory=list)
    verify_unverifiable: list[str] = field(default_factory=list)
    verify_read_failed: bool = False


@dataclass
class ImportResult:
    """Structured, UI-ready result of classifying a candidate profile."""

    ok: bool
    profile: WrapperProfile | None = None
    generated_name: str = ""
    categories: dict[RiskCategory, list[FieldChange]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    blocked_fields: list[str] = field(default_factory=list)
    unknown_fields: list[str] = field(default_factory=list)
    audit: ImportAudit = field(default_factory=ImportAudit)
    # Hard-fail display (None when ok). error_detail is a raw exception string.
    error_key: str | None = None
    error_detail: str = ""

    @property
    def blocked_automation_count(self) -> int:
        return self.audit.blocked_automation_count

    @property
    def has_automation(self) -> bool:
        return self.audit.blocked_automation_count > 0

    @property
    def has_device_changes(self) -> bool:
        return bool(self.categories.get(RiskCategory.DEVICE))

    def selectable_present(self) -> list[RiskCategory]:
        return [c for c in SELECTABLE_CATEGORIES if self.categories.get(c)]


def _clean_display_name(raw_name: Any) -> str:
    return sanitize_display_name(raw_name).strip()


def _unique_slug(preferred: str, existing_slugs: set[str]) -> str:
    base = slugify(preferred) or "imported-profile"
    candidate = base
    suffix = 2
    while candidate in existing_slugs:
        candidate = f"{base}-{suffix}"
        suffix += 1
    return candidate


def _display_field_name(qualified: str) -> str:
    """Name an import-classifier field path the way the UI surfaces it.

    The classifier reports snapshot-level foreign keys as ``snapshot.<key>`` (and deeper
    dotted paths for nested hits); the UI names them where the user sees them, so
    the redundant ``snapshot.`` prefix is dropped for display + audit.
    """

    # JSON permits escaped lone surrogates. Native UI text requires valid
    # UTF-8, so expose those scalar values as visible backslash escapes while
    # preserving valid Unicode in both preview and audit field names.
    return qualified.removeprefix("snapshot.").encode(
        "utf-8", errors="backslashreplace",
    ).decode("utf-8")


def classify_import(raw_payload: dict, *, existing_names: set[str]) -> ImportResult:
    """Bucket a candidate profile dict into risk categories for the preview UI.

    Foreign-key risk detection (blocked / unknown / automation, scanned at any
    depth) is delegated to the :mod:`zd_app.services.import_classifier` classifier;
    this adapter presents the outcome in the UI contract. Hard-fails (``ok=False``
    + ``error_key``) on a non-object root, bad ``schema_version``, or core
    settings that fail validation. Automation / safety-sensitive keys are recorded
    by name + count and discarded, but a valid core profile still imports
    (``ok=True``). Never raises on hostile input.
    """

    if not isinstance(raw_payload, dict):
        return ImportResult(ok=False, error_key="safe_import.error.not_object")

    risk = import_classifier.classify_import(raw_payload, existing_names=existing_names)
    # A partial risk scan must never become a stripped-but-importable profile.
    # Check this before copying diagnostics or reparsing through the UI codec.
    if risk.resource_limited:
        return _failed("safe_import.error.resource_limited")
    blocked = [_display_field_name(name) for name in risk.blocked_fields]
    blocked_set = set(blocked)
    # The classifier also lists blocked keys under unknown_fields; the UI's "needs review"
    # signal means benign-ignored keys only, so drop the ones already blocked.
    unknown = [
        name
        for name in (_display_field_name(n) for n in risk.unknown_fields)
        if name not in blocked_set
    ]
    automation_count = risk.blocked_automation_count

    audit = ImportAudit(
        blocked_field_names=blocked,
        blocked_automation_count=automation_count,
    )

    if raw_payload.get("schema_version") != 1:
        return ImportResult(
            ok=False,
            blocked_fields=blocked,
            unknown_fields=unknown,
            audit=audit,
            error_key="safe_import.error.schema",
            error_detail=str(raw_payload.get("schema_version")),
        )

    # Not read from the file again: what was left out, like macros, would be back.
    profile = risk.profile
    try:
        if profile is None:
            WrapperProfile.from_dict(raw_payload)  # Says what's wrong with it.
    except (KeyError, ValueError, TypeError) as exc:
        return ImportResult(
            ok=False,
            blocked_fields=blocked,
            unknown_fields=unknown,
            audit=audit,
            error_key="safe_import.error.invalid",
            error_detail=str(exc),
        )

    # The services classifier already sanitizes and disambiguates the display
    # name against ``existing_names``. Preserve that result in the preview;
    # reconstructing the raw name here used to show a colliding default even
    # though the audit id had been uniquified.
    existing_slugs = {slugify(name) for name in existing_names if slugify(name)}
    supplied_name = _clean_display_name(raw_payload.get("name"))
    if supplied_name:
        display_name = _clean_display_name(risk.generated_name) or supplied_name
    else:
        # The storage-layer classifier deliberately uses an English fallback;
        # the UI must localize that fallback while retaining collision safety.
        display_name = unique_display_name(
            t("safe_import.default_name"),
            existing_slugs,
        )
    audit.generated_profile_id = _unique_slug(display_name, existing_slugs)

    categories = _bucket_snapshot(profile)

    warnings: list[str] = []
    if unknown:
        warnings.append(t("safe_import.warning.unknown_ignored", count=len(unknown)))
    if automation_count:
        warnings.append(
            t("safe_import.warning.automation_blocked", count=automation_count)
        )

    return ImportResult(
        ok=True,
        profile=profile,
        generated_name=display_name,
        categories=categories,
        warnings=warnings,
        blocked_fields=blocked,
        unknown_fields=unknown,
        audit=audit,
    )


def _bucket_snapshot(profile: WrapperProfile) -> dict[RiskCategory, list[FieldChange]]:
    serialized = snapshot_to_dict(profile.snapshot, for_display=True)
    categories: dict[RiskCategory, list[FieldChange]] = {}
    for key, category in FIELD_CATEGORY_MAP.items():
        value = _serialized_field_value(serialized, key)
        if value is None:
            continue
        if key.split(".", 1)[0] in _DICT_SNAPSHOT_FIELDS and not value:
            continue
        change = FieldChange(
            category=category,
            key=key,
            label_key=FIELD_LABEL_KEYS[key],
            imported_value=value,
        )
        categories.setdefault(category, []).append(change)
    return categories


def _serialized_field_value(serialized: dict[str, Any], field_key: str) -> Any:
    """Return the field-level preview value from a serialized snapshot."""

    top, dot, leaf = field_key.partition(".")
    value = serialized.get(top)
    if not dot:
        return value
    if not isinstance(value, dict):
        return None
    if leaf == "range":
        range_value = {
            key: value[key]
            for key in ("range_min", "range_max")
            if key in value
        }
        return range_value or None
    return value.get(leaf)


def current_field_value(serialized: dict[str, Any], field_key: str) -> Any:
    """Public dotted-field accessor used by the preview's current-value diff."""

    return _serialized_field_value(serialized, field_key)


# --- UI-owned glue (stays here regardless of the classifier) ----------------


def prepare_import(path: str, *, existing_names: set[str]) -> ImportResult:
    """Read + guard + parse a file, then classify it.

    Enforces the size + depth guards BEFORE parsing (DoS protection). Returns an ``ok=False`` result with an
    ``error_key`` for any read/parse failure; the classifier handles validation.
    """

    source = Path(path)
    try:
        text = read_guarded_text(path, local_only=True)
    except ImportFileTooLargeError:
        return _failed("safe_import.error.too_large", source_filename=source.name)
    except (OSError, UnsafeImportPathError):
        return _failed("safe_import.error.unreadable", source_filename=source.name)
    except UnicodeDecodeError:
        return _failed("safe_import.error.invalid_json", source_filename=source.name)
    if _max_json_depth_text(text) > MAX_IMPORT_JSON_DEPTH:
        return _failed("safe_import.error.too_deep", source_filename=source.name)
    try:
        raw = json.loads(text)
    except (json.JSONDecodeError, ValueError) as exc:
        return _failed(
            "safe_import.error.invalid_json",
            source_filename=source.name,
            detail=str(exc),
        )

    result = classify_import(raw, existing_names=existing_names)
    result.audit.source_filename = source.name
    return result


def _failed(error_key: str, *, source_filename: str = "", detail: str = "") -> ImportResult:
    return ImportResult(
        ok=False,
        audit=ImportAudit(source_filename=source_filename),
        error_key=error_key,
        error_detail=detail,
    )


def filtered_snapshot(snapshot: Any, selected: set[RiskCategory]) -> Any:
    """Return a copy of ``snapshot`` with unselected-category fields cleared.

    Deselecting a category (e.g. Device/polling, unchecked by default) must
    mean those settings are neither saved nor applied. Cleared fields become
    ``None`` (or ``{}`` for the dict-backed fields), which the apply coordinator
    and codec treat as "no change".
    """

    cleared = {
        key: ({} if key in _DICT_SNAPSHOT_FIELDS else None)
        for key, categories in TOP_LEVEL_FIELD_CATEGORIES.items()
        if not categories.issubset(selected)
    }
    # ControllerSnapshot is a frozen dataclass — rebuild via replace().
    return dataclasses.replace(copy.deepcopy(snapshot), **cleared)


def coupled_field_omissions(snapshot: Any, selected: set[RiskCategory]) -> list[str]:
    """Top-level indivisible fields omitted because one category is excluded."""

    omitted: list[str] = []
    for key, categories in TOP_LEVEL_FIELD_CATEGORIES.items():
        if len(categories) < 2 or categories.issubset(selected):
            continue
        if getattr(snapshot, key, None) is not None:
            omitted.append(key)
    return omitted


def retained_categories(
    snapshot: Any,
    categories: dict[RiskCategory, list[FieldChange]],
) -> set[RiskCategory]:
    """Categories with at least one field present in the effective snapshot."""

    serialized = snapshot_to_dict(snapshot, for_display=True)
    retained: set[RiskCategory] = set()
    for category, changes in categories.items():
        for change in changes:
            value = _serialized_field_value(serialized, change.key)
            if value is not None and not (
                isinstance(value, (dict, list)) and not value
            ):
                retained.add(category)
                break
    return retained


def presses_by_itself(snapshot: Any) -> bool:
    """Whether an extra button has a macro, or a time after which to press again."""

    return any(
        binding.macro is not None or (binding.target is not None and binding.gap_ms > 0)
        for binding in (getattr(snapshot, "back_paddle_bindings", None) or {}).values()
    )


def summarize_field(change: FieldChange) -> str:
    """A compact, human-readable summary of an imported field value."""

    return summarize_value(change.key, change.imported_value)


def _summarize_paddle(value: dict[str, Any]) -> str:
    if "steps" in value:
        return t("controller.back_paddles.macro")
    target = value["target"]
    if target is None:
        return t("controller.back_paddles.unbound")
    target = t(f"controller.back_paddles.target.{target}")
    if not value["gap_ms"]:
        return target
    return t(
        "restore_field.paddle.timing", target=target, press=value["press_ms"], gap=value["gap_ms"]
    )


def summarize_value(key: str, value: Any) -> str:
    """Compact, human-readable summary of a serialized snapshot field value."""

    if value is None:
        return t("safe_import.diff.not_set")
    try:
        if key == "polling_rate":
            return _POLLING_HZ.get(value, str(value))
        if key == "deadzones":
            return (
                f"L {value['left_center']}/{value['left_outer']}, "
                f"R {value['right_center']}/{value['right_outer']}"
            )
        if key == "vibration":
            return (
                f"L{value['left_grip_strength']} / R{value['right_grip_strength']}"
            )
        if key in ("axis_inversion_left", "axis_inversion_right"):
            flags = [
                axis
                for axis, on in (("X", value.get("x_inverted")), ("Y", value.get("y_inverted")))
                if on
            ]
            return "+".join(flags) if flags else t("safe_import.value.none")
        if key in (
            "sensitivity_left",
            "sensitivity_right",
            "sensitivity_left_8point",
            "sensitivity_right_8point",
        ):
            return t("safe_import.value.points", count=len(value))
        if key in ("trigger_left.range", "trigger_right.range"):
            return f"{value['range_min']}–{value['range_max']}"
        if key in ("trigger_left.mode", "trigger_right.mode"):
            mode_key = {
                0: "controller.choice.trigger_mode.long",
                1: "controller.choice.trigger_mode.short",
            }.get(value)
            return t(mode_key) if mode_key else str(value)
        if key == "button_bindings":
            return t("safe_import.value.remaps", count=len(value))
        if key == "lighting_zones":
            return t("safe_import.value.zones", count=len(value))
        if key == "back_paddle_bindings":
            return "; ".join(
                f"{slot.name}: {_summarize_paddle(value[slot.name])}"
                for slot in MacroSlot
                if slot.name in value
            )
        if key == "motion_settings":
            return t("safe_import.value.sensitivity", value=value.get("sensitivity"))
    except (KeyError, TypeError, IndexError):
        logger.debug("summarize_field fallback for %s", key, exc_info=True)
    return str(value)


def category_label_key(category: RiskCategory) -> str:
    return f"safe_import.categories.{category.value}"
