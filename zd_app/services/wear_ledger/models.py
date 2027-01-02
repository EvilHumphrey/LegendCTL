"""Wear ledger data model.

Events are persisted as line-delimited JSON. Each line is a single
:class:`WearLedgerEvent` serialised via :meth:`WearLedgerEvent.to_dict`.

Schema versioning follows the same pattern as ``restore_point_models``:
:data:`SCHEMA_VERSION` is the current write version and
:data:`SUPPORTED_SCHEMA_VERSIONS` is the read-compatibility set. v1 is the
only version that exists today; the field is recorded so future migrations
can rewrite old lines without losing the original.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping



SCHEMA_VERSION = 1
SUPPORTED_SCHEMA_VERSIONS = frozenset({1})


SESSION_START = "session_start"
SESSION_END = "session_end"
PROFILE_APPLY = "profile_apply"
RP_CAPTURE = "rp_capture"
RP_RESTORE = "rp_restore"
RP_DELETE = "rp_delete"
SLIDER_WRITE = "slider_write"
HEALTH_REPORT = "health_report"
READINESS_CHECK = "readiness_check"
SERVICE_NOTE = "service_note"
MODULE_ASSIGNED = "module_assigned"
MODULE_CHARACTERIZED = "module_characterized"
MODULE_NOTES_UPDATED = "module_notes_updated"
# No longer written; kept so events already in a user's log are still counted.
MODULE_TREND_FLAGGED = "module_trend_flagged"
DIAGNOSTIC_BUNDLE_GENERATED = "diagnostic_bundle_generated"


EVENT_TYPES: tuple[str, ...] = (
    SESSION_START,
    SESSION_END,
    PROFILE_APPLY,
    RP_CAPTURE,
    RP_RESTORE,
    RP_DELETE,
    SLIDER_WRITE,
    HEALTH_REPORT,
    READINESS_CHECK,
    SERVICE_NOTE,
    MODULE_ASSIGNED,
    MODULE_CHARACTERIZED,
    MODULE_NOTES_UPDATED,
    MODULE_TREND_FLAGGED,
    DIAGNOSTIC_BUNDLE_GENERATED,
)


@dataclass(frozen=True)
class WearLedgerEvent:
    """One row in the chronological maintenance log.

    Fields:
        ts: ISO-8601 UTC timestamp with a ``Z`` suffix
            (e.g. ``"2026-05-26T18:42:11Z"``). Matches the restore-point
            timestamp shape so the two log surfaces are mutually readable.
        event_type: One of :data:`EVENT_TYPES`.
        summary: A short one-line string, in the language that was set when it
            was written.
        details: Free-form dict of typed metadata. Always JSON-serialisable;
            the service refuses non-serialisable values.
        schema_version: Always :data:`SCHEMA_VERSION` for newly written
            events; older lines retain whatever value they were written
            with so a future migration can dispatch on it.
    """

    ts: str
    event_type: str
    summary: str
    details: Mapping[str, Any] = field(default_factory=dict)
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts": self.ts,
            "event_type": self.event_type,
            "summary": self.summary,
            "details": dict(self.details),
            "schema_version": self.schema_version,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "WearLedgerEvent":
        ts = payload.get("ts")
        event_type = payload.get("event_type")
        summary = payload.get("summary", "")
        details = payload.get("details", {}) or {}
        schema_version = int(payload.get("schema_version", SCHEMA_VERSION))
        if not isinstance(ts, str) or not isinstance(event_type, str):
            raise ValueError("WearLedgerEvent requires str ts and event_type")
        if not isinstance(details, Mapping):
            raise ValueError("WearLedgerEvent.details must be a mapping")
        return cls(
            ts=ts,
            event_type=event_type,
            summary=str(summary),
            details=dict(details),
            schema_version=schema_version,
        )


__all__ = [
    "DIAGNOSTIC_BUNDLE_GENERATED",
    "EVENT_TYPES",
    "HEALTH_REPORT",
    "MODULE_ASSIGNED",
    "MODULE_CHARACTERIZED",
    "MODULE_NOTES_UPDATED",
    "MODULE_TREND_FLAGGED",
    "PROFILE_APPLY",
    "READINESS_CHECK",
    "RP_CAPTURE",
    "RP_DELETE",
    "RP_RESTORE",
    "SCHEMA_VERSION",
    "SERVICE_NOTE",
    "SESSION_END",
    "SESSION_START",
    "SLIDER_WRITE",
    "SUPPORTED_SCHEMA_VERSIONS",
    "WearLedgerEvent",
]
