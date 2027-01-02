"""DiagnosticBundleService — aggregate wrapper records into a shareable bundle.

Two entry points:

- :meth:`generate_markdown` returns the rendered Markdown report as a
  string (pure — no file I/O). Used by the UI's "Markdown only" path and
  by every unit test that asserts content / sanitization.
- :meth:`generate_bundle_zip` writes a ZIP file to ``target_path``
  containing the Markdown report plus raw JSON copies of the underlying
  records: module passports (active + archived) with their Stick Checks, and a
  summarized wear-ledger roll-up. The raw wear-ledger
  ``events.jsonl`` is NOT included — only a privacy-conservative summary.

Both calls emit a single wear-ledger event
(:data:`zd_app.services.wear_ledger.models.DIAGNOSTIC_BUNDLE_GENERATED`)
on success.

The service is best-effort at every data-source boundary: missing module
passport → "Not assigned" placeholder; empty wear ledger → all zeroes. Bundle
generation never raises through these holes.

**Share safety.** The on-disk Markdown must not leak absolute paths or
service-note contents. Wear-ledger exports contain aggregate counts only;
the compatibility ``recent_service_notes`` field is always an empty list.
Other free-form values flowing into the report run through the composed
share sanitizer before they are rendered.
"""

from __future__ import annotations

import json
import logging
import re
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

from zd_app.services.diagnostic_bundle.boundary import CLAIM_BOUNDARY_PARAGRAPH
from zd_app.services.markdown_safety import escape_markdown
from zd_app.services.path_scrub import (
    APP_DATA_PLACEHOLDER,
    sanitize_shareable_json,
    sanitize_shareable_text,
)
from zd_app.services.module_passport import ModulePassportService
from zd_app.services.wear_ledger import WearLedgerService
from zd_app.services.wear_ledger.models import (
    DIAGNOSTIC_BUNDLE_GENERATED,
    RP_RESTORE,
    SERVICE_NOTE,
)
from zd_app.storage.module_passport_models import (
    SIDE_LEFT,
    SIDES,
    ModulePassport,
)
from zd_app.storage.stick_check_models import StickRecord
from zd_app.version import __build_commit__, __version__


logger = logging.getLogger(__name__)


BUNDLE_DIRNAME = "diagnostic_bundles"
# APP_DATA_PLACEHOLDER is imported from path_scrub and re-exported here for
# backward compatibility (tests + the package __init__ import it from this
# module).


# Default summary windows / limits.
DEFAULT_WEAR_LEDGER_DAYS = 90


# Format constants the Markdown renderer leans on. Centralised so tests
# that scan for them have a stable anchor.
HEADING_TOP = "# ZD Ultimate Legend - Diagnostic Bundle"
HEADING_CLAIM_BOUNDARY = "## What this is (claim boundary)"
HEADING_HARDWARE = "## Hardware"
HEADING_MODULE_PASSPORTS = "## Stick modules"
HEADING_LIFECYCLE_SUMMARY = "## Event summary"
HEADING_NOT_INCLUDED = "## What was NOT included"


