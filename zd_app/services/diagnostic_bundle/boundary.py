"""Single source of truth for the Diagnostic Bundle claim-boundary text.

The Diagnostic Bundle aggregates records from two wrapper subsystems
(module passports with their Stick Checks, and the wear ledger). The paragraph
below tells a reader what the *combined* artifact can and cannot prove.

The text is intentionally English-only. The bundle is a shareable
evidence artifact; translating the claim-boundary would dilute its
shareability with ZD's (most likely English-speaking) technical contact
path. The UI modal that triggers bundle generation IS localized — only
the report content stays English.

Verbatim, single source of truth, never paraphrased, never split.
"""

from __future__ import annotations


# Long-form claim-boundary paragraph rendered at the top of every bundle.
# Do not paraphrase, do not split, do not localize.
CLAIM_BOUNDARY_PARAGRAPH = (
    "This Diagnostic Bundle aggregates records this Windows app produced "
    "during local use of the controller: Stick Check measurements saved "
    "with each stick module, and a summary of the app's own "
    "event log. Each record reflects only what the app could "
    "observe through Windows HID input reports and the app's own "
    "operations — operator-assigned module IDs and event counts the app "
    "itself emitted, including service-note event counts but not service-note "
    "text. The bundle cannot "
    "prove true USB bus polling rate, firmware correctness, manufacturing "
    "defects, anti-cheat or tournament approval, controller hardware "
    "lineage, or end-to-end input latency. Numeric measurements were "
    "collected on commodity Windows hardware and include OS scheduling, "
    "HID delivery, and app timestamping overhead, so they should be read "
    "as observed app-layer behavior rather than absolute hardware truth."
)


# Short variant for the UI modal footer / confirmation copy.
CLAIM_BOUNDARY_SHORT = (
    "This bundle aggregates local app records (stick modules with "
    "their Stick Checks, a summary of events). It is observational evidence "
    "from this Windows app, not a hardware test or factory-grade audit."
)


__all__ = [
    "CLAIM_BOUNDARY_PARAGRAPH",
    "CLAIM_BOUNDARY_SHORT",
]
