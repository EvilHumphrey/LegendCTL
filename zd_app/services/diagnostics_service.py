"""Diagnostics service: where exports are saved."""

from __future__ import annotations

import re

from zd_app.storage._output_guards import guarded_output_directory
from zd_app.storage.settings_store import _default_user_data_dir


_PNP_VID_PID_RE = re.compile(
    r"^(?:[^\\]+\\)?VID_[0-9A-Fa-f]{4}&PID_[0-9A-Fa-f]{4}",
    re.IGNORECASE,
)


def _redact_instance_id(identifier: str | None) -> str:
    """Reduce a Windows PnP instance ID to its VID/PID prefix.

    The instance-ID tail is a per-unit hardware fingerprint; the VID/PID
    prefix identifies only the product model (shared across every unit), so it
    is safe to keep in a bundle users are nudged to share. Identifiers without
    a VID/PID (``xinput-slot-N``, ``unknown``) are not unit-stable fingerprints
    and pass through unchanged.
    """
    text = identifier or ""
    match = _PNP_VID_PID_RE.match(text)
    return match.group(0) if match else text


class DiagnosticsService:
    def output_directory(self, output_dir: str):
        """Pin the admitted directory for an export or folder-open dispatch."""
        return guarded_output_directory(output_dir, _default_user_data_dir())
