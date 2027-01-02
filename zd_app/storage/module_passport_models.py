"""What's kept about each stick module.

Each side of the controller has one record, a passport: the name the person gave
the module in it, their notes, and every Stick Check saved with it
(:class:`~zd_app.storage.stick_check_models.StickRecord`). When another module
goes in, the service archives the whole record and starts a fresh one.

:class:`ModuleFingerprint` is what the 60-second test of version 2.6 and older
saved. Nothing makes new ones, but they load and save unchanged, so no history is
lost. Some of its figures depended on how fast the stick was turned and its
verdict wasn't founded, so the app only shows the noise and the center.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Mapping, Optional

from zd_app.storage.stick_check_models import StickRecord


SCHEMA_VERSION = 1
# With Stick Check results in it. Version 2.6 and older can't read that one, so a
# record without any stays what it was.
CHECKS_SCHEMA_VERSION = 2
SUPPORTED_SCHEMA_VERSIONS = frozenset({SCHEMA_VERSION, CHECKS_SCHEMA_VERSION})


SIDE_LEFT = "left"
SIDE_RIGHT = "right"
SIDES: tuple[str, ...] = (SIDE_LEFT, SIDE_RIGHT)


STATUS_GOOD = "good"
STATUS_WATCH = "watch"
STATUS_WEAR_OBSERVED = "wear_observed"
OVERALL_STATUSES: tuple[str, ...] = (STATUS_GOOD, STATUS_WATCH, STATUS_WEAR_OBSERVED)


MAX_MODULE_ID_LEN = 200
MAX_MODULE_NOTES_LEN = 2000


_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_WHITESPACE_COLLAPSE_RE = re.compile(r"\s+")


def sanitize_module_id(text: str) -> str:
    """Single-line freeform identifier, capped at :data:`MAX_MODULE_ID_LEN`.

    Strips C0 controls, collapses any internal whitespace run (including
    newlines and tabs) to a single space, trims, and caps. Returns an empty
    string when the input is empty or sanitises to nothing — the service
    layer treats empty as "no assignment yet" and the UI surface gates
    the assign button on a non-empty result.
    """

    if not text:
        return ""
    cleaned = _CONTROL_CHARS_RE.sub("", text)
    cleaned = _WHITESPACE_COLLAPSE_RE.sub(" ", cleaned).strip()
    if len(cleaned) > MAX_MODULE_ID_LEN:
        cleaned = cleaned[:MAX_MODULE_ID_LEN].rstrip()
    return cleaned


def sanitize_module_notes(text: str) -> str:
    """Multi-line freeform note, capped at :data:`MAX_MODULE_NOTES_LEN`.

    CRLF/CR normalise to LF, C0 controls strip, trailing whitespace
    per line trims, runs of >=3 newlines collapse to 2, then global trim,
    then cap.

    **Deliberately no ``scrub_paths`` here.** Every export path re-scrubs it
    (``diagnostic_bundle/service.py`` sanitises ``module_id`` and ``notes``
    for the JSON member, the report.md body, archived passports, and the
    archive member filename). Scrubbing here would instead destroy local data
    fidelity -- a user who deliberately records "calibration files live in
    D:\\rigs\\left" would find their own note silently truncated the next time
    they merely re-saved it, with no export leak closed in exchange.
    Reviewed and kept this way during the 2026-07-26 security sweep; if the
    policy ever becomes redact-at-rest, it needs a migration and a
    round-trip test, not a one-line addition here.
    """

    if not text:
        return ""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _CONTROL_CHARS_RE.sub("", cleaned)
    cleaned = "\n".join(line.rstrip() for line in cleaned.split("\n"))
    cleaned = _MULTI_NEWLINE_RE.sub("\n\n", cleaned)
    cleaned = cleaned.strip()
    if len(cleaned) > MAX_MODULE_NOTES_LEN:
        cleaned = cleaned[:MAX_MODULE_NOTES_LEN].rstrip()
    return cleaned


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ModuleFingerprint:
    """One run of the old 60-second test, as it was saved."""

    timestamp_utc: str
    side: str
    duration_ms: int
    samples_count: int
    noise_floor_percent: float
    centering_offset_x: float
    centering_offset_y: float
    circularity_coverage_percent: float
    outer_deadzone_min_axis: float
    outer_deadzone_max_axis: float
    asymmetry_score: float
    bitness_observed: int
    tremor_metric: float
    linearity_score: float
    overall_status: str
    notes: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp_utc": self.timestamp_utc,
            "side": self.side,
            "duration_ms": int(self.duration_ms),
            "samples_count": int(self.samples_count),
            "noise_floor_percent": float(self.noise_floor_percent),
            "centering_offset_x": float(self.centering_offset_x),
            "centering_offset_y": float(self.centering_offset_y),
            "circularity_coverage_percent": float(self.circularity_coverage_percent),
            "outer_deadzone_min_axis": float(self.outer_deadzone_min_axis),
            "outer_deadzone_max_axis": float(self.outer_deadzone_max_axis),
            "asymmetry_score": float(self.asymmetry_score),
            "bitness_observed": int(self.bitness_observed),
            "tremor_metric": float(self.tremor_metric),
            "linearity_score": float(self.linearity_score),
            "overall_status": self.overall_status,
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "ModuleFingerprint":
        timestamp = payload.get("timestamp_utc")
        side = payload.get("side")
        if not isinstance(timestamp, str) or not isinstance(side, str):
            raise ValueError("ModuleFingerprint requires str timestamp_utc and side")
        if side not in SIDES:
            # ``side`` flows into archive filenames; reject anything but the two
            # canonical sides so a tampered passport can't smuggle a path here.
            raise ValueError(f"ModuleFingerprint side must be one of {SIDES}; got {side!r}")
        overall = payload.get("overall_status")
        if not isinstance(overall, str):
            raise ValueError("ModuleFingerprint requires str overall_status")
        notes = payload.get("notes")
        if notes is not None and not isinstance(notes, str):
            raise ValueError("ModuleFingerprint.notes must be str or None")
        return cls(
            timestamp_utc=timestamp,
            side=side,
            duration_ms=int(payload.get("duration_ms", 0)),
            samples_count=int(payload.get("samples_count", 0)),
            noise_floor_percent=float(payload.get("noise_floor_percent", 0.0)),
            centering_offset_x=float(payload.get("centering_offset_x", 0.0)),
            centering_offset_y=float(payload.get("centering_offset_y", 0.0)),
            circularity_coverage_percent=float(
                payload.get("circularity_coverage_percent", 0.0)
            ),
            outer_deadzone_min_axis=float(payload.get("outer_deadzone_min_axis", 0.0)),
            outer_deadzone_max_axis=float(payload.get("outer_deadzone_max_axis", 0.0)),
            asymmetry_score=float(payload.get("asymmetry_score", 0.0)),
            bitness_observed=int(payload.get("bitness_observed", 0)),
            tremor_metric=float(payload.get("tremor_metric", 0.0)),
            linearity_score=float(payload.get("linearity_score", 0.0)),
            overall_status=overall,
            notes=notes,
        )


@dataclass(frozen=True)
class ModulePassport:
    """Which stick module is in this side, and what was measured with it.

    ``checks`` are Stick Check results, oldest first. ``fingerprints`` are from
    the 60-second test that came before it; nothing adds to those any more.
    Putting another module in is a separate operation: the service archives the
    whole passport and writes a fresh one.
    """

    side: str
    module_id: str
    assigned_at_utc: str
    notes: str
    fingerprints: tuple[ModuleFingerprint, ...] = field(default_factory=tuple)
    schema_version: int = SCHEMA_VERSION
    checks: tuple[StickRecord, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "schema_version": self.schema_version,
            "side": self.side,
            "module_id": self.module_id,
            "assigned_at_utc": self.assigned_at_utc,
            "notes": self.notes,
            "fingerprints": [fp.to_dict() for fp in self.fingerprints],
        }
        if self.checks:
            payload["schema_version"] = CHECKS_SCHEMA_VERSION
            payload["checks"] = [check.to_dict() for check in self.checks]
        return payload

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "ModulePassport":
        side = payload.get("side")
        module_id = payload.get("module_id")
        assigned_at = payload.get("assigned_at_utc")
        if not isinstance(side, str):
            raise ValueError("ModulePassport requires str side")
        if side not in SIDES:
            # ``side`` is used to build the on-disk archive path; only the two
            # canonical sides are valid, so a tampered ``side`` (e.g. a traversal
            # string) is rejected at the load boundary.
            raise ValueError(f"ModulePassport side must be one of {SIDES}; got {side!r}")
        if not isinstance(module_id, str):
            raise ValueError("ModulePassport requires str module_id")
        if not isinstance(assigned_at, str):
            raise ValueError("ModulePassport requires str assigned_at_utc")
        notes = payload.get("notes", "")
        if not isinstance(notes, str):
            raise ValueError("ModulePassport.notes must be a string")
        schema_version = int(payload.get("schema_version", SCHEMA_VERSION))
        if schema_version not in SUPPORTED_SCHEMA_VERSIONS:
            raise ValueError(
                f"unsupported module_passport schema_version: {schema_version}"
            )
        raw_fingerprints = payload.get("fingerprints", []) or []
        if not isinstance(raw_fingerprints, Iterable):
            raise ValueError("ModulePassport.fingerprints must be iterable")
        fingerprints: list[ModuleFingerprint] = []
        for raw in raw_fingerprints:
            if not isinstance(raw, Mapping):
                raise ValueError("ModulePassport.fingerprints entries must be mappings")
            fingerprints.append(ModuleFingerprint.from_dict(raw))
        raw_checks = payload.get("checks") or []
        if not isinstance(raw_checks, list) or not all(
            isinstance(raw, Mapping) for raw in raw_checks
        ):
            raise ValueError("ModulePassport.checks must be a list of mappings")
        return cls(
            side=side,
            module_id=module_id,
            assigned_at_utc=assigned_at,
            notes=notes,
            fingerprints=tuple(fingerprints),
            schema_version=schema_version,
            checks=tuple(StickRecord.from_dict(raw) for raw in raw_checks),
        )

    def with_check(self, check: StickRecord) -> "ModulePassport":
        """Return a new passport with one more Stick Check result at the end."""

        return replace(self, checks=self.checks + (check,))

    def with_notes(self, notes: str) -> "ModulePassport":
        """Return a new passport with the notes field replaced."""

        return replace(self, notes=notes)


# ---------------------------------------------------------------------------
# Module-level codec aliases — for parity with restore_point_models.
# ---------------------------------------------------------------------------


def module_passport_to_dict(passport: ModulePassport) -> dict[str, Any]:
    return passport.to_dict()


def module_passport_from_dict(payload: Mapping[str, Any]) -> ModulePassport:
    return ModulePassport.from_dict(payload)


__all__ = [
    "CHECKS_SCHEMA_VERSION",
    "MAX_MODULE_ID_LEN",
    "MAX_MODULE_NOTES_LEN",
    "ModuleFingerprint",
    "ModulePassport",
    "OVERALL_STATUSES",
    "SCHEMA_VERSION",
    "SIDE_LEFT",
    "SIDE_RIGHT",
    "SIDES",
    "STATUS_GOOD",
    "STATUS_WATCH",
    "STATUS_WEAR_OBSERVED",
    "SUPPORTED_SCHEMA_VERSIONS",
    "module_passport_from_dict",
    "module_passport_to_dict",
    "sanitize_module_id",
    "sanitize_module_notes",
]
