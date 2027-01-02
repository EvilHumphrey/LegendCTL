"""Shared structured log-entry type + render helpers.

Used by both ``DeviceService`` (Recent Activity log) and ``DiagnosticsService``
(diagnostics event log). Both stores carry mixed ``str | LogEntry`` values for
backward compatibility with legacy raw-string entries. ``ComposedLogEntry``
keeps a base entry plus localized note keys lazy as well; ``render_log_entry``
and ``render_log_message`` accept every form.

The ``_key``-suffix convention:

    LogEntry(key="log.controller_event", fmt_args={"name_key": "device.summary.source.xinput"})

Format-arg keys ending in ``_key`` whose values are themselves i18n keys are
resolved through ``t()`` before substitution into the parent template, then
passed under the suffix-stripped name. The example above renders as
``t("log.controller_event", name=t("device.summary.source.xinput"))``. This
lets a structured entry nest localized fragments inside another localized
template without callers manually translating both layers up front.

Consolidated here from per-service duplicates; previously the same dataclass
+ helpers lived verbatim in ``device_service.py`` and
``diagnostics_service.py``.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from typing import Any

from zd_app.i18n import t


@dataclass(frozen=True)
class LogEntry:
    timestamp: str
    key: str
    fmt_args: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ComposedLogEntry:
    """One lazy base message plus localized note keys or structured note entries.

    ``timestamp`` is carried independently so a legacy raw-string base can
    still become one timestamped Recent Activity event. A structured base
    normally already owns the same timestamp.
    """

    base: str | LogEntry
    note_keys: tuple[str, ...] = ()
    timestamp: str = ""
    # Keep count-bearing notes structured too, so a later locale render can
    # apply their format arguments instead of freezing translated text early.
    # This stays after ``timestamp`` to preserve the original positional shape.
    note_entries: tuple[LogEntry, ...] = ()
    # Which of the controller's profiles it's about, from 1.
    controller_profile: int | None = None


def in_profile(message: str | LogEntry | ComposedLogEntry, number: int) -> ComposedLogEntry:
    """``message``, saying which of the controller's profiles it's about."""

    if not isinstance(message, ComposedLogEntry):
        timestamp = getattr(message, "timestamp", "") or time.strftime("%H:%M:%S")
        message = ComposedLogEntry(message, timestamp=timestamp)
    return replace(message, controller_profile=number)


def render_log_entry(entry: str | LogEntry | ComposedLogEntry) -> str:
    """Render ``entry`` as ``timestamp + space + localized message``."""
    if isinstance(entry, str):
        return entry
    if isinstance(entry, ComposedLogEntry):
        timestamp = entry.timestamp
        if not timestamp and isinstance(entry.base, LogEntry):
            timestamp = entry.base.timestamp
        message = render_log_message(entry)
        return f"{timestamp}  {message}" if timestamp else message
    return f"{entry.timestamp}  {render_log_message(entry)}"


def render_log_message(entry: str | LogEntry | ComposedLogEntry) -> str:
    """Render the localized message body without the timestamp prefix."""
    if isinstance(entry, str):
        return entry
    if isinstance(entry, ComposedLogEntry):
        parts = [render_log_message(entry.base)]
        parts.extend(t(key) for key in entry.note_keys)
        parts.extend(render_log_message(note) for note in entry.note_entries)
        message = "\n".join(part for part in parts if part)
        if entry.controller_profile is None:
            return message
        # On the first line, because a narrow spot only shows that one.
        first, *rest = message.split("\n")
        first = t("apply.in_profile", number=entry.controller_profile, message=first)
        return "\n".join((first, *rest))
    return t(entry.key, **_render_log_fmt_args(entry.fmt_args))


def _render_log_fmt_args(fmt_args: dict[str, Any]) -> dict[str, Any]:
    """Apply the ``_key``-suffix convention to ``fmt_args`` (see module docstring)."""
    rendered: dict[str, Any] = {}
    for key, value in fmt_args.items():
        if key.endswith("_key") and isinstance(value, str):
            rendered[key.removesuffix("_key")] = t(value)
        else:
            rendered[key] = value
    return rendered