@dataclass(frozen=True)
class DiagnosticBundlePreviewItem:
    """One artifact class surfaced in the pre-export preview."""

    key: str
    count: int
    member_count: int
    member_paths: tuple[str, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DiagnosticBundlePreviewManifest:
    """Share-safe preview of the ZIP bundle before it is written."""

    items: tuple[DiagnosticBundlePreviewItem, ...]
    excluded_items: tuple[DiagnosticBundlePreviewItem, ...]
    member_paths: tuple[str, ...]


@dataclass(frozen=True)
class _BundleMember:
    path: str
    text: str
    class_key: str
    metadata: Mapping[str, Any] = field(default_factory=dict)


def _utc_now_iso(now_fn: Callable[[], datetime]) -> str:
    return now_fn().astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class DiagnosticBundleService:
    """Aggregates wrapper records into a shareable Markdown / ZIP bundle.

    Constructor dependencies are all optional (``None``-tolerant): callers
    that lack a wear ledger or module passport still get a renderable bundle
    with graceful placeholders in the missing sections.

    The service does NOT auto-create the output directory. The caller
    chooses where the bundle is written via :meth:`generate_bundle_zip`'s
    ``target_path``; tests pass a temp dir, the UI integration writes into
    ``<user_data_dir>/diagnostic_bundles/``.
    """

    def __init__(
        self,
        *,
        base_dir: Path,
        module_passport_service: Optional[ModulePassportService] = None,
        wear_ledger: Optional[WearLedgerService] = None,
        app_data_dir: Optional[Path] = None,
        utc_now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._base_dir = Path(base_dir)
        self._module_passport_service = module_passport_service
        self._wear_ledger = wear_ledger
        # ``app_data_dir`` is the wrapper's user-data-dir root (e.g.,
        # %APPDATA%/ZDUltimateLegend). Used by ``_sanitize_path`` to
        # rewrite any absolute path that sits inside the wrapper's own
        # data area with ``<APP_DATA>``. If not provided, sanitization
        # falls back to a name-based heuristic (look for the
        # ``ZDUltimateLegend`` segment in the path).
        self._app_data_dir = (
            Path(app_data_dir) if app_data_dir is not None else None
        )
        self._utc_now = utc_now
        try:
            self._base_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            logger.exception(
                "DiagnosticBundleService: failed to create base_dir %s",
                self._base_dir,
            )
        logger.debug(
            "DiagnosticBundleService ready: base_dir=%s",
            self._base_dir,
        )

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def base_dir(self) -> Path:
        return self._base_dir

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def generate_markdown(
        self,
        *,
        include_archived: bool = True,
        wear_ledger_days: int = DEFAULT_WEAR_LEDGER_DAYS,
        device_identity: Optional[Mapping[str, Any]] = None,
    ) -> str:
        """Render the Markdown report and return it as a string.

        ``device_identity`` is an optional mapping with controller-product /
        firmware / connection / active-slot fields the UI hands in from the
        live device service. When ``None``, the Hardware section renders
        "Unknown" placeholders rather than crashing.
        """

        sections = [
            self._render_header(),
            self._render_claim_boundary(),
            self._render_hardware(device_identity),
            self._render_module_passports(include_archived=include_archived),
            self._render_lifecycle_summary(wear_ledger_days=wear_ledger_days),
            self._render_not_included(),
        ]
        rendered = "\n\n".join(s.rstrip() for s in sections if s) + "\n"
        # Markdown-only export bypasses the ZIP writer, so enforce the same
        # privacy boundary on the completed standalone artifact.
        return self._sanitize_path(rendered)

    def generate_bundle_zip(
        self,
        target_path: Path,
        *,
        include_archived: bool = True,
        wear_ledger_days: int = DEFAULT_WEAR_LEDGER_DAYS,
        device_identity: Optional[Mapping[str, Any]] = None,
    ) -> Optional[Path]:
        """Write a ZIP bundle to ``target_path``. Returns the path on success.

        Layout inside the ZIP::

            report.md
            module_passports/left.json                (if assigned)
            module_passports/right.json               (if assigned)
            module_passports/archive/*.json           (if include_archived)
            wear_ledger_summary.json

        Returns ``None`` if the ZIP write failed; the Markdown render
        itself never raises (only its disk write can fail).
        """

        target_path = Path(target_path)

        try:
            raw_members = self._bundle_members(
                include_archived=include_archived,
                wear_ledger_days=wear_ledger_days,
                device_identity=device_identity,
            )
            # Final share-safety choke. Source-specific sanitizers remain useful
            # for previews, but no raw/new member may bypass this boundary.
            members = self._validated_bundle_members(raw_members)
            from zd_app.storage._output_guards import guarded_output_directory

            with guarded_output_directory(
                target_path.parent,
                target_path.parent,
                allow_fallback=False,
            ) as output:
                with output.open_binary_truncate(target_path.name) as stream:
                    with zipfile.ZipFile(
                        stream,
                        mode="w",
                        compression=zipfile.ZIP_DEFLATED,
                    ) as zf:
                        for member in members:
                            zf.writestr(member.path, member.text)
        except (
            OSError,
            TypeError,
            ValueError,
            RecursionError,
            zipfile.BadZipFile,
        ):
            logger.exception(
                "DiagnosticBundleService: ZIP write failed at %s",
                target_path,
            )
            return None

        return target_path

    def preview_bundle_manifest(
        self,
        *,
        include_archived: bool = True,
        wear_ledger_days: int = DEFAULT_WEAR_LEDGER_DAYS,
        device_identity: Optional[Mapping[str, Any]] = None,
    ) -> DiagnosticBundlePreviewManifest:
        """Return the artifact classes the ZIP writer would include.

        The manifest is built from :meth:`_bundle_members`, the same private
        assembly helper used by :meth:`generate_bundle_zip`, so counts stay tied
        to the actual shareable ZIP path.
        """

        members = self._bundle_members(
            include_archived=include_archived,
            wear_ledger_days=wear_ledger_days,
            device_identity=device_identity,
        )
        return self._preview_manifest_from_members(
            self._validated_bundle_members(members),
            wear_ledger_days=wear_ledger_days,
        )

    def emit_generated_event(
        self,
        *,
        output_filename: str,
        bundle_format: str,
        include_archived: bool,
        wear_ledger_days: int,
    ) -> None:
        """Record a wear-ledger event for a successful bundle generation.

        The output_filename is a basename (no path) so the ledger row
        doesn't leak the user's home path. Callers must extract the
        basename themselves; the service just records what it's given.
        """

        if self._wear_ledger is None:
            return
        summary = f"Diagnostic bundle generated ({bundle_format})"
        try:
            self._wear_ledger.append(
                DIAGNOSTIC_BUNDLE_GENERATED,
                summary=summary,
                details={
                    "format": bundle_format,
                    "output_filename": output_filename,
                    "include_archived": bool(include_archived),
                    "wear_ledger_days": int(wear_ledger_days),
                },
            )
        except Exception:  # noqa: BLE001 — wear ledger never crashes producer
            logger.exception(
                "DiagnosticBundleService: wear_ledger.append failed"
            )

    # ------------------------------------------------------------------
    # Path sanitization
    # ------------------------------------------------------------------

    def _sanitize_path(self, value: Any) -> str:
        """Rewrite absolute-path-shaped strings to a privacy-safe form.

        Delegates to the shared scrubber (:func:`scrub_value`): app-data
        paths collapse to ``<APP_DATA>/<tail>``, the account username after a
        ``Users``/``home`` root is dropped (even when it contains spaces — a
        display-name account like ``C:\\Users\\Jane Doe\\...``), and any other
        absolute path is reduced to its basename. ``None``/empty coerce to
        ``""``; other non-strings via ``str(...)``.
        """

        return sanitize_shareable_text(value)

    def _sanitize_markdown(self, value: Any) -> str:
        return escape_markdown(self._sanitize_path(value))

    # ------------------------------------------------------------------
    # Markdown rendering — individual sections
    # ------------------------------------------------------------------

    def _render_header(self) -> str:
        commit_label = __build_commit__ or "dev"
        return (
            f"{HEADING_TOP}\n"
            f"*Generated: {_utc_now_iso(self._utc_now)}*\n"
            f"*App version: {__version__} ({commit_label})*"
        )

    def _render_claim_boundary(self) -> str:
        return f"{HEADING_CLAIM_BOUNDARY}\n{CLAIM_BOUNDARY_PARAGRAPH}"

    def _render_hardware(self, device_identity: Optional[Mapping[str, Any]]) -> str:
        identity = dict(device_identity) if device_identity else {}
        # These come from the live device service and are not expected to carry
        # paths, but they flow into the shareable report — scrub and Markdown
        # escape defensively so a future path-bearing caller can't leak a home
        # path or alter the rendered report. ``_sanitize_markdown`` returns ""
        # for falsy values, so the ``or "Unknown"`` fallback holds.
        product = self._sanitize_markdown(identity.get("product_string")) or "Unknown"
        firmware = self._sanitize_markdown(identity.get("firmware_version")) or "Unknown"
        firmware_source = self._sanitize_markdown(identity.get("firmware_source"))
        connection = self._sanitize_markdown(identity.get("connection")) or "Unknown"
        slot = identity.get("active_slot")
        slot_label = (
            f"Config {self._sanitize_markdown(slot)}"
            if slot is not None
            else "Unknown"
        )
        if firmware != "Unknown":
            firmware_source_label = {
                "official_app_ui": "Official App UI",
                "protocol": "Controller Protocol",
                "xinput": "XInput",
            }.get(firmware_source, "Not verified")
            firmware = f"{firmware} ({firmware_source_label})"
        lines = [
            HEADING_HARDWARE,
            f"- Controller product string: {product}",
            f"- Firmware: {firmware}",
            f"- Connection: {connection}",
            f"- Active onboard slot: {slot_label}",
        ]
        return "\n".join(lines)

    def _render_module_passports(self, *, include_archived: bool) -> str:
        lines: list[str] = [HEADING_MODULE_PASSPORTS]
        service = self._module_passport_service
        for side in SIDES:
            side_label = "Left" if side == SIDE_LEFT else "Right"
            lines.append(f"### {side_label}")
            passport = service.get(side) if service is not None else None
            if passport is None:
                lines.append("- Not assigned")
                lines.append("")
                continue
            lines.extend(self._render_passport_body(passport))
            lines.append("")

        lines.append("### Earlier stick modules")
        if not include_archived or service is None:
            lines.append(
                "- Not included (they were left out of this export)"
                if not include_archived
                else "- None found"
            )
            return "\n".join(lines)

        archived: list[ModulePassport] = []
        for side in SIDES:
            try:
                archived.extend(service.list_archive(side))
            except Exception:  # noqa: BLE001 — best-effort
                logger.exception(
                    "DiagnosticBundleService: list_archive(%s) raised", side
                )
        if not archived:
            lines.append("- None found")
            return "\n".join(lines)

        # Newest first (already sorted by service); group by side.
        for passport in archived:
            side_label = "Left" if passport.side == SIDE_LEFT else "Right"
            lines.append(
                f"- {side_label}: {self._sanitize_markdown(passport.module_id)} "
                f"(assigned {passport.assigned_at_utc}; Stick Checks: "
                f"{len(passport.checks)}; older 60-second tests: "
                f"{len(passport.fingerprints)})"
            )
        return "\n".join(lines)

    def _render_passport_body(self, passport: ModulePassport) -> list[str]:
        # module_id + notes are operator-assignable freeform text, so they can
        # carry absolute paths (usernames/home dirs). Run them through
        # path scrub + Markdown escaping before they land in shareable report.md.
        lines = [
            f"- Module ID: {self._sanitize_markdown(passport.module_id)}",
            f"- Assigned: {passport.assigned_at_utc}",
            f"- Notes: {self._sanitize_markdown(passport.notes) if passport.notes else '(none)'}",
        ]
        if not passport.checks:
            lines.append("- Stick Checks: (none saved)")
        else:
            latest = passport.checks[-1]
            lines.append(
                f"- Stick Checks: {len(passport.checks)} "
                f"(oldest {passport.checks[0].measured_at_utc}, "
                f"newest {latest.measured_at_utc}). The newest:"
            )
            lines.extend(self._render_stick_record(latest))
        if passport.fingerprints:
            lines.append(
                f"- 60-second tests from older versions: {len(passport.fingerprints)} "
                f"(newest {passport.fingerprints[-1].timestamp_utc}; "
                "their figures are in this module's JSON file)"
            )
        return lines

    @staticmethod
    def _render_stick_record(record: StickRecord) -> list[str]:
        """Measured figures only. What's good depends on the settings and the person."""

        hidden = "exactly 0, as a center deadzone makes it"
        rest, releases, circle, trigger = (
            record.rest, record.releases, record.circle, record.trigger
        )
        settings = record.settings
        known = [
            f"{label} {value}{unit}"
            for label, value, unit in (
                ("polling", settings.polling_hz, " Hz"),
                ("step size", settings.step_size, ""),
                ("center deadzone", settings.center_deadzone, "%"),
                ("outer deadzone", settings.outer_deadzone, "%"),
            )
            if value is not None
        ]
        figures = (
            ("Jitter at rest", rest and (hidden if rest.hidden else f"{rest.jitter:.2f}%")),
            (
                "Spikes at rest",
                rest and not rest.hidden
                and f"{rest.spikes_per_second:.1f} per second, up to {rest.largest_spike:.1f}%",
            ),
            (
                "Off center after letting go",
                releases and (
                    hidden if releases.hidden
                    else f"{releases.average_offset:.1f}% on average, "
                    f"{releases.farthest_offset:.1f}% at most"
                ) + f", {releases.count} times",
            ),
            (
                "Circle",
                circle and f"{circle.average_error:.1f}% average error, "
                f"reaching {circle.shortest_reach:.0f}% to {circle.farthest_reach:.0f}%"
                + (
                    f", leaving out {circle.missing} of {len(circle.outline)} directions "
                    "where the stick didn't get far enough out"
                    if circle.missing else ""
                ),
            ),
            ("Trigger travel", trigger and f"{trigger.lowest:.0f}% to {trigger.highest:.0f}%"),
            ("Settings then", ", ".join(known) or "not read"),
        )
        return [f"    - {label}: {value or 'not measured'}" for label, value in figures]

    def _render_lifecycle_summary(self, *, wear_ledger_days: int) -> str:
        lines = [
            f"{HEADING_LIFECYCLE_SUMMARY}, last {wear_ledger_days} days"
        ]
        summary = self._wear_ledger_summary(wear_ledger_days=wear_ledger_days)
        counts = summary["counts"]
        lines.append(f"- Total sessions: {counts.get('session_start', 0)}")
        lines.append(f"- Total profile applies: {counts.get('profile_apply', 0)}")
        lines.append(f"- Total RP captures: {counts.get('rp_capture', 0)}")
        lines.append(f"- Total RP restores: {counts.get('rp_restore', 0)}")
        lines.append(
            "- Total module assignments: "
            f"{counts.get('module_assigned', 0)}"
        )
        lines.append(
            "- Total module-note edits: "
            f"{counts.get('module_notes_updated', 0)}"
        )
        lines.append(
            f"- Total service notes: {counts.get('service_note', 0)}"
        )
        lines.append(
            "- Total prior diagnostic bundles: "
            f"{counts.get('diagnostic_bundle_generated', 0)}"
        )
        lines.append("- Service-note text and timestamps: excluded (counts only)")
        return "\n".join(lines)

    def _render_not_included(self) -> str:
        return (
            f"{HEADING_NOT_INCLUDED}\n"
            "- Full event-timing log (privacy; only roll-up counts above)\n"
            "- IP addresses or network info (the app has none to begin with)\n"
            "- User home path beyond the "
            f"`{APP_DATA_PLACEHOLDER}` placeholder above\n"
            "- Other Windows processes or system telemetry (the app checks "
            "the running-process list once at startup to detect an active VM, "
            "and keeps nothing from it)"
        )

    # ------------------------------------------------------------------
    # Wear-ledger summary
    # ------------------------------------------------------------------

    def _wear_ledger_summary(self, *, wear_ledger_days: int) -> dict[str, Any]:
        """Build a privacy-conservative roll-up of the wear-ledger window.

        Returned shape::

            {
              "window_days": <int>,
              "counts": { event_type: count, ... },
              "rp_restore_labels": { label: count, ... },
              "recent_service_notes": [],
            }

        Does NOT include full event timing or raw summary lines.
        """

        empty = {
            "window_days": int(wear_ledger_days),
            "counts": {},
            "rp_restore_labels": {},
            "recent_service_notes": [],
        }
        if self._wear_ledger is None:
            return empty
        try:
            since = self._utc_now() - _timedelta_days(wear_ledger_days)
            events = self._wear_ledger.read_events(since=since)
        except Exception:  # noqa: BLE001
            logger.exception(
                "DiagnosticBundleService: read_events failed"
            )
            return empty

        counts: dict[str, int] = {}
        rp_restore_labels: dict[str, int] = {}
        for event in events:
            counts[event.event_type] = counts.get(event.event_type, 0) + 1
            details = event.details or {}
            if event.event_type == RP_RESTORE:
                label = str(details.get("result_label") or details.get("label") or "unknown")
                rp_restore_labels[label] = rp_restore_labels.get(label, 0) + 1
        return {
            "window_days": int(wear_ledger_days),
            "counts": counts,
            "rp_restore_labels": rp_restore_labels,
            # Compatibility field: service-note text and timestamps are local-only.
            "recent_service_notes": [],
        }

    # ------------------------------------------------------------------
    # ZIP helpers
    # ------------------------------------------------------------------

    def _sanitized_passport_dict(self, passport: ModulePassport) -> dict[str, Any]:
        """Return a recursively share-sanitized passport JSON mapping."""

        sanitized = sanitize_shareable_json(passport.to_dict())
        if not isinstance(sanitized, dict):  # defensive schema assertion
            raise TypeError("sanitized passport must remain a mapping")
        return sanitized

    def _sanitize_bundle_member(self, member: _BundleMember) -> _BundleMember:
        """Enforce share-safety on one member at the final ZIP boundary."""

        path = self._sanitize_member_path(member.path)
        if path.casefold().endswith(".json"):
            payload = json.loads(member.text)
            sanitized_payload = sanitize_shareable_json(payload)
            text = json.dumps(
                sanitized_payload,
                indent=2,
                ensure_ascii=False,
                sort_keys=True,
            )
        else:
            text = self._sanitize_path(member.text)
        return _BundleMember(
            path=path,
            text=text,
            class_key=member.class_key,
            metadata=sanitize_shareable_json(member.metadata),
        )

    def _validated_bundle_members(
        self, raw_members: Iterable[_BundleMember]
    ) -> tuple[_BundleMember, ...]:
        """Validate the entire archive before opening or truncating its target.

        ZIP permits duplicate names, but consumers disagree on which wins.
        Reject duplicates using Unicode casefold, including differently cased
        names, for portable extraction on case-insensitive filesystems. Reject
        file/directory prefix conflicts under the same policy.
        """
        members = tuple(self._sanitize_bundle_member(m) for m in raw_members)
        names: set[str] = set()
        for member in members:
            name = member.path.casefold()
            if name in names:
                raise ValueError("duplicate diagnostic bundle member after sanitation")
            names.add(name)
            # ZipFile encodes strings while writing. Validate encoding before
            # opening the output so malformed Unicode cannot truncate it.
            member.path.encode("utf-8")
            member.text.encode("utf-8")
        for name in names:
            parts = name.split("/")
            if any("/".join(parts[:i]) in names for i in range(1, len(parts))):
                raise ValueError("conflicting diagnostic bundle member paths")
        return members

    def _sanitize_member_path(self, value: object) -> str:
        """Sanitize a relative ZIP path; reject unsafe raw and resulting parts.

        Backslashes are path separators for validation, just as on Windows.
        Empty/dot components, drive/ADS colons, controls, Windows reserved
        names and trailing dots/spaces are rejected rather than normalized.
        """
        if not isinstance(value, str):
            raise TypeError("diagnostic bundle member path must be a string")

        def validate(parts: list[str]) -> None:
            reserved = {"con", "prn", "aux", "nul", "conin$", "conout$"}
            reserved.update(f"{prefix}{n}" for prefix in ("com", "lpt") for n in range(1, 10))
            for part in parts:
                if (
                    not part or part in {".", ".."}
                    or part.endswith((".", " "))
                    or any(ord(c) < 32 or ord(c) == 127 for c in part)
                    or any(c in part for c in ':<>"/\\|?*')
                    or part.split(".", 1)[0].casefold() in reserved
                ):
                    raise ValueError("unsafe diagnostic bundle member path")

        raw_parts = value.replace("\\", "/").split("/")
        validate(raw_parts)
        parts: list[str] = []
        for raw_part in raw_parts:
            safe_part = self._sanitize_path(raw_part)
            suffix = Path(raw_part).suffix
            if (
                suffix.casefold() in {".json", ".md"}
                and not safe_part.casefold().endswith(suffix.casefold())
            ):
                safe_part += suffix
            parts.append(safe_part)
        validate(parts)
        return "/".join(parts)

    def _bundle_members(
        self,
        *,
        include_archived: bool,
        wear_ledger_days: int,
        device_identity: Optional[Mapping[str, Any]],
    ) -> list[_BundleMember]:
        markdown = self.generate_markdown(
            include_archived=include_archived,
            wear_ledger_days=wear_ledger_days,
            device_identity=device_identity,
        )
        wear_ledger_summary = self._wear_ledger_summary(
            wear_ledger_days=wear_ledger_days
        )
        counts = wear_ledger_summary.get("counts", {})
        event_count = 0
        if isinstance(counts, Mapping):
            for value in counts.values():
                try:
                    event_count += int(value)
                except (TypeError, ValueError):
                    pass
        service_note_count = 0
        if isinstance(counts, Mapping):
            try:
                service_note_count = int(counts.get(SERVICE_NOTE, 0))
            except (TypeError, ValueError):
                service_note_count = 0

        members: list[_BundleMember] = [
            _BundleMember(
                path="report.md",
                text=markdown,
                class_key="report",
            )
        ]
        members.extend(
            self._module_passport_bundle_members(
                include_archived=include_archived
            )
        )
        members.append(
            _BundleMember(
                path="wear_ledger_summary.json",
                text=json.dumps(
                    wear_ledger_summary,
                    indent=2,
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                class_key="wear_ledger",
                metadata={
                    "window_days": int(wear_ledger_days),
                    "event_count": event_count,
                    "service_note_count": service_note_count,
                },
            )
        )
        return members

    def _preview_manifest_from_members(
        self,
        members: Iterable[_BundleMember],
        *,
        wear_ledger_days: int,
    ) -> DiagnosticBundlePreviewManifest:
        members = tuple(members)
        member_paths = tuple(member.path for member in members)

        report_paths = tuple(
            member.path for member in members if member.class_key == "report"
        )
        module_members = tuple(
            member for member in members if member.class_key == "module_passport"
        )
        active_module_count = sum(
            1 for member in module_members if member.metadata.get("kind") == "active"
        )
        archived_module_count = sum(
            1
            for member in module_members
            if member.metadata.get("kind") == "archived"
        )
        wear_members = tuple(
            member for member in members if member.class_key == "wear_ledger"
        )
        wear_metadata: Mapping[str, Any] = (
            wear_members[0].metadata if wear_members else {}
        )

        items = (
            DiagnosticBundlePreviewItem(
                key="report",
                count=len(report_paths),
                member_count=len(report_paths),
                member_paths=report_paths,
            ),
            DiagnosticBundlePreviewItem(
                key="module_passports",
                count=len(module_members),
                member_count=len(module_members),
                member_paths=tuple(member.path for member in module_members),
                metadata={
                    "active_count": active_module_count,
                    "archived_count": archived_module_count,
                    "check_count": sum(
                        int(member.metadata.get("checks", 0)) for member in module_members
                    ),
                },
            ),
            DiagnosticBundlePreviewItem(
                key="wear_ledger",
                count=len(wear_members),
                member_count=len(wear_members),
                member_paths=tuple(member.path for member in wear_members),
                metadata={
                    "window_days": int(
                        wear_metadata.get("window_days", wear_ledger_days)
                    ),
                    "event_count": int(wear_metadata.get("event_count", 0)),
                    "service_note_count": int(
                        wear_metadata.get("service_note_count", 0)
                    ),
                },
            ),
        )
        excluded_items = (
            DiagnosticBundlePreviewItem(
                key="raw_event_log",
                count=0,
                member_count=0,
            ),
            DiagnosticBundlePreviewItem(
                key="raw_app_logs",
                count=0,
                member_count=0,
            ),
        )
        return DiagnosticBundlePreviewManifest(
            items=items,
            excluded_items=excluded_items,
            member_paths=member_paths,
        )

    def _module_passport_bundle_members(
        self,
        *,
        include_archived: bool,
    ) -> list[_BundleMember]:
        members: list[_BundleMember] = []
        service = self._module_passport_service
        if service is None:
            return members
        for side in SIDES:
            try:
                passport = service.get(side)
            except Exception:  # noqa: BLE001
                logger.exception(
                    "DiagnosticBundleService: passport get(%s) raised", side
                )
                continue
            if passport is None:
                continue
            try:
                members.append(
                    _BundleMember(
                        path=f"module_passports/{side}.json",
                        text=json.dumps(
                            self._sanitized_passport_dict(passport),
                            indent=2,
                            ensure_ascii=False,
                            sort_keys=True,
                        ),
                        class_key="module_passport",
                        metadata={
                            "kind": "active", "side": side, "checks": len(passport.checks)
                        },
                    )
                )
            except (TypeError, ValueError):
                logger.exception(
                    "DiagnosticBundleService: failed to serialize passport (%s)",
                    side,
                )
        if not include_archived:
            return members
        for side in SIDES:
            try:
                archived = service.list_archive(side)
            except Exception:  # noqa: BLE001
                logger.exception(
                    "DiagnosticBundleService: list_archive(%s) raised", side
                )
                continue
            for idx, passport in enumerate(archived):
                try:
                    # Stable, sortable archive filename — uses the passport's
                    # own metadata so the entry order matches the rendered
                    # order in the Markdown.
                    safe_id = _safe_filename_segment(self._sanitize_path(passport.module_id))
                    # Stored timestamps are string-validated, not necessarily
                    # dates. Scrub before filename normalization erases path
                    # separators and makes sensitive components unrecognizable.
                    stamp = _safe_filename_segment(self._sanitize_path(passport.assigned_at_utc))
                    members.append(
                        _BundleMember(
                            path=(
                                f"module_passports/archive/"
                                f"{side}_{safe_id}_{stamp}_{idx:03d}.json"
                            ),
                            text=json.dumps(
                                self._sanitized_passport_dict(passport),
                                indent=2,
                                ensure_ascii=False,
                                sort_keys=True,
                            ),
                            class_key="module_passport",
                            metadata={
                                "kind": "archived", "side": side, "checks": len(passport.checks)
                            },
                        )
                    )
                except (TypeError, ValueError):
                    logger.exception(
                        "DiagnosticBundleService: failed to serialize "
                        "archived passport (%s, idx=%d)",
                        side,
                        idx,
                    )
        return members


# ---------------------------------------------------------------------------
# Module helpers
# ---------------------------------------------------------------------------


_FILENAME_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_filename_segment(value: str) -> str:
    cleaned = _FILENAME_SAFE_RE.sub("_", str(value)).strip("_")
    return cleaned or "unknown"


def _timedelta_days(days: int):
    from datetime import timedelta

    return timedelta(days=max(0, int(days)))


__all__ = [
    "APP_DATA_PLACEHOLDER",
    "BUNDLE_DIRNAME",
    "DEFAULT_WEAR_LEDGER_DAYS",
    "DiagnosticBundlePreviewItem",
    "DiagnosticBundlePreviewManifest",
    "DiagnosticBundleService",
]
