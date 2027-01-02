"""What the event log shows, and where exports may be saved."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from zd_app.services.device_service import DeviceService
from zd_app.services.diagnostics_service import DiagnosticsService, _redact_instance_id
from zd_app.storage import _output_guards


class RedactInstanceIdTests(unittest.TestCase):
    def test_drops_unit_specific_tail_keeps_vid_pid(self) -> None:
        self.assertEqual(
            _redact_instance_id("USB\\VID_413D&PID_2104\\ABC123DEF456"),
            "USB\\VID_413D&PID_2104",
        )
        self.assertEqual(
            _redact_instance_id("HID\\VID_2DC8&PID_3106&MI_02\\7&1a2b3c4d&0&0000"),
            "HID\\VID_2DC8&PID_3106",
        )

    def test_non_pnp_identifiers_pass_through(self) -> None:
        self.assertEqual(_redact_instance_id("xinput-slot-0"), "xinput-slot-0")
        self.assertEqual(_redact_instance_id("unknown"), "unknown")
        self.assertEqual(_redact_instance_id(""), "")
        self.assertEqual(_redact_instance_id(None), "")


class ExportDirectoryTests(unittest.TestCase):
    def test_remote_setting_and_unsafe_default_fail_before_path_lookup(self) -> None:
        root = str(Path.cwd() / "synthetic-root")
        for configured, default in ((r"\\server\share\diagnostics", root), (root, r"\\server\share\app")):
            with self.subTest(configured=configured), patch.dict(os.environ, {"ZDUL_DATA_DIR": default}), patch.object(
                Path, "resolve", side_effect=AssertionError("resolve before admission")
            ), patch.object(Path, "stat", side_effect=AssertionError("stat before admission")), patch.object(
                _output_guards, "_windows_open", side_effect=AssertionError("native open before admission")
            ), self.assertRaises(_output_guards.UnsafeOutputPathError):
                with DiagnosticsService().output_directory(configured):
                    self.fail("admitted")

    def test_dir_inside_user_data_root_is_honored(self) -> None:
        with tempfile.TemporaryDirectory() as data_root:
            with patch.dict(os.environ, {"ZDUL_DATA_DIR": data_root}):
                target = str(Path(data_root) / "diagnostics")
                with DiagnosticsService().output_directory(target) as directory:
                    saved = directory.write_text("report.json", "{}")

            self.assertEqual(saved.parent.resolve(), Path(target).resolve())
            self.assertTrue(saved.exists())

    def test_dir_outside_user_data_root_is_constrained_to_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as data_root, tempfile.TemporaryDirectory() as escape_root:
            with patch.dict(os.environ, {"ZDUL_DATA_DIR": data_root}):
                with DiagnosticsService().output_directory(escape_root) as directory:
                    saved = directory.write_text("report.json", "{}")

            # Nothing was written to the attacker-controlled location...
            self.assertEqual(list(Path(escape_root).iterdir()), [])
            # ...the bundle landed in the safe default subdir under the root.
            self.assertEqual(
                saved.parent.resolve(),
                (Path(data_root) / "diagnostics").resolve(),
            )
            self.assertTrue(saved.exists())


class EventLogRedactionTests(unittest.TestCase):
    """The log on the Diagnostics screen is copied into reports people share."""

    def test_entries_lose_account_names_and_a_units_own_id(self) -> None:
        service = DeviceService(clock=lambda: 0.0)
        # An account name with a space used to leave its first part behind.
        for entry in (
            r"Attempted path: C:\Users\secretuser\AppData\Roaming\ZDUltimateLegend\hidden.json",
            r"Attempted path: C:\Users\Jane Doe\Documents\config.json",
            r"Opened HID\VID_413D&PID_2104&MI_02\UNIT-SERIAL-123",
        ):
            service.log_event(entry)
        service.log_i18n_event(
            "log.diagnostics.open_folder_failed",
            path=r"C:\Users\secretuser\diagnostics", error="gone",
        )

        joined = "\n".join(service.recent_events())

        for private in ("secretuser", "Jane", "Doe", "UNIT-SERIAL-123"):
            self.assertNotIn(private, joined)
        # What's left still says what it was about.
        for kept in ("hidden.json", "config.json", "HID\\VID_413D&PID_2104"):
            self.assertIn(kept, joined)

    def test_the_newest_entries_come_first(self) -> None:
        service = DeviceService(clock=lambda: 0.0)
        for number in range(4):
            service.log_event(f"event {number}")
        self.assertEqual([e[-1] for e in service.recent_events(2)], ["3", "2"])


if __name__ == "__main__":
    unittest.main()
