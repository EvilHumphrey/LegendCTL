"""Module Passport — which stick module is in each side, and what was measured with it.

A controller has two passports (left + right). Each has the name its owner gave the
module, notes, and its Stick Checks, oldest first. Putting in a different module
archives the previous passport as it is.
"""

from __future__ import annotations

from zd_app.services.module_passport.service import (
    ARCHIVE_DIRNAME,
    ModulePassportService,
)


__all__ = [
    "ARCHIVE_DIRNAME",
    "ModulePassportService",
]
