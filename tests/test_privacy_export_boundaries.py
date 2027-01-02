"""Exercise export boundaries with real source files and ZIP serialization."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import zipfile

from zd_app.services.diagnostic_bundle.service import DiagnosticBundleService, _BundleMember
from zd_app.services.module_passport import ModulePassportService


class ExportBoundaryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.service = DiagnosticBundleService(base_dir=self.root / "bundles")

    def export(self, *members):
        """Write these members to a ZIP through the real final boundary."""

        target = self.root / "export.zip"
        members = [_BundleMember(path, text, "report") for path, text in members]
        with patch.object(self.service, "_bundle_members", return_value=members):
            self.assertEqual(self.service.generate_bundle_zip(target), target)
        with zipfile.ZipFile(target) as archive:
            return {name: archive.read(name).decode() for name in archive.namelist()}

    def test_copied_json_decodes_escaped_keys_and_preserves_scalar_types(self):
        raw = {
            r"C:\Users\secretuser\key.json": [{
                "id": r"HID\VID_413D&PID_2104\UNIT-PRIVATE",
                "path": r"C:\Users\secretuser\capture\trace.json",
                "count": 3, "ratio": 0.25, "ready": True, "missing": None,
                "model": "VID_413D&PID_2104", "name": "operator-module-7",
            }]
        }
        # Literal JSON Unicode escapes evade a text-only path scrubber.
        escaped = json.dumps(raw).replace("\\\\", "\\u005c")
        text = self.export(("copied.json", escaped))["copied.json"]
        result = json.loads(text)
        self.assertNotIn("secretuser", text)
        self.assertNotIn("UNIT-PRIVATE", text)
        row = result["key.json"][0]
        self.assertEqual(row["path"], "trace.json")
        self.assertEqual(row["model"], "VID_413D&PID_2104")
        self.assertEqual(row["name"], "operator-module-7")
        self.assertIs(type(row["count"]), int)
        self.assertIs(type(row["ratio"]), float)
        self.assertIs(row["ready"], True)
        self.assertIsNone(row["missing"])

    def test_final_member_filename_collisions_after_sanitation_preserve_target(self):
        # No producer may introduce sanitized ZIP collisions.
        members = [
            _BundleMember(f"copied/VID_413D&PID_2104#{tail}.md", "# Copied\n", "report")
            for tail in ("UNIT-A", "UNIT-B")
        ]
        with patch.object(self.service, "_bundle_members", return_value=members):
            self.assert_failed_export_preserves_target()
            with self.assertRaises(ValueError):
                self.service.preview_bundle_manifest()

    def test_member_filename_instance_tail_removed_and_extension_preserved(self):
        for tail in ("UNIT-PRIVATE", "UNIT`PRIVATE"):
            with self.subTest(tail=tail):
                members = self.service._validated_bundle_members([
                    _BundleMember(f"copied/VID_413D&PID_2104#{tail}.{ext}", text, "report")
                    for ext, text in (("md", "# Copied\n"), ("json", "{}"))
                ])
                self.assertEqual(
                    tuple(member.path for member in members),
                    ("copied/VID_413D&PID_2104.md", "copied/VID_413D&PID_2104.json"),
                )
                self.assertNotIn("PRIVATE", repr(members))

    def assert_failed_export_preserves_target(self):
        for exists in (False, True):
            target = self.root / ("existing.zip" if exists else "missing.zip")
            if exists:
                target.write_bytes(b"original user output")
            self.assertIsNone(self.service.generate_bundle_zip(target))
            if exists:
                self.assertEqual(target.read_bytes(), b"original user output")
            else:
                self.assertFalse(target.exists())

    def test_final_zip_boundary_rejects_unsafe_paths_casefold_and_invalid_text(self):
        # Supply a prospective producer, retaining the real final validation,
        # serialization and ZipFile path. Do not mock the changed boundary.
        cases = [[_BundleMember(path, "{}", "report")] for path in (
            "../outside.json", "health/../outside.json", "/absolute.json",
            r"\rooted.json", r"C:\absolute.json", "C:relative.json",
            "health/file.json:stream", "health//file.json", "health/./file.json",
            "health/CON.json", "health/file.json.", "health/file\x00.json",
        )]
        cases += [
            [_BundleMember("Report.md", "safe", "report"), _BundleMember("report.MD", "safe", "report")],
            [_BundleMember("a.md", "safe", "report"), _BundleMember("a.md/child.md", "safe", "report")],
            [_BundleMember("raw.json", "{bad", "report")],
            [_BundleMember("raw.md", "\ud800", "report")],
            [_BundleMember("raw.json", json.dumps({r"C:\a\same": 1, r"D:\b\same": 2}), "report")],
        ]
        for members in cases:
            with self.subTest(paths=[m.path for m in members]):
                with patch.object(self.service, "_bundle_members", return_value=members):
                    self.assert_failed_export_preserves_target()


class ClipboardBoundaryTests(unittest.TestCase):
    def test_event_copy_uses_sanitized_text_and_preserves_plain_events(self):
        from tests.r2_shell_test_helpers import make_shell
        from tests.test_screens_diagnostics import _DiagnosticsChildWindowRecorder
        from zd_app import i18n
        from zd_app.ui.screens import diagnostics

        i18n.set_locale("en")
        shell = make_shell(settings_service=MagicMock())
        shell.device_service.recent_events = MagicMock(return_value=[
            "Connected successfully", r"HID\VID_413D&PID_2104\UNIT-PRIVATE",
            r"Loaded C:\Users\secretuser\capture\trace.json",
        ])
        with _DiagnosticsChildWindowRecorder():
            diagnostics.build(shell, "content_region")
            buttons = diagnostics.dpg.add_button.call_args_list
            callback = next(c.kwargs["callback"] for c in buttons if c.kwargs.get("label") == i18n.t("diagnostics.event_log.copy"))
            callback()
            copied = diagnostics.dpg.set_clipboard_text.call_args.args[0]
        self.assertIn("Connected successfully", copied)
        self.assertIn("VID_413D&PID_2104", copied)
        self.assertIn("trace.json", copied)
        self.assertNotIn("UNIT-PRIVATE", copied)
        self.assertNotIn("secretuser", copied)


class ReviewedPrivacyBypassTests(unittest.TestCase):
    setUp = ExportBoundaryTests.setUp
    export = ExportBoundaryTests.export

    def test_qualified_instance_tails_removed_from_copied_markdown_and_nested_json(self):
        identifiers = [
            r"\\?\HID#VID_413D&PID_2104&IG_00#PRIVATEHASH#{1234}",
            r"HID\VID_413D&PID_2104&MI_00&Col01\PRIVATEHASH",
            r"USB\VID_413D&PID_2104&REV_0100\PRIVATEHASH",
            r"\\?\hid#vid_413d&pid_2104&mi_00&col01#PRIVATEHASH",
        ]
        for identifier in identifiers:
            with self.subTest(identifier=identifier):
                files = self.export(
                    ("copied.md", identifier),
                    ("copied.json", json.dumps({"nested": [{"device": identifier}]})),
                )
                for member, text in files.items():
                    with self.subTest(member=member):
                        self.assertNotIn("PRIVATEHASH", text)
                        self.assertIn("vid_413d&pid_2104", text.lower())
                parsed = json.loads(files["copied.json"])
                self.assertIn("vid_413d&pid_2104", parsed["nested"][0]["device"].lower())

    def test_qualifier_recognition_keeps_adjacent_ordinary_status(self):
        from zd_app.services.path_scrub import sanitize_shareable_text

        for text in ("VID_413D&PID_2104&status=failed", "VID_413D&PID_2104&status_failed", "ordinary module name"):
            self.assertEqual(sanitize_shareable_text(text), text)

    def test_archive_timestamp_scrubbed_before_filename_derivation(self):
        passports = ModulePassportService(base_dir=self.root / "passports")
        passports.archive_dir.mkdir(parents=True, exist_ok=True)
        source = passports.archive_dir / "archived.json"
        self.service = DiagnosticBundleService(
            base_dir=self.root / "bundles", module_passport_service=passports
        )
        for stamp, expected in (
            (r"C:\Users\SECRETUSER\capture\run.json", "left_stock_run.json_000.json"),
            ("2026-05-26T18:00:00Z", "left_stock_2026-05-26T18_00_00Z_000.json"),
        ):
            with self.subTest(stamp=stamp):
                raw = json.dumps({"side": "left", "module_id": "stock", "assigned_at_utc": stamp, "notes": ""})
                source.write_text(raw, encoding="utf-8")
                manifest = self.service.preview_bundle_manifest()
                with self.subTest(boundary="preview"):
                    self.assertNotIn("SECRETUSER", repr(manifest))
                    self.assertIn("module_passports/archive/" + expected, manifest.member_paths)
                target = self.root / "passport.zip"
                self.assertEqual(self.service.generate_bundle_zip(target), target)
                with zipfile.ZipFile(target) as archive:
                    self.assertEqual(tuple(archive.namelist()), manifest.member_paths)
                    for name in archive.namelist():
                        with self.subTest(boundary="zip", member=name):
                            self.assertNotIn("SECRETUSER", name)
                            self.assertNotIn("SECRETUSER", archive.read(name).decode())
                self.assertEqual(source.read_text(encoding="utf-8"), raw)


class IdentifierCharacterBoundaryTests(unittest.TestCase):
    setUp = ExportBoundaryTests.setUp
    export = ExportBoundaryTests.export

    def test_every_legal_windows_identifier_character_is_consumed_in_tail(self):
        from zd_app.services.path_scrub import sanitize_shareable_text

        # IRP_MN_QUERY_ID: legal characters are 0x21..0x7f except comma.
        for codepoint in range(0x21, 0x80):
            if codepoint == 0x2c:
                continue
            with self.subTest(codepoint=codepoint):
                identifier = "HID\\VID_413D&PID_2104\\UNIT" + chr(codepoint) + "PRIVATE"
                self.assertEqual(sanitize_shareable_text(identifier), r"HID\VID_413D&PID_2104")

    def test_pipe_and_backtick_do_not_leak_through_actual_export_boundaries(self):
        for delimiter in ("|", "`"):
            with self.subTest(delimiter=delimiter):
                identifier = "HID\\VID_413D&PID_2104&IG_00\\UNIT" + delimiter + "PRIVATE"
                # Already-formatted Markdown gets the same privacy priority; a
                # punctuation character is not proof of a boundary.
                files = self.export(
                    ("copied.md", "`" + identifier + "`"),
                    ("copied.json", json.dumps({"nested": [{"id": identifier}]})),
                )
                for name, text in files.items():
                    with self.subTest(boundary=name):
                        self.assertNotIn("PRIVATE", text)
                        self.assertIn("VID_413D&PID_2104", text)

    def test_pipe_and_backtick_do_not_leak_from_a_module_record(self):
        passports = ModulePassportService(base_dir=self.root / "passports")
        for delimiter in ("|", "`"):
            identifier = "HID\\VID_413D&PID_2104&IG_00\\UNIT" + delimiter + "PRIVATE"
            passports.assign("left", identifier, notes=identifier)
        service = DiagnosticBundleService(
            base_dir=self.root / "bundles", module_passport_service=passports
        )
        target = self.root / "module.zip"
        self.assertEqual(service.generate_bundle_zip(target), target)
        with zipfile.ZipFile(target) as archive:
            self.assertEqual(len([n for n in archive.namelist() if "module_passports/" in n]), 2)
            for name in archive.namelist():
                with self.subTest(member=name):
                    self.assertNotIn("PRIVATE", name + archive.read(name).decode())

    def test_real_boundaries_and_unrelated_prose_remain_intact(self):
        from zd_app.services.path_scrub import sanitize_shareable_text

        for separator in (" ", "\t", "\n", ",", "\u0080"):
            with self.subTest(separator=separator):
                text = r"HID\VID_413D&PID_2104\UNIT" + separator + "ordinary status"
                self.assertEqual(sanitize_shareable_text(text), r"HID\VID_413D&PID_2104" + separator + "ordinary status")
        for text in ("ordinary | prose ` code", "VID_413D&PID_2104", "VID_413D&PID_2104&status=failed"):
            self.assertEqual(sanitize_shareable_text(text), text)
