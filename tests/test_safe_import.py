"""Tests for Safe Import: classifier mock, badges, preview flow."""

from __future__ import annotations

import dataclasses
import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import dearpygui.dearpygui as dpg

from tests.r2_shell_test_helpers import covering_snapshot, make_shell
from tests.test_wrapper_profile_import_export import _full_snapshot
from zd_app import i18n
from zd_app.models import WrapperProfile
from zd_app.services._log_entry import render_log_message
from zd_app.services.device_service import DeviceService
from zd_app.services.settings_apply_coordinator import ApplyFailure, ApplyResult
from zd_app.ui import app_shell as app_shell_module
from zd_app.services.settings_service import (
    BackPaddleBinding,
    ButtonMapping,
    ButtonSlot,
    ControllerButtonTarget,
    ControllerSnapshot,
    LightingMode,
    LightingSettings,
    LightingZone,
    MacroSlot,
    MotionMappingMode,
    MotionMappingTarget,
    MotionSettings,
    PaddleStep,
    PollingRate,
    RgbColor,
    SensitivityAnchor,
    StickDeadzones,
    TriggerMode,
    TriggerSettings,
    TriggerVibrationMode,
    VibrationSettings,
)
from zd_app.services.write_verification import all_unverified_outcomes, summarize_field_outcomes
from zd_app.storage.wrapper_profile_store import (
    WrapperProfileError,
    WrapperProfileStore,
    slugify,
)
from zd_app.ui import safe_import_badges
from zd_app.ui.safe_import_badges import BadgeKind
from zd_app.ui import safe_import_model as model
from zd_app.ui.safe_import_model import RiskCategory
from zd_app.ui.screens import safe_import


def _snapshot(**overrides) -> ControllerSnapshot:
    payload = dict(
        polling_rate=PollingRate.HZ_8000,
        vibration=VibrationSettings(15, 15, 15, 15, TriggerVibrationMode.NATIVE),
        deadzones=StickDeadzones(5, 5, 95, 95),
        axis_inversion_left=None,
        axis_inversion_right=None,
        sensitivity_left=None,
        sensitivity_right=None,
        trigger_left=TriggerSettings(0, 100, TriggerMode.SHORT),
        trigger_right=None,
        # 01 00 TT controller-button remap (TT=0x10 -> B); the codec now
        # validates this shape at decode, so the fixture uses a real target.
        button_bindings={ButtonSlot.A: ButtonMapping(0x01, 0x00, 0x10)},
        lighting_zones={},
    )
    payload.update(overrides)
    return ControllerSnapshot(**payload)


def _export_dict(name="Apex Feel", **snap_overrides) -> dict:
    return WrapperProfile(name=name, snapshot=_snapshot(**snap_overrides)).to_dict()


# A valid monotonic 8-anchor curve (1.2.9 / fw-1.24 cat-0x86 shape). The codec
# range-checks x/y as percents; curve-shape semantics live in the apply path.
_ANCHORS_8 = tuple(
    SensitivityAnchor(x=x, y=y)
    for x, y in (
        (0, 5), (14, 20), (29, 35), (43, 50), (57, 65), (71, 80), (86, 90), (100, 100),
    )
)


class ClassifierTests(unittest.TestCase):
    def setUp(self) -> None:
        i18n._loaded.clear()
        i18n._reverse_en.clear()
        i18n.set_locale("en")

    def test_happy_path_buckets_categories(self) -> None:
        result = model.classify_import(_export_dict(), existing_names=set())
        self.assertTrue(result.ok)
        cats = {c.value: [fc.key for fc in v] for c, v in result.categories.items()}
        self.assertIn("polling_rate", cats["device"])
        self.assertIn("deadzones", cats["feel"])
        self.assertIn("vibration", cats["cosmetic"])
        self.assertIn("button_bindings", cats["layout"])

    def test_macros_keys_and_combos_are_really_left_out(self) -> None:
        raw = _export_dict(
            back_paddle_bindings={
                MacroSlot.M1: BackPaddleBinding.from_steps((PaddleStep(0x04, 9, 9, keyboard=True),)),
                MacroSlot.M2: BackPaddleBinding(ControllerButtonTarget.A),
            },
            button_bindings={
                ButtonSlot.A: ButtonMapping(0x02, 0x00, 0x04),
                ButtonSlot.B: ButtonMapping(0x01, 0x16, 0x11),
                ButtonSlot.X: ButtonMapping(0x01, 0x00, 0x10),
            },
        )
        result = model.classify_import(raw, existing_names=set())
        self.assertTrue(result.ok)
        self.assertEqual(len(result.unknown_fields), 3)
        for snapshot in (
            result.profile.snapshot,
            model.filtered_snapshot(result.profile.snapshot, set(RiskCategory)),
        ):
            self.assertEqual(set(snapshot.button_bindings), {ButtonSlot.X})
            self.assertEqual(set(snapshot.back_paddle_bindings), {MacroSlot.M2})

    def test_automation_fields_blocked_and_discarded(self) -> None:
        raw = _export_dict()
        raw["turbo_enabled"] = True
        raw["snapshot"]["macro_binding"] = {"keys": [1, 2, 3]}
        result = model.classify_import(raw, existing_names=set())

        self.assertTrue(result.ok)  # valid core profile, automation just blocked
        self.assertEqual(result.audit.blocked_automation_count, 2)
        self.assertIn("turbo_enabled", result.blocked_fields)
        self.assertIn("macro_binding", result.blocked_fields)
        # Discarded: the saved profile round-trips without automation payload.
        round_tripped = result.profile.to_dict()
        self.assertNotIn("turbo_enabled", round_tripped)
        self.assertNotIn("macro_binding", json.dumps(round_tripped))

    def test_automation_keys_never_reach_saved_json_or_write_payload(self) -> None:
        # End-to-end security invariant: even automation keys named to BYPASS the
        # classifier (``myturbo`` — 'turbo' is mid-token; ``weird.rapid`` — and a
        # ``turbo_enabled`` nested in a VALID button binding) are stripped by the
        # deny-by-default codec, so NONE of them appear in the saved profile JSON
        # and the persisted button mapping carries only the three allowlisted
        # keys. The codec — not the classifier — is the real boundary.
        raw = _export_dict()
        raw["myturbo"] = {"keys": [1, 2, 3]}
        raw["weird.rapid"] = True
        raw["snapshot"]["auto_fire_extra"] = [1, 2, 3]
        slot_key = next(iter(raw["snapshot"]["button_bindings"]))
        raw["snapshot"]["button_bindings"][slot_key]["turbo_enabled"] = True

        result = model.classify_import(raw, existing_names=set())
        self.assertTrue(result.ok)  # valid core profile still imports
        self.assertIsNotNone(result.profile)

        # classify_import -> filtered_snapshot -> WrapperProfile.to_dict: the
        # exact JSON that would be persisted for this import.
        selected = {
            RiskCategory.FEEL,
            RiskCategory.LAYOUT,
            RiskCategory.COSMETIC,
            RiskCategory.DEVICE,
        }
        snap = model.filtered_snapshot(result.profile.snapshot, selected)
        saved = WrapperProfile(name="x", snapshot=snap).to_dict()
        saved_json = json.dumps(saved)
        for forbidden in (
            "myturbo",
            "weird.rapid",
            "auto_fire_extra",
            "turbo_enabled",
            "turbo",
            "macro",
        ):
            self.assertNotIn(forbidden, saved_json)

        # The persisted button mappings carry only the allowlisted target bytes.
        for mapping in saved["snapshot"]["button_bindings"].values():
            self.assertEqual(set(mapping), {"target_kind", "target_low", "target_value"})

    def test_safety_sensitive_keys_blocked_not_counted_as_automation(self) -> None:
        raw = _export_dict()
        raw["script"] = "do_evil()"
        raw["snapshot"]["hid_raw"] = "deadbeef"
        result = model.classify_import(raw, existing_names=set())
        self.assertIn("script", result.blocked_fields)
        self.assertIn("hid_raw", result.blocked_fields)
        self.assertEqual(result.audit.blocked_automation_count, 0)

    def test_unknown_harmless_metadata_ignored_with_warning(self) -> None:
        raw = _export_dict()
        raw["author"] = "someone"
        raw["snapshot"]["notes"] = "hello"
        result = model.classify_import(raw, existing_names=set())
        self.assertIn("author", result.unknown_fields)
        self.assertIn("notes", result.unknown_fields)

    def test_surrogate_foreign_field_names_are_utf8_safe_before_rendering(self) -> None:
        # Model-only contract: malformed scalar values must never reach native
        # UI text. Exercise parsed JSON without opening a viewport or rendering.
        for surrogate in ("\ud800", "\udfff"):
            for stem, blocked, automation_count in (
                ("shell", True, 0), ("macro", True, 1), ("notes", False, 0),
            ):
                for in_snapshot in (False, True):
                    with self.subTest(surrogate=repr(surrogate), stem=stem, snapshot=in_snapshot):
                        raw = _export_dict()
                        target = raw["snapshot"] if in_snapshot else raw
                        target[stem + surrogate] = "foreign value must be discarded"
                        result = model.classify_import(
                            json.loads(json.dumps(raw)), existing_names=set(),
                        )
                        self.assertTrue(result.ok)
                        for name in (
                            result.blocked_fields + result.unknown_fields
                            + result.audit.blocked_field_names
                        ):
                            name.encode("utf-8")
                        display = stem + f"\\u{ord(surrogate):04x}"
                        self.assertEqual(result.blocked_fields, [display] if blocked else [])
                        self.assertEqual(result.unknown_fields, [] if blocked else [display])
                        self.assertEqual(result.audit.blocked_field_names, result.blocked_fields)
                        self.assertEqual(result.blocked_automation_count, automation_count)
                        self.assertNotIn("foreign value", json.dumps(result.profile.to_dict()))

    def test_nested_surrogate_field_paths_are_safe_in_preview_and_audit(self) -> None:
        raw = _export_dict()
        raw["notes\ud800"] = [{"shell\udfff": "foreign value must be discarded"}]
        result = model.classify_import(raw, existing_names=set())
        for name in result.blocked_fields + result.unknown_fields + result.audit.blocked_field_names:
            name.encode("utf-8")
        self.assertEqual(result.blocked_fields, [r"notes\ud800[0].shell\udfff"])
        self.assertEqual(result.audit.blocked_field_names, result.blocked_fields)
        self.assertEqual(result.unknown_fields, [r"notes\ud800"])
        self.assertNotIn("foreign value", json.dumps(result.profile.to_dict()))

    def test_valid_unicode_foreign_field_names_are_preserved(self) -> None:
        raw = _export_dict()
        for key in ("shell配置", "shell프로필", "shell\U00020000", "notes😀"):
            raw["snapshot"][key] = "foreign value must be discarded"
        result = model.classify_import(json.loads(json.dumps(raw)), existing_names=set())
        self.assertTrue(result.ok)
        self.assertEqual(result.blocked_fields, ["shell配置", "shell프로필", "shell\U00020000"])
        self.assertEqual(result.audit.blocked_field_names, result.blocked_fields)
        self.assertEqual(result.unknown_fields, ["notes😀"])
        for name in result.blocked_fields + result.unknown_fields:
            name.encode("utf-8")
        self.assertNotIn("foreign value", json.dumps(result.profile.to_dict()))

    def test_hard_fail_non_object_root(self) -> None:
        result = model.classify_import([1, 2, 3], existing_names=set())
        self.assertFalse(result.ok)
        self.assertEqual(result.error_key, "safe_import.error.not_object")

    def test_hard_fail_bad_schema_version(self) -> None:
        raw = _export_dict()
        raw["schema_version"] = 999
        result = model.classify_import(raw, existing_names=set())
        self.assertFalse(result.ok)
        self.assertEqual(result.error_key, "safe_import.error.schema")

    def test_hard_fail_out_of_range_value(self) -> None:
        raw = _export_dict()
        raw["snapshot"]["deadzones"]["left_center"] = 250  # percent > 100
        result = model.classify_import(raw, existing_names=set())
        self.assertFalse(result.ok)
        self.assertEqual(result.error_key, "safe_import.error.invalid")

    def test_generated_name_uniquified_and_sanitized(self) -> None:
        raw = _export_dict(name="A\x00pex\x1f")
        result = model.classify_import(raw, existing_names={"Apex"})
        self.assertNotIn("\x00", result.generated_name)
        self.assertEqual(result.generated_name, "Apex (2)")
        self.assertEqual(result.audit.generated_profile_id, "apex-2")

    def test_blank_generated_name_uses_each_locale_default(self) -> None:
        self.addCleanup(i18n.set_locale, "en")
        for locale in ("en", "zh-CN", "ko"):
            with self.subTest(locale=locale):
                i18n.set_locale(locale)
                result = model.classify_import(
                    _export_dict(name="\x00\n\x1f"),
                    existing_names=set(),
                )
                self.assertEqual(
                    result.generated_name,
                    i18n.t("safe_import.default_name"),
                )

    def test_localized_blank_generated_name_is_uniquified(self) -> None:
        self.addCleanup(i18n.set_locale, "en")
        for locale in ("en", "zh-CN", "ko"):
            with self.subTest(locale=locale):
                i18n.set_locale(locale)
                localized_default = i18n.t("safe_import.default_name")
                result = model.classify_import(
                    _export_dict(name="\x00\n\x1f"),
                    existing_names={localized_default},
                )
                self.assertEqual(
                    result.generated_name,
                    f"{localized_default} (2)",
                )

    def test_filtered_snapshot_clears_unselected_device(self) -> None:
        result = model.classify_import(_export_dict(), existing_names=set())
        selected = {RiskCategory.FEEL, RiskCategory.LAYOUT, RiskCategory.COSMETIC}
        snap = model.filtered_snapshot(result.profile.snapshot, selected)
        self.assertIsNone(snap.polling_rate)  # device cleared
        self.assertIsNotNone(snap.deadzones)  # feel kept

    def test_trigger_preview_is_split_between_feel_and_layout(self) -> None:
        result = model.classify_import(_export_dict(), existing_names=set())
        feel = {change.key for change in result.categories[RiskCategory.FEEL]}
        layout = {change.key for change in result.categories[RiskCategory.LAYOUT]}
        self.assertIn("trigger_left.range", feel)
        self.assertIn("trigger_left.mode", layout)
        self.assertNotIn("trigger_left", feel | layout)

    def test_trigger_is_retained_only_when_both_categories_are_selected(self) -> None:
        original = _snapshot()
        cases = (
            ({RiskCategory.FEEL, RiskCategory.LAYOUT}, True),
            ({RiskCategory.FEEL}, False),
            ({RiskCategory.LAYOUT}, False),
            (set(), False),
        )
        for selected, retained in cases:
            with self.subTest(selected={category.value for category in selected}):
                filtered = model.filtered_snapshot(original, selected)
                if retained:
                    self.assertEqual(filtered.trigger_left, original.trigger_left)
                else:
                    self.assertIsNone(filtered.trigger_left)

    def test_trigger_current_value_accessor_handles_split_fields(self) -> None:
        serialized = model.snapshot_to_dict(_snapshot())
        self.assertEqual(
            model.current_field_value(serialized, "trigger_left.range"),
            {"range_min": 0, "range_max": 100},
        )
        self.assertEqual(
            model.current_field_value(serialized, "trigger_left.mode"),
            TriggerMode.SHORT.value,
        )
        self.assertEqual(
            model.summarize_value("trigger_left.mode", TriggerMode.SHORT.value),
            i18n.t("controller.choice.trigger_mode.short"),
        )

    def test_effective_audit_categories_exclude_omitted_trigger_only_fields(self) -> None:
        trigger_only = _snapshot(
            polling_rate=None,
            vibration=None,
            deadzones=None,
            button_bindings={},
        )
        result = model.classify_import(
            WrapperProfile(name="Trigger only", snapshot=trigger_only).to_dict(),
            existing_names=set(),
        )
        effective = model.filtered_snapshot(trigger_only, {RiskCategory.FEEL})
        self.assertEqual(
            model.retained_categories(effective, result.categories),
            set(),
        )


class Sensitivity8PointImportTests(unittest.TestCase):
    """The 8-point curves must ride the full Safe Import surface.

    The keys were known to the classifier but missing
    from the UI's ``SNAPSHOT_FIELD_CATEGORY``, so imported curves produced no
    preview row (R1) and survived FEEL deselection in ``filtered_snapshot``
    (R2) — unreviewed curve data could reach the device.
    """

    def setUp(self) -> None:
        i18n._loaded.clear()
        i18n._reverse_en.clear()
        i18n.set_locale("en")

    def test_imported_8point_curve_produces_feel_row(self) -> None:
        # R1: an import carrying 8 anchors gets a visible FEEL diff row.
        raw = _export_dict(sensitivity_left_8point=_ANCHORS_8)
        result = model.classify_import(raw, existing_names=set())

        self.assertTrue(result.ok)
        feel_rows = {fc.key: fc for fc in result.categories.get(RiskCategory.FEEL, [])}
        self.assertIn("sensitivity_left_8point", feel_rows)
        row = feel_rows["sensitivity_left_8point"]
        self.assertEqual(row.label_key, "safe_import.field.sensitivity_left_8point")
        self.assertEqual(len(row.imported_value), 8)
        self.assertNotIn("sensitivity_left_8point", result.unknown_fields)

    def test_filtered_snapshot_clears_8point_when_feel_deselected(self) -> None:
        # R2: deselecting FEEL clears the curves — they are neither saved nor
        # applied. This is the assertion that fails without the map fix.
        snap = _snapshot(
            sensitivity_left_8point=_ANCHORS_8,
            sensitivity_right_8point=_ANCHORS_8,
        )
        cleared = model.filtered_snapshot(snap, {RiskCategory.LAYOUT})
        self.assertIsNone(cleared.sensitivity_left_8point)
        self.assertIsNone(cleared.sensitivity_right_8point)

    def test_filtered_snapshot_preserves_8point_when_feel_selected(self) -> None:
        # R3: keeping FEEL selected keeps the curves intact.
        snap = _snapshot(
            sensitivity_left_8point=_ANCHORS_8,
            sensitivity_right_8point=_ANCHORS_8,
        )
        kept = model.filtered_snapshot(snap, {RiskCategory.FEEL})
        self.assertEqual(kept.sensitivity_left_8point, snap.sensitivity_left_8point)
        self.assertEqual(kept.sensitivity_right_8point, snap.sensitivity_right_8point)

    def test_summarize_8point_value_uses_point_count_form(self) -> None:
        serialized = [{"x": a.x, "y": a.y} for a in _ANCHORS_8]
        self.assertEqual(
            model.summarize_value("sensitivity_left_8point", serialized),
            i18n.t("safe_import.value.points", count=8),
        )


class PrepareImportGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        i18n._loaded.clear()
        i18n.set_locale("en")
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(self, name: str, text: str) -> str:
        path = self.dir / name
        path.write_text(text, encoding="utf-8")
        return str(path)

    def test_missing_file_unreadable(self) -> None:
        result = model.prepare_import(str(self.dir / "nope.json"), existing_names=set())
        self.assertFalse(result.ok)
        self.assertEqual(result.error_key, "safe_import.error.unreadable")

    def test_invalid_json(self) -> None:
        path = self._write("bad.json", "{ not json")
        result = model.prepare_import(path, existing_names=set())
        self.assertFalse(result.ok)
        self.assertEqual(result.error_key, "safe_import.error.invalid_json")

    def test_invalid_utf8_is_invalid_json(self) -> None:
        # A byte sequence that is not UTF-8 is reported as an invalid file,
        # not raised out of the scan callback. read_guarded_text decodes
        # strictly, and prepare_import maps the UnicodeDecodeError. (An earlier
        # reader had this case; that reader was retired by LegendCTL PR #18 and the
        # case re-added 2026-10-17 against read_guarded_text.)
        path = self.dir / "bad-utf8.json"
        path.write_bytes(b'{"name": "\xff"}')
        result = model.prepare_import(str(path), existing_names=set())
        self.assertFalse(result.ok)
        self.assertEqual(result.error_key, "safe_import.error.invalid_json")

    def test_too_deep_rejected_before_parse(self) -> None:
        deep = "[" * 70 + "]" * 70
        path = self._write("deep.json", deep)
        result = model.prepare_import(path, existing_names=set())
        self.assertFalse(result.ok)
        self.assertEqual(result.error_key, "safe_import.error.too_deep")

    def test_oversize_rejected(self) -> None:
        path = self._write("big.json", "0" * (model.MAX_IMPORT_BYTES + 1))
        result = model.prepare_import(path, existing_names=set())
        self.assertFalse(result.ok)
        self.assertEqual(result.error_key, "safe_import.error.too_large")

    def test_unc_source_is_unreadable_before_filesystem_probe(self) -> None:
        with (
            patch.object(Path, "open", side_effect=AssertionError("opened remote path")),
            patch.object(Path, "stat", side_effect=AssertionError("statted remote path")),
        ):
            result = model.prepare_import(
                r"\\server\share\incoming.json", existing_names=set()
            )

        self.assertFalse(result.ok)
        self.assertEqual(result.error_key, "safe_import.error.unreadable")

    def test_mapped_drive_is_unreadable_before_filesystem_probe(self) -> None:
        with (
            patch(
                "zd_app.storage._import_guards._get_windows_drive_type",
                return_value=4,
            ),
            patch.object(Path, "open", side_effect=AssertionError("opened remote path")),
            patch.object(Path, "stat", side_effect=AssertionError("statted remote path")),
        ):
            result = model.prepare_import(r"Z:\incoming.json", existing_names=set())

        self.assertFalse(result.ok)
        self.assertEqual(result.error_key, "safe_import.error.unreadable")

    def test_happy_path_sets_source_filename(self) -> None:
        path = self._write("apex.json", json.dumps(_export_dict()))
        result = model.prepare_import(path, existing_names=set())
        self.assertTrue(result.ok)
        self.assertEqual(result.audit.source_filename, "apex.json")

    def test_escaped_surrogate_name_previews_and_saves_the_localized_fallback(self) -> None:
        self.addCleanup(i18n.set_locale, "en")
        for locale in ("en", "zh-CN", "ko"):
            i18n.set_locale(locale)
            fallback = i18n.t("safe_import.default_name")
            for name in ("\ud800配置", "프로필\udfff", "Apex\ud800", "\ud800"):
                with self.subTest(locale=locale, name=repr(name)):
                    path = self._write("incoming.json", json.dumps(_export_dict(name=name)))
                    result = model.prepare_import(path, existing_names={fallback})
                    self.assertTrue(result.ok)
                    self.assertEqual(result.generated_name, f"{fallback} (2)")
                    self.assertEqual(result.audit.generated_profile_id, slugify(result.generated_name))
                    with tempfile.TemporaryDirectory() as directory:
                        store = WrapperProfileStore(directory)
                        profile = WrapperProfile(result.generated_name, result.profile.snapshot)
                        saved = store.save_new(profile)
                        self.assertEqual(saved.stem, result.audit.generated_profile_id)
                        self.assertEqual(store.load(result.generated_name).name, result.generated_name)
                        saved.read_text(encoding="utf-8").encode("utf-8")


class BadgeLogicTests(unittest.TestCase):
    def setUp(self) -> None:
        i18n._loaded.clear()
        i18n.set_locale("en")

    def test_a_profile_that_presses_by_itself_has_no_such_badge(self) -> None:
        for binding, badges in (
            (BackPaddleBinding(ControllerButtonTarget.A, press_ms=50), [BadgeKind.NO_AUTOMATION]),
            (BackPaddleBinding(ControllerButtonTarget.A, gap_ms=5), []),
            (BackPaddleBinding.from_steps((PaddleStep(0x04, 9, 9, keyboard=True),)), []),
        ):
            with self.subTest(binding=binding):
                paddles = {MacroSlot.M1: BackPaddleBinding(None), MacroSlot.M2: binding}
                snapshot = _snapshot(polling_rate=None, back_paddle_bindings=paddles)
                profile = WrapperProfile(name="x", snapshot=snapshot)
                result = SimpleNamespace(
                    ok=True, profile=profile, has_automation=False, has_device_changes=False,
                    needs_review=False, unknown_fields=[],
                )
                self.assertEqual(
                    BadgeKind.NO_AUTOMATION in safe_import_badges.badges_for_import_result(result),
                    bool(badges),
                )

    def test_import_result_badges_full_set(self) -> None:
        raw = _export_dict()
        raw["turbo"] = True
        raw["author"] = "z"
        result = model.classify_import(raw, existing_names=set())
        kinds = safe_import_badges.badges_for_import_result(result)
        self.assertIn(BadgeKind.AUTOMATION_BLOCKED, kinds)
        self.assertIn(BadgeKind.NO_AUTOMATION, kinds)  # saved profile is clean
        self.assertIn(BadgeKind.DEVICE_SETTINGS, kinds)  # polling present
        self.assertIn(BadgeKind.NEEDS_REVIEW, kinds)  # unknown author ignored


# An untranslated i18n key renders as "[some.dotted.key]"; badge chips like
# "[ No Automation ]" (spaces, capitals) must not match.
_KEY_PLACEHOLDER = re.compile(r"\[[a-z][a-z0-9_]*(?:\.[a-z0-9_]+)+\]")


class _DpgTestCase(unittest.TestCase):
    def setUp(self) -> None:
        i18n._loaded.clear()
        i18n._reverse_en.clear()
        i18n.set_locale("en")
        dpg.create_context()

    def tearDown(self) -> None:
        dpg.destroy_context()

    def _full_ui(self, shell) -> None:
        shell._setup_theme()
        shell._build_ui()

    def _assert_no_placeholders(self, root) -> None:
        bad = [lbl for lbl in self._labels(root) if _KEY_PLACEHOLDER.search(lbl)]
        self.assertEqual(bad, [], f"Untranslated keys in {root}: {bad}")

    def _labels(self, root) -> list[str]:
        labels: list[str] = []
        stack = [root]
        while stack:
            item = stack.pop()
            label = dpg.get_item_label(item)
            value = dpg.get_value(item) if dpg.get_item_type(item) == "mvAppItemType::mvText" else None
            if label:
                labels.append(str(label))
            if value:
                labels.append(str(value))
            for slot in range(4):
                stack.extend(dpg.get_item_children(item, slot) or [])
        return labels

    def _scan(self, shell, raw) -> None:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "p.json"
            path.write_text(json.dumps(raw), encoding="utf-8")
            shell.open_safe_import()
            dpg.set_value(safe_import.PATH_INPUT, str(path))
            shell.safe_import_scan_path()


class OldButtonNamesWindowTests(_DpgTestCase):
    def test_the_window_shows_what_to_check_with_or_without_failures(self) -> None:
        failure = ApplyFailure(setting_label="vibration", error="write failed", is_transient=True)
        checked = all_unverified_outcomes(
            ["vibration"], _snapshot(), ApplyResult(), reason="not read"
        )
        for failed in ([], [failure]):
            for verification in (None, summarize_field_outcomes(checked)):
                for slots in ((), ("LM", "M1")):
                    with self.subTest(failed=failed, read=verification is not None, slots=slots):
                        shell = make_shell(settings_service=MagicMock())
                        shell._dpg_context_ready = True
                        shell._last_apply_result = ApplyResult(
                            failed=list(failed),
                            readback_verification=verification,
                            maybe_renamed_paddles=slots,
                        )
                        shell._show_apply_failure_modal(shell._last_apply_result)
                        shown = bool(failed or verification or slots)
                        self.assertEqual(dpg.does_item_exist("apply_failure_modal"), shown)
                        if not shown:
                            continue
                        labels = self._labels("apply_failure_modal")
                        note = i18n.t("apply.result.old_button_names", slots="LM, M1")
                        self.assertEqual(note in labels, bool(slots))
                        self.assertEqual(i18n.t("apply.retry_failed_button") in labels, bool(failed))
                        self.assertIn(i18n.t("apply.dismiss_button"), labels)
                        dpg.delete_item("apply_failure_modal")


class PreviewRenderTests(_DpgTestCase):
    def test_file_select_modal_renders_without_placeholders(self) -> None:
        shell = make_shell(settings_service=MagicMock())
        shell.open_safe_import()
        self.assertTrue(dpg.does_item_exist(safe_import.FILE_MODAL))
        self._assert_no_placeholders(safe_import.FILE_MODAL)

    def test_preview_renders_summary_checklist_diff(self) -> None:
        shell = make_shell(settings_service=MagicMock())
        self._scan(shell, _export_dict())
        self.assertTrue(dpg.does_item_exist(safe_import.PREVIEW_MODAL))
        self.assertTrue(dpg.does_item_exist("safe_import_summary_card"))
        self.assertTrue(dpg.does_item_exist("safe_import_diff_region"))
        self.assertTrue(dpg.does_item_exist("safe_import_raw_json"))
        self.assertTrue(dpg.does_item_exist("safe_import_save_new_button"))
        self._assert_no_placeholders(safe_import.PREVIEW_MODAL)

    def test_safety_only_fields_are_disclosed_before_save_in_each_locale(self) -> None:
        self.addCleanup(i18n.set_locale, "en")
        for locale in ("en", "zh-CN", "ko"):
            with self.subTest(locale=locale):
                shell = make_shell(settings_service=MagicMock())
                i18n.set_locale(locale)
                raw = _export_dict()
                raw["shell"] = "foreign payload must never be shown"
                raw["snapshot"]["hid_raw"] = "foreign payload must never be shown"
                self._scan(shell, raw)
                result = shell._safe_import_result
                self.assertTrue(result.ok)
                self.assertFalse(result.has_automation)
                self.assertEqual(result.unknown_fields, [])
                summary = self._labels("safe_import_summary_card")
                self.assertIn(i18n.t("safe_import.summary.blocked_fields", count=2), summary)
                diff = "\n".join(self._labels("safe_import_diff_region"))
                self.assertIn("shell", diff)
                self.assertIn("hid_raw", diff)
                self.assertNotIn("foreign payload", diff)
                self.assertNotIn("foreign payload", json.dumps(result.profile.to_dict()))
                self._assert_no_placeholders(safe_import.PREVIEW_MODAL)
                safe_import.close_modals()

    def test_preview_renders_8point_row_without_placeholders(self) -> None:
        # End-to-end: an imported 8-point curve renders a labeled diff row
        # (i18n key resolves; no "[safe_import.field...]" placeholder).
        shell = make_shell(settings_service=MagicMock())
        self._scan(shell, _export_dict(sensitivity_left_8point=_ANCHORS_8))
        self.assertTrue(dpg.does_item_exist(safe_import.PREVIEW_MODAL))
        joined = "\n".join(self._labels(safe_import.PREVIEW_MODAL))
        self.assertIn(i18n.t("safe_import.field.sensitivity_left_8point"), joined)
        self._assert_no_placeholders(safe_import.PREVIEW_MODAL)

    def test_trigger_split_and_omission_copy_render_in_each_locale(self) -> None:
        self.addCleanup(i18n.set_locale, "en")
        for locale in ("en", "zh-CN", "ko"):
            with self.subTest(locale=locale):
                i18n.set_locale(locale)
                shell = make_shell(settings_service=MagicMock())
                self._scan(shell, _export_dict())
                joined = "\n".join(self._labels(safe_import.PREVIEW_MODAL))
                self.assertIn(i18n.t("safe_import.field.trigger_left.range"), joined)
                self.assertIn(i18n.t("safe_import.field.trigger_left.mode"), joined)
                self.assertIn(i18n.t("safe_import.diff.trigger_pair_omission"), joined)
                self._assert_no_placeholders(safe_import.PREVIEW_MODAL)
                safe_import.close_modals()

    def test_preview_motion_row_carries_never_applied_note(self) -> None:
        # Motion stays importable/preserved, but the wrapper has no motion
        # write path — the diff row must say so, instead of implying the
        # setting gets applied.
        shell = make_shell(settings_service=MagicMock())
        self._scan(
            shell,
            _export_dict(
                motion_settings=MotionSettings(
                    MotionMappingTarget.LEFT_JOYSTICK,
                    0x06,
                    MotionMappingMode.CONTINUOUS,
                    50,
                )
            ),
        )
        self.assertTrue(dpg.does_item_exist(safe_import.PREVIEW_MODAL))
        joined = "\n".join(self._labels(safe_import.PREVIEW_MODAL))
        self.assertIn(i18n.t("safe_import.diff.motion_never_applied"), joined)
        self._assert_no_placeholders(safe_import.PREVIEW_MODAL)

        # The note is per-row honesty, not boilerplate: absent motion, absent note.
        self._scan(shell, _export_dict())
        joined = "\n".join(self._labels(safe_import.PREVIEW_MODAL))
        self.assertNotIn(i18n.t("safe_import.diff.motion_never_applied"), joined)

    def test_it_says_what_each_extra_button_would_do(self) -> None:
        paddles = {
            MacroSlot.M1: BackPaddleBinding(ControllerButtonTarget.A),
            MacroSlot.M2: BackPaddleBinding(ControllerButtonTarget.B, press_ms=25, gap_ms=300),
            MacroSlot.LM: BackPaddleBinding(None),
        }
        shell = make_shell(settings_service=MagicMock())
        self._full_ui(shell)
        self._scan(shell, _export_dict(back_paddle_bindings=paddles))
        said = " ".join(self._labels(safe_import.PREVIEW_MODAL))
        self.assertIn("M1: A; M2: B (press 25 ms, gap 300 ms); LM: Unbound", said)

    def test_it_names_the_macros_it_would_replace(self) -> None:
        macro = BackPaddleBinding.from_steps((PaddleStep(0x04, 9, 9, keyboard=True),))
        a = BackPaddleBinding(ControllerButtonTarget.A)
        shell = make_shell(settings_service=MagicMock())
        self._full_ui(shell)
        self._scan(shell, _export_dict(back_paddle_bindings={MacroSlot.M1: a, MacroSlot.M2: a}))
        shell.last_controller_snapshot = _snapshot(
            back_paddle_bindings={MacroSlot.M1: macro, MacroSlot.M2: a, MacroSlot.M3: macro}
        )
        for selected, named in (({RiskCategory.LAYOUT}, True), ({RiskCategory.FEEL}, False)):
            with self.subTest(selected=selected):
                shell._safe_import_selected = selected
                safe_import.open_apply_confirm(shell)
                said = " ".join(self._labels(safe_import.CONFIRM_MODAL))
                self.assertEqual(i18n.t("apply.macros.replaced", slots="M1") in said, named)
                self.assertEqual(i18n.t("apply.macros.undo") in said, named)

    def test_device_category_unchecked_by_default(self) -> None:
        shell = make_shell(settings_service=MagicMock())
        self._scan(shell, _export_dict())
        self.assertNotIn(RiskCategory.DEVICE, shell._safe_import_selected)
        self.assertIn(RiskCategory.FEEL, shell._safe_import_selected)
        self.assertFalse(dpg.get_value("safe_import_cat_device"))
        self.assertTrue(dpg.get_value("safe_import_cat_feel"))

    def test_select_all_checks_device_too(self) -> None:
        shell = make_shell(settings_service=MagicMock())
        self._scan(shell, _export_dict())
        shell.safe_import_select_all()
        self.assertIn(RiskCategory.DEVICE, shell._safe_import_selected)
        self.assertTrue(dpg.get_value("safe_import_cat_device"))

    def test_save_as_new_is_default_and_does_not_write_controller(self) -> None:
        shell = make_shell(settings_service=MagicMock())
        self._full_ui(shell)
        self._scan(shell, _export_dict())
        shell.safe_import_apply(apply_to_controller=False)

        shell.wrapper_profile_store.save_new.assert_called()
        self.assertEqual(shell._safe_import_result.audit.controller_write, "not_performed")
        self.assertTrue(dpg.does_item_exist(safe_import.RESULT_MODAL))
        self._assert_no_placeholders(safe_import.RESULT_MODAL)

    def test_an_import_with_old_button_names_warns_and_stays_marked_old(self) -> None:
        for apply, layout in ((False, True), (True, True), (True, False)):
            for old in (True, False):
                raw = _export_dict(
                    back_paddle_bindings={
                        MacroSlot.LM: BackPaddleBinding(target=ControllerButtonTarget.LT)
                    }
                )
                self.assertEqual(raw["button_names"], 2)
                if old:
                    del raw["button_names"]
                warning = i18n.t("safe_import.summary.old_button_names", slots="LM")
                with self.subTest(apply=apply, layout=layout, old=old):
                    shell = make_shell(settings_service=MagicMock())
                    shell.last_controller_snapshot = _snapshot()
                    shell._apply_snapshot_to_controller = MagicMock(
                        return_value=SimpleNamespace(failed=[])
                    )
                    shell.restore_point_service.read_current_state_with_provenance = MagicMock(
                        return_value=(_snapshot(), {}, {})
                    )
                    self._full_ui(shell)
                    self._scan(shell, raw)
                    self.assertEqual(shell._safe_import_result.unknown_fields, [])
                    self.assertEqual(warning in self._labels(safe_import.PREVIEW_MODAL), old)
                    if not layout:
                        shell._safe_import_selected = {RiskCategory.FEEL}
                    with patch("zd_app.ui.app_shell.time.sleep"):
                        shell.safe_import_apply(apply_to_controller=apply)
                    saved = shell.wrapper_profile_store.save_new.call_args.args[0]
                    slots = ("LM",) if old and layout else ()
                    self.assertEqual(saved.maybe_renamed_paddles, slots)
                    # The result says it too, and a Retry starts from this one.
                    labels = self._labels(safe_import.RESULT_MODAL)
                    applied = i18n.t("apply.result.old_button_names", slots="LM")
                    self.assertEqual(
                        (warning in labels, applied in labels),
                        (bool(slots and not apply), bool(slots and apply)),
                    )
                    if apply:
                        self.assertEqual(shell._last_apply_result.maybe_renamed_paddles, slots)
                # A fresh window for the next one.
                self.tearDown()
                self.setUp()

    def test_save_only_omits_whole_trigger_when_layout_is_excluded(self) -> None:
        shell = make_shell(settings_service=MagicMock())
        self._full_ui(shell)
        self._scan(shell, _export_dict())
        shell._safe_import_selected = {RiskCategory.FEEL}

        shell.safe_import_apply(apply_to_controller=False)

        saved_profile = shell.wrapper_profile_store.save_new.call_args.args[0]
        self.assertIsNone(saved_profile.snapshot.trigger_left)
        self.assertEqual(
            shell._safe_import_result.audit.omitted_coupled_fields,
            ["trigger_left"],
        )
        joined = "\n".join(self._labels(safe_import.RESULT_MODAL))
        self.assertIn(
            i18n.t(
                "safe_import.result.omitted_coupled_fields",
                fields=i18n.t("safe_import.field.trigger_left"),
            ),
            joined,
        )

    def test_save_as_new_uniquifies_default_collision_and_preserves_original(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            store = WrapperProfileStore(Path(d))
            original = WrapperProfile(
                name="Apex Feel",
                snapshot=_snapshot(
                    vibration=VibrationSettings(
                        1, 2, 3, 4, TriggerVibrationMode.NATIVE
                    )
                ),
            )
            store.save(original)
            original_payload = store.load("Apex Feel").to_dict()

            shell = make_shell(settings_service=MagicMock())
            shell.wrapper_profile_store = store
            self._full_ui(shell)
            self._scan(shell, _export_dict(name="Apex Feel"))
            shell.safe_import_apply(apply_to_controller=False)

            names = {profile.name for profile in store.list_profiles()[0]}
            self.assertEqual(names, {"Apex Feel", "Apex Feel (2)"})
            self.assertEqual(store.load("Apex Feel").to_dict(), original_payload)
            result = shell._safe_import_result
            self.assertEqual(result.generated_name, "Apex Feel (2)")
            self.assertEqual(result.audit.generated_profile_id, "apex-feel-2")

    def _assert_save_as_new_persists_localized_default_identity(
        self, locale: str
    ) -> None:
        self.addCleanup(i18n.set_locale, "en")
        with tempfile.TemporaryDirectory() as d:
            store = WrapperProfileStore(Path(d))
            shell = make_shell(settings_service=MagicMock())
            shell.wrapper_profile_store = store
            i18n.set_locale(locale)
            expected_name = i18n.t("safe_import.default_name")
            self._full_ui(shell)
            self._scan(shell, _export_dict(name="\x00\n\x1f"))
            self.assertEqual(shell._safe_import_result.generated_name, expected_name)
            self.assertEqual(dpg.get_value(safe_import.NAME_INPUT), expected_name)

            shell.safe_import_apply(apply_to_controller=False)

            self.assertEqual(store.load(expected_name).name, expected_name)
            result = shell._safe_import_result
            self.assertEqual(result.generated_name, expected_name)
            self.assertEqual(result.audit.generated_profile_id, slugify(expected_name))

    def test_save_as_new_persists_zh_cn_default_identity(self) -> None:
        self._assert_save_as_new_persists_localized_default_identity("zh-CN")

    def test_save_as_new_persists_ko_default_identity(self) -> None:
        self._assert_save_as_new_persists_localized_default_identity("ko")

    def test_save_as_new_reserves_valid_filename_even_when_internal_name_differs(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as d:
            store = WrapperProfileStore(Path(d))
            occupied = Path(d) / "occupied.json"
            occupied.write_text(
                json.dumps(_export_dict(name="Different Internal Name")),
                encoding="utf-8",
            )
            original_bytes = occupied.read_bytes()

            shell = make_shell(settings_service=MagicMock())
            shell.wrapper_profile_store = store
            self._full_ui(shell)
            self._scan(shell, _export_dict(name="Occupied"))
            shell.safe_import_apply(apply_to_controller=False)

            self.assertEqual(occupied.read_bytes(), original_bytes)
            self.assertTrue((Path(d) / "occupied-2.json").is_file())
            result = shell._safe_import_result
            self.assertEqual(result.generated_name, "Occupied (2)")
            self.assertEqual(result.audit.generated_profile_id, "occupied-2")

    def test_save_and_apply_requires_confirm_then_writes(self) -> None:
        shell = make_shell(settings_service=MagicMock())
        shell.last_controller_snapshot = _snapshot()
        applied: dict = {}

        def fake_apply(snapshot, _replacing=()):
            applied["snapshot"] = snapshot
            return SimpleNamespace(failed=[])

        shell._apply_snapshot_to_controller = MagicMock(side_effect=fake_apply)
        # "verified" is earned by read-back now — stub a read-back that echoes
        # exactly what was applied (the contract lives in ApplyVerifyTests).
        shell.restore_point_service.read_current_state_with_provenance = MagicMock(
            side_effect=lambda: (applied["snapshot"], {}, {})
        )
        self._full_ui(shell)
        self._scan(shell, _export_dict())

        shell.safe_import_request_apply_to_controller()
        self.assertTrue(dpg.does_item_exist(safe_import.CONFIRM_MODAL))

        with patch("zd_app.ui.app_shell.time.sleep"):
            shell.safe_import_apply(apply_to_controller=True)
        shell._apply_snapshot_to_controller.assert_called_once()
        self.assertEqual(shell._safe_import_result.audit.controller_write, "verified")
        # A restore point was saved before applying (current snapshot present).
        self.assertIsNotNone(shell._safe_import_result.audit.restore_point_name)

    def test_only_the_macros_it_named_are_replaced(self) -> None:
        macro = BackPaddleBinding.from_steps((PaddleStep(0x04, 9, 9, keyboard=True),))
        a = BackPaddleBinding(ControllerButtonTarget.A)
        shell = make_shell(settings_service=MagicMock())
        before = _snapshot(back_paddle_bindings={MacroSlot.M1: macro, MacroSlot.M2: a})
        shell.last_controller_snapshot = before
        shell._apply_snapshot_to_controller = MagicMock(
            return_value=ApplyResult(kept_bindings=("M2",))
        )
        self._full_ui(shell)
        self._scan(shell, _export_dict(back_paddle_bindings={MacroSlot.M1: a, MacroSlot.M2: a}))
        shell.safe_import_request_apply_to_controller()
        # It's seen only after the question.
        shell.last_controller_snapshot = dataclasses.replace(
            before, back_paddle_bindings={MacroSlot.M1: macro, MacroSlot.M2: macro}
        )
        with patch("zd_app.ui.app_shell.time.sleep"):
            shell.safe_import_apply(apply_to_controller=True)
        self.assertEqual(shell._apply_snapshot_to_controller.call_args.args[1], {"M1": macro})
        said = "\n".join(self._labels(safe_import.RESULT_MODAL))
        self.assertIn(i18n.t("apply.result.macros_kept", slots="M2"), said)

    def test_save_and_apply_never_sends_trigger_when_layout_is_excluded(self) -> None:
        shell = make_shell(settings_service=MagicMock())
        shell.last_controller_snapshot = _snapshot()
        applied: dict = {}

        def fake_apply(snapshot, _replacing=()):
            applied["snapshot"] = snapshot
            return SimpleNamespace(failed=[])

        shell._apply_snapshot_to_controller = MagicMock(side_effect=fake_apply)
        shell.restore_point_service.read_current_state_with_provenance = MagicMock(
            side_effect=lambda: (applied["snapshot"], {}, {})
        )
        self._full_ui(shell)
        self._scan(shell, _export_dict())
        shell._safe_import_selected = {RiskCategory.FEEL}

        with patch("zd_app.ui.app_shell.time.sleep"):
            shell.safe_import_apply(apply_to_controller=True)

        sent = shell._apply_snapshot_to_controller.call_args.args[0]
        self.assertIsNone(sent.trigger_left)
        self.assertEqual(
            shell._safe_import_result.audit.omitted_coupled_fields,
            ["trigger_left"],
        )

    def test_save_and_apply_sanitizes_custom_collision_and_preserves_original(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            store = WrapperProfileStore(Path(d))
            original = WrapperProfile(
                name="Custom Name",
                snapshot=_snapshot(
                    vibration=VibrationSettings(
                        1, 2, 3, 4, TriggerVibrationMode.NATIVE
                    )
                ),
            )
            store.save(original)
            original_payload = store.load("Custom Name").to_dict()

            shell = make_shell(settings_service=MagicMock())
            shell.wrapper_profile_store = store
            shell.last_controller_snapshot = _snapshot()
            applied: dict = {}

            def fake_apply(snapshot, _replacing=()):
                applied["snapshot"] = snapshot
                return SimpleNamespace(failed=[])

            shell._apply_snapshot_to_controller = MagicMock(side_effect=fake_apply)
            shell.restore_point_service.read_current_state_with_provenance = MagicMock(
                side_effect=lambda: (applied["snapshot"], {}, {})
            )
            self._full_ui(shell)
            self._scan(shell, _export_dict(name="Imported"))
            dpg.set_value(safe_import.NAME_INPUT, " Custom\x1f Name ")

            with patch("zd_app.ui.app_shell.time.sleep"):
                shell.safe_import_apply(apply_to_controller=True)

            names = {profile.name for profile in store.list_profiles()[0]}
            self.assertEqual(names, {"Custom Name", "Custom Name (2)"})
            self.assertEqual(store.load("Custom Name").to_dict(), original_payload)
            result = shell._safe_import_result
            self.assertEqual(result.generated_name, "Custom Name (2)")
            self.assertEqual(result.audit.generated_profile_id, "custom-name-2")

    def _assert_save_and_apply_persists_localized_default_identity(
        self, locale: str
    ) -> None:
        self.addCleanup(i18n.set_locale, "en")
        with tempfile.TemporaryDirectory() as d:
            store = WrapperProfileStore(Path(d))
            shell = make_shell(settings_service=MagicMock())
            shell.wrapper_profile_store = store
            shell.last_controller_snapshot = _snapshot()
            i18n.set_locale(locale)
            expected_name = i18n.t("safe_import.default_name")
            applied: dict = {}

            def fake_apply(snapshot, _replacing=()):
                applied["snapshot"] = snapshot
                return SimpleNamespace(failed=[])

            shell._apply_snapshot_to_controller = MagicMock(side_effect=fake_apply)
            shell.restore_point_service.read_current_state_with_provenance = MagicMock(
                side_effect=lambda: (applied["snapshot"], {}, {})
            )
            self._full_ui(shell)
            self._scan(shell, _export_dict(name="\x00\n\x1f"))
            self.assertEqual(shell._safe_import_result.generated_name, expected_name)
            self.assertEqual(dpg.get_value(safe_import.NAME_INPUT), expected_name)

            with patch("zd_app.ui.app_shell.time.sleep"):
                shell.safe_import_apply(apply_to_controller=True)

            self.assertEqual(store.load(expected_name).name, expected_name)
            result = shell._safe_import_result
            self.assertEqual(result.generated_name, expected_name)
            self.assertEqual(result.audit.generated_profile_id, slugify(expected_name))

    def test_save_and_apply_persists_zh_cn_default_identity(self) -> None:
        self._assert_save_and_apply_persists_localized_default_identity("zh-CN")

    def test_save_and_apply_persists_ko_default_identity(self) -> None:
        self._assert_save_and_apply_persists_localized_default_identity("ko")

    def test_save_and_apply_aborts_before_profile_or_controller_write_without_restore_point(self) -> None:
        incomplete = covering_snapshot()
        incomplete.vibration = None
        for saved in (None, SimpleNamespace(id="rp", title="Partial", snapshot=incomplete)):
            with self.subTest(saved=saved is not None):
                self._assert_aborts_without_restore_point(saved)
                self.tearDown()  # The next one builds the whole window again.
                self.setUp()

    def _assert_aborts_without_restore_point(self, saved) -> None:
        shell = make_shell(settings_service=MagicMock())
        shell.last_controller_snapshot = _snapshot()
        shell.restore_point_service.capture.return_value = saved
        shell._apply_snapshot_to_controller = MagicMock()
        self._full_ui(shell)
        self._scan(shell, _export_dict())

        shell.safe_import_apply(apply_to_controller=True)

        audit = shell._safe_import_result.audit
        shell.wrapper_profile_store.save_new.assert_not_called()
        shell._apply_snapshot_to_controller.assert_not_called()
        self.assertIsNone(audit.restore_point_name)
        self.assertEqual(audit.controller_write, "aborted")
        self.assertTrue(audit.aborted_no_restore_point)
        self.assertTrue(dpg.does_item_exist(safe_import.RESULT_MODAL))
        joined = "\n".join(self._labels(safe_import.RESULT_MODAL))
        self.assertIn(i18n.t("safe_import.apply.aborted_no_restore_point"), joined)
        self._assert_no_placeholders(safe_import.RESULT_MODAL)

    def test_scan_empty_path_shows_error(self) -> None:
        shell = make_shell(settings_service=MagicMock())
        shell.open_safe_import()
        shell.safe_import_scan_path()
        self.assertTrue(dpg.get_item_configuration(safe_import.FILE_ERROR)["show"])


class ModalThreadDeferralTests(_DpgTestCase):
    """The modal-open hops ride the swap seam.

    DPG's benched modal law (thread-independent; matrix in
    tools/diag_dpg_modal_thread_visibility.py): a modal created in the
    same pass another modal was showing — deleted, hidden, or left up —
    never becomes visible, and two modals can never SHOW stacked. The
    Safe Import hops therefore run through AppShell._defer_modal_swap:
    teardown pass → rendered frame → create pass. These tests arm the
    seam the way run()'s render loop does and pin the per-hop
    choreography: nothing modal-shaped happens on the callback pass,
    teardown and create land on separate passes, the create runs exactly
    once, error paths stay synchronous, the preview is hidden (state
    intact) under the confirm and restored on cancel, and the
    Save + Apply outcome modal is also routed through the seam while its
    already-committed bookkeeping stays synchronous. The seam's own mechanics
    (FIFO, pass bounds, containment, and the unarmed inline mode used by the
    rest of this file)
    live in test_app_shell_ui_deferral.py.
    """

    def _open_file_select_armed(self, shell) -> None:
        """Open the front door and land it.

        The shipped design (v2.6.4, LegendCTL PR #29): a fresh
        open has no predecessor and builds inline, so the drain below is a
        no-op on that path; it stays so a helper caller that left a stale
        front door behind (a reopen, which rides the seam) still lands it.

        The shell starts on ``profiles``, the page with the Safe Import button:
        a reopen's deferred create is abandoned if the page has changed since
        the request.
        """

        shell.open_safe_import()
        self._drain_swap(shell)

    def _scan_armed(self, shell, raw) -> None:
        """The base ``_scan`` steps, without assuming a synchronous preview.

        ``prepare_import`` reads the file inside the scan callback itself,
        so the tempdir may be gone by the time a test drains the seam.
        """

        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "p.json"
            path.write_text(json.dumps(raw), encoding="utf-8")
            self._open_file_select_armed(shell)
            dpg.set_value(safe_import.PATH_INPUT, str(path))
            shell.safe_import_scan_path()

    def _drain_swap(self, shell) -> None:
        """Both halves of a pending swap (production renders a frame between)."""

        shell._drain_deferred_ui_calls()
        shell._drain_deferred_ui_calls()

    def _preview_shown(self) -> bool:
        return bool(dpg.get_item_configuration(safe_import.PREVIEW_MODAL)["show"])

    def test_scan_swaps_preview_in_over_two_passes(self) -> None:
        shell = make_shell(settings_service=MagicMock())
        shell._defer_ui_armed = True
        with patch.object(
            safe_import, "open_preview", wraps=safe_import.open_preview
        ) as spy:
            self._scan_armed(shell, _export_dict())

            # Callback pass: scan returned with the swap enqueued, untouched.
            spy.assert_not_called()
            self.assertFalse(dpg.does_item_exist(safe_import.PREVIEW_MODAL))
            self.assertTrue(dpg.does_item_exist(safe_import.FILE_MODAL))
            self.assertFalse(shell._deferred_ui_calls.empty())

            shell._drain_deferred_ui_calls()  # pass 1: teardown only

            spy.assert_not_called()
            self.assertFalse(dpg.does_item_exist(safe_import.FILE_MODAL))
            self.assertFalse(dpg.does_item_exist(safe_import.PREVIEW_MODAL))

            shell._drain_deferred_ui_calls()  # pass 2: create, post-frame

            spy.assert_called_once()
            self.assertTrue(dpg.does_item_exist(safe_import.PREVIEW_MODAL))
            self.assertTrue(shell._deferred_ui_calls.empty())

    def test_scan_error_paths_stay_synchronous_and_enqueue_nothing(self) -> None:
        # show_file_error mutates the OPEN file modal — no create, safe on
        # any thread — so the error paths keep today's synchronous feedback.
        shell = make_shell(settings_service=MagicMock())
        shell._defer_ui_armed = True

        self._open_file_select_armed(shell)
        shell.safe_import_scan_path()  # empty path
        self.assertTrue(dpg.get_item_configuration(safe_import.FILE_ERROR)["show"])
        self.assertTrue(shell._deferred_ui_calls.empty())

        with tempfile.TemporaryDirectory() as d:
            bad = Path(d) / "bad.json"
            bad.write_text("{ not json", encoding="utf-8")
            dpg.set_value(safe_import.PATH_INPUT, str(bad))
            shell.safe_import_scan_path()
        self.assertTrue(dpg.get_item_configuration(safe_import.FILE_ERROR)["show"])
        self.assertFalse(dpg.does_item_exist(safe_import.PREVIEW_MODAL))
        self.assertTrue(shell._deferred_ui_calls.empty())

    def test_plain_save_swaps_result_modal_in_over_two_passes(self) -> None:
        shell = make_shell(settings_service=MagicMock())
        self._full_ui(shell)
        shell._defer_ui_armed = True
        self._scan_armed(shell, _export_dict())
        self._drain_swap(shell)  # land the preview first
        self.assertTrue(dpg.does_item_exist(safe_import.PREVIEW_MODAL))

        shell.safe_import_apply(apply_to_controller=False)

        # The disk save happened on the callback pass; the modal swap
        # (preview teardown, then open_result's pure create) waits for
        # the render-thread passes.
        shell.wrapper_profile_store.save_new.assert_called()
        self.assertEqual(
            shell._safe_import_result.audit.controller_write, "not_performed"
        )
        self.assertFalse(dpg.does_item_exist(safe_import.RESULT_MODAL))
        self.assertTrue(dpg.does_item_exist(safe_import.PREVIEW_MODAL))
        self.assertFalse(shell._deferred_ui_calls.empty())

        shell._drain_deferred_ui_calls()  # pass 1: preview torn down

        self.assertFalse(dpg.does_item_exist(safe_import.PREVIEW_MODAL))
        self.assertFalse(dpg.does_item_exist(safe_import.RESULT_MODAL))

        shell._drain_deferred_ui_calls()  # pass 2: result created

        self.assertTrue(dpg.does_item_exist(safe_import.RESULT_MODAL))
        self.assertTrue(shell._deferred_ui_calls.empty())
        self._assert_no_placeholders(safe_import.RESULT_MODAL)

    def test_plain_save_commits_its_tail_before_entering_the_seam(self) -> None:
        # The profile is written to disk synchronously, so everything that
        # RECORDS that write -- status result, page rebuild -- must happen before
        # the seam, not inside the transition's open_fn. Inside it, a request from any other site arriving before the
        # create pass superseded this transition and the user was left with a
        # committed save, no status, a stale profile list and no confirmation.
        # Fail-on-base: on the pre-fix code ``recorded`` is still empty when
        # safe_import_apply returns.
        shell = make_shell(settings_service=MagicMock())
        self._full_ui(shell)
        shell._defer_ui_armed = True
        self._scan_armed(shell, _export_dict())
        self._drain_swap(shell)

        recorded: list[str] = []
        with patch.object(
            shell,
            "_record_settings_apply_result",
            side_effect=lambda *a, **k: recorded.append("status"),
        ), patch.object(
            shell,
            "rebuild_current_screen",
            side_effect=lambda: recorded.append("rebuild"),
        ):
            shell.safe_import_apply(apply_to_controller=False)

            # Safe Import reserves a fresh profile name with save_new
            # (an earlier version of this test asserted the older save()).
            shell.wrapper_profile_store.save_new.assert_called()
            self.assertEqual(
                recorded,
                ["status", "rebuild"],
                "the committed-save tail must run before the seam, so no "
                "later modal request can discard it",
            )

            # Now supersede the result modal from another site, in the window
            # the review reproduced (before the teardown pass).
            shell.confirm_delete_named_wrapper_profile("Apex")
            self._drain_swap(shell)
            self._drain_swap(shell)

            # The modal is the only thing lost, and the tail did not re-run.
            self.assertEqual(recorded, ["status", "rebuild"])

        self.assertFalse(dpg.does_item_exist(safe_import.RESULT_MODAL))
        self.assertTrue(dpg.does_item_exist(app_shell_module.DELETE_PROFILE_MODAL))

    def test_a_late_request_cannot_strand_the_preview_hidden(self) -> None:
        # Save + Apply's teardown HIDES the preview and only its own create
        # puts the confirm in front of it. A different site asking for a modal
        # in the one-frame window between the two passes used to supersede,
        # which left the preview present-but-hidden with no confirm and no way
        # back. Supersession is now refused once the teardown has run.
        shell = make_shell(settings_service=MagicMock())
        shell._defer_ui_armed = True
        self._scan_armed(shell, _export_dict())
        self._drain_swap(shell)
        self.assertTrue(self._preview_shown())

        shell.safe_import_request_apply_to_controller()
        shell._drain_deferred_ui_calls()  # pass 1: preview hidden
        self.assertFalse(self._preview_shown())
        self.assertFalse(dpg.does_item_exist(safe_import.CONFIRM_MODAL))

        shell.confirm_delete_named_wrapper_profile("Apex")  # dropped, not honoured
        self._drain_swap(shell)
        self._drain_swap(shell)

        self.assertTrue(
            dpg.does_item_exist(safe_import.CONFIRM_MODAL),
            "the confirm must still land: without it the hidden preview has "
            "no confirm in front of it and no route back on screen",
        )
        self.assertTrue(dpg.does_item_exist(safe_import.PREVIEW_MODAL))
        # The documented cost of the rule: the dropped request is dropped.
        self.assertFalse(dpg.does_item_exist(app_shell_module.DELETE_PROFILE_MODAL))

    def test_a_late_request_cannot_suppress_the_cancel_reshow(self) -> None:
        # The mirror transition: Cancel deletes the confirm in pass 1 and
        # re-shows the preview in pass 2. Superseding in between deleted the
        # confirm and never re-showed the preview -- the same stranded state
        # reached from the other direction.
        shell = make_shell(settings_service=MagicMock())
        shell._defer_ui_armed = True
        self._scan_armed(shell, _export_dict())
        self._drain_swap(shell)
        shell.safe_import_request_apply_to_controller()
        self._drain_swap(shell)
        self.assertTrue(dpg.does_item_exist(safe_import.CONFIRM_MODAL))

        shell.safe_import_cancel_apply_confirm()
        shell._drain_deferred_ui_calls()  # pass 1: confirm deleted
        self.assertFalse(dpg.does_item_exist(safe_import.CONFIRM_MODAL))
        self.assertFalse(self._preview_shown())

        shell.confirm_delete_named_wrapper_profile("Apex")  # dropped, not honoured
        self._drain_swap(shell)
        self._drain_swap(shell)

        self.assertTrue(
            self._preview_shown(),
            "cancelling the confirm must always put the preview back",
        )
        self.assertFalse(dpg.does_item_exist(app_shell_module.DELETE_PROFILE_MODAL))

    def test_a_request_before_the_teardown_leaves_the_preview_shown(self) -> None:
        # Anti-vacuity for the two above. Supersession is still allowed before
        # the teardown pass, and it is safe there precisely because nothing has
        # been hidden or deleted yet: the preview is still up and usable.
        shell = make_shell(settings_service=MagicMock())
        shell._defer_ui_armed = True
        self._scan_armed(shell, _export_dict())
        self._drain_swap(shell)

        shell.safe_import_request_apply_to_controller()
        shell.confirm_delete_named_wrapper_profile("Apex")  # supersedes; no teardown has run
        self._drain_swap(shell)
        self._drain_swap(shell)

        self.assertFalse(dpg.does_item_exist(safe_import.CONFIRM_MODAL))
        self.assertTrue(self._preview_shown())
        self.assertTrue(dpg.does_item_exist(app_shell_module.DELETE_PROFILE_MODAL))

    def _dismiss_landed_front_door(self, shell) -> None:
        """Open the front door fresh, then dismiss it with the titlebar X.

        The X only HIDES a ``no_close=False`` window, so the stale front door
        it leaves is what makes the next open a REOPEN, the path the shipped
        design routes through the seam. A fresh open builds inline and has
        no pending create to abandon.
        """

        shell.open_safe_import()
        self.assertTrue(dpg.does_item_exist(safe_import.PATH_INPUT))
        dpg.configure_item(safe_import.FILE_MODAL, show=False)

    def test_navigating_away_abandons_a_pending_file_select(self) -> None:
        # The front door is screen-scoped: its only entry point is the
        # Profiles page's Safe Import button, so a reopen requested a frame
        # before the user clicks a menu entry must not open over the destination.
        # Without the deferred create's screen check the front door lands over
        # About.
        shell = make_shell(settings_service=MagicMock())
        self._full_ui(shell)
        shell._defer_ui_armed = True
        self._dismiss_landed_front_door(shell)

        shell.open_safe_import()  # a reopen: rides the seam
        self.assertFalse(
            dpg.is_item_shown(safe_import.FILE_MODAL),
            "precondition: the reopen is deferred, not rebuilt inline",
        )
        shell._drain_deferred_ui_calls()  # teardown pass
        self.assertFalse(dpg.does_item_exist(safe_import.FILE_MODAL))
        shell.switch_screen("about")
        self._drain_swap(shell)

        self.assertFalse(dpg.does_item_exist(safe_import.FILE_MODAL))

        # Anti-wedge: back on Profiles, the front door opens again.
        shell.switch_screen("profiles")
        shell.open_safe_import()
        self.assertTrue(dpg.does_item_exist(safe_import.PATH_INPUT))

    def test_navigating_away_before_the_teardown_also_abandons_file_select(
        self,
    ) -> None:
        shell = make_shell(settings_service=MagicMock())
        self._full_ui(shell)
        shell._defer_ui_armed = True
        self._dismiss_landed_front_door(shell)

        shell.open_safe_import()  # a reopen: rides the seam
        shell.switch_screen("about")
        self._drain_swap(shell)

        self.assertFalse(dpg.does_item_exist(safe_import.FILE_MODAL))

    def test_reopen_lands_when_the_user_stays_on_the_page(self) -> None:
        # Anti-vacuity for the two navigation tests: the same reopen, with no
        # navigation, lands a fresh front door after the frame gap.
        shell = make_shell(settings_service=MagicMock())
        self._full_ui(shell)
        shell._defer_ui_armed = True
        self._dismiss_landed_front_door(shell)

        shell.open_safe_import()
        self._drain_swap(shell)

        self.assertTrue(dpg.does_item_exist(safe_import.FILE_MODAL))
        self.assertTrue(dpg.is_item_shown(safe_import.FILE_MODAL))

    def test_request_apply_confirm_hides_preview_then_creates_confirm(self) -> None:
        shell = make_shell(settings_service=MagicMock())
        shell._defer_ui_armed = True
        self._scan_armed(shell, _export_dict())
        self._drain_swap(shell)
        self.assertTrue(dpg.does_item_exist(safe_import.PREVIEW_MODAL))
        self.assertTrue(self._preview_shown())

        shell.safe_import_request_apply_to_controller()

        self.assertFalse(dpg.does_item_exist(safe_import.CONFIRM_MODAL))
        self.assertTrue(self._preview_shown())  # untouched on the callback pass

        shell._drain_deferred_ui_calls()  # pass 1: preview hidden, NOT deleted

        self.assertFalse(dpg.does_item_exist(safe_import.CONFIRM_MODAL))
        self.assertTrue(dpg.does_item_exist(safe_import.PREVIEW_MODAL))
        self.assertFalse(self._preview_shown())

        shell._drain_deferred_ui_calls()  # pass 2: confirm created

        self.assertTrue(dpg.does_item_exist(safe_import.CONFIRM_MODAL))
        self.assertTrue(dpg.does_item_exist(safe_import.PREVIEW_MODAL))
        self.assertFalse(self._preview_shown())  # never two showing modals

    def test_cancel_apply_confirm_restores_preview(self) -> None:
        shell = make_shell(settings_service=MagicMock())
        shell._defer_ui_armed = True
        self._scan_armed(shell, _export_dict())
        self._drain_swap(shell)
        shell.safe_import_request_apply_to_controller()
        self._drain_swap(shell)
        self.assertTrue(dpg.does_item_exist(safe_import.CONFIRM_MODAL))

        shell.safe_import_cancel_apply_confirm()

        shell._drain_deferred_ui_calls()  # pass 1: confirm deleted
        self.assertFalse(dpg.does_item_exist(safe_import.CONFIRM_MODAL))
        self.assertFalse(self._preview_shown())  # re-show waits for the frame

        shell._drain_deferred_ui_calls()  # pass 2: preview re-shown
        self.assertTrue(self._preview_shown())
        self.assertTrue(shell._deferred_ui_calls.empty())

    def test_confirm_keeps_typed_profile_name_for_apply(self) -> None:
        # The preview is hidden (not deleted) under the confirm precisely so
        # the operator's typed profile name survives to the apply read.
        shell = make_shell(settings_service=MagicMock())
        shell.last_controller_snapshot = _snapshot()
        applied: dict = {}

        def fake_apply(snapshot, _replacing=()):
            applied["snapshot"] = snapshot
            return SimpleNamespace(failed=[])

        shell._apply_snapshot_to_controller = MagicMock(side_effect=fake_apply)
        shell.restore_point_service.read_current_state_with_provenance = MagicMock(
            side_effect=lambda: (applied["snapshot"], {}, {})
        )
        self._full_ui(shell)
        shell._defer_ui_armed = True
        self._scan_armed(shell, _export_dict())
        self._drain_swap(shell)
        dpg.set_value(safe_import.NAME_INPUT, "Smoke Custom Name")
        shell.safe_import_request_apply_to_controller()
        self._drain_swap(shell)
        self.assertFalse(self._preview_shown())

        with patch("zd_app.ui.app_shell.time.sleep"):
            shell.safe_import_apply(apply_to_controller=True)

        saved_profile = shell.wrapper_profile_store.save_new.call_args.args[0]
        self.assertEqual(saved_profile.name, "Smoke Custom Name")

    def test_failed_save_apply_replaces_hidden_failure_modal_over_two_passes(self) -> None:
        shell = make_shell(settings_service=MagicMock())
        shell._dpg_context_ready = True
        shell._defer_ui_armed = True
        apply_result = ApplyResult(
            total_attempted=1,
            failed=[ApplyFailure("polling", "boom", False)],
        )
        shell._publish_apply_result_for_presence(
            apply_result,
            shell._controller_presence_key(),
            shell._controller_presence_generation,
        )
        shell._record_settings_apply_result = MagicMock()
        shell.rebuild_current_screen = MagicMock()

        with dpg.window(tag="apply_failure_modal", modal=True):
            dpg.add_text("stale", tag="stale_safe_import_failure_marker")
        dpg.hide_item("apply_failure_modal")

        shell._finish_safe_import_apply("Imported", apply_to_controller=True)

        # The profile/result bookkeeping is mandatory and lands now; the hidden
        # old modal is not deleted in this same completion pass.
        shell._record_settings_apply_result.assert_called_once()
        self.assertTrue(dpg.does_item_exist("stale_safe_import_failure_marker"))

        # Pass 1 performs teardown only, leaving a rendered-frame gap.
        shell._drain_deferred_ui_calls()
        self.assertFalse(dpg.does_item_exist("stale_safe_import_failure_marker"))
        self.assertFalse(dpg.does_item_exist("apply_failure_modal"))

        # Pass 2 creates the fresh, visible failure modal into the empty slot.
        shell._drain_deferred_ui_calls()
        self.assertTrue(dpg.does_item_exist("apply_failure_modal"))

    def test_save_apply_on_done_routes_its_outcome_modal_through_the_seam(self) -> None:
        # The success opener itself is a pure create, but the same tail may
        # choose the failure opener, whose defensive delete of a hidden stale
        # modal needs the rendered-frame gap. Both outcomes therefore ride the
        # seam while already-committed bookkeeping remains synchronous.
        shell = make_shell(settings_service=MagicMock())
        shell.last_controller_snapshot = _snapshot()
        applied: dict = {}

        def fake_apply(snapshot, _replacing=()):
            applied["snapshot"] = snapshot
            return SimpleNamespace(failed=[])

        shell._apply_snapshot_to_controller = MagicMock(side_effect=fake_apply)
        shell.restore_point_service.read_current_state_with_provenance = MagicMock(
            side_effect=lambda: (applied["snapshot"], {}, {})
        )
        self._full_ui(shell)
        shell._defer_ui_armed = True
        self._scan_armed(shell, _export_dict())
        self._drain_swap(shell)
        shell.safe_import_request_apply_to_controller()
        self._drain_swap(shell)
        self.assertTrue(dpg.does_item_exist(safe_import.CONFIRM_MODAL))

        with patch("zd_app.ui.app_shell.time.sleep"):
            shell.safe_import_apply(apply_to_controller=True)

        # Sync mode runs job + on_done inline, but the modal is now a pending
        # seam transition. The committed audit is already available.
        self.assertFalse(dpg.does_item_exist(safe_import.RESULT_MODAL))
        self.assertFalse(shell._deferred_ui_calls.empty())
        self.assertEqual(
            shell._safe_import_result.audit.controller_write, "verified"
        )
        self._drain_swap(shell)
        self.assertTrue(dpg.does_item_exist(safe_import.RESULT_MODAL))

    def test_failed_save_apply_tears_down_stale_result_modal(self) -> None:
        # A5 (follow-up): a prior completed apply can leave RESULT_MODAL up. A
        # subsequent Save+Apply that FAILS shows the failure modal and (rightly)
        # never calls open_result() — the only deleter of RESULT_MODAL. Without
        # the job-start RESULT_MODAL teardown, the stale result modal stacks
        # under the failure modal (and per the modal law the failure modal then
        # never renders). Assert the stale modal is gone and only failure shows.
        shell = make_shell(settings_service=MagicMock())
        shell.last_controller_snapshot = _snapshot()
        applied: dict = {}

        def fake_apply(snapshot, _replacing=()):
            applied["snapshot"] = snapshot
            return ApplyResult(
                failed=[ApplyFailure("polling", "boom", False)],
                total_attempted=1,
                attempted_labels=("polling",),
            )

        shell._apply_snapshot_to_controller = MagicMock(side_effect=fake_apply)
        shell.restore_point_service.read_current_state_with_provenance = MagicMock(
            side_effect=lambda: (applied.get("snapshot") or _snapshot(), {}, {})
        )
        self._full_ui(shell)
        shell._defer_ui_armed = True
        self._scan_armed(shell, _export_dict())
        self._drain_swap(shell)
        dpg.set_value(safe_import.NAME_INPUT, "Stale Modal Guard")
        shell.safe_import_request_apply_to_controller()
        self._drain_swap(shell)

        # Simulate a leftover result modal from a previous completed apply.
        with dpg.window(tag=safe_import.RESULT_MODAL, modal=True):
            dpg.add_text("stale result")
        self.assertTrue(dpg.does_item_exist(safe_import.RESULT_MODAL))

        with patch("zd_app.ui.app_shell.time.sleep"):
            shell.safe_import_apply(apply_to_controller=True)

        # The outcome modal rides the seam, so it lands one swap later. The
        # stale result modal remains gone and the failure path does not
        # recreate it.
        self._drain_swap(shell)
        self.assertTrue(dpg.does_item_exist("apply_failure_modal"))
        self.assertFalse(dpg.does_item_exist(safe_import.RESULT_MODAL))

    def test_file_select_modal_autosizes_to_content(self) -> None:
        # Hardware testing: the old fixed height=210 clipped the
        # Browse/Scan/Cancel row behind an internal scrollbar, and the
        # hidden error text grows the content further when shown.
        shell = make_shell(settings_service=MagicMock())
        shell.open_safe_import()
        config = dpg.get_item_configuration(safe_import.FILE_MODAL)
        self.assertTrue(config["autosize"])


class ApplyVerifyTests(_DpgTestCase):
    """Save + Apply must earn "verified" from a post-apply read-back.

    The audit used to claim
    ``controller_write="verified"`` from write ACKs alone, which this project
    has hardware-proven insufficient (the firmware in-burst rejection family —
    WriteFile says OK, device never commits). The contract now: ACKed writes
    alone are "sent"; "verified" exists only after a read-back comparison with
    no mismatched and no unverifiable applied fields.
    """

    def _apply_shell(self, **snapshot_overrides) -> tuple:
        """A scanned shell whose apply stub records the applied snapshot."""

        shell = make_shell(settings_service=MagicMock())
        shell.last_controller_snapshot = _snapshot()
        applied: dict = {}

        def fake_apply(snapshot, _replacing=()):
            applied["snapshot"] = snapshot
            return SimpleNamespace(failed=[])

        shell._apply_snapshot_to_controller = MagicMock(side_effect=fake_apply)
        self._full_ui(shell)
        self._scan(shell, _export_dict(**snapshot_overrides))
        return shell, applied

    def test_matching_readback_yields_verified(self) -> None:
        shell, applied = self._apply_shell()
        shell.restore_point_service.read_current_state_with_provenance = MagicMock(
            side_effect=lambda: (applied["snapshot"], {}, {})
        )
        with patch("zd_app.ui.app_shell.time.sleep"):
            shell.safe_import_apply(apply_to_controller=True)

        audit = shell._safe_import_result.audit
        self.assertEqual(audit.controller_write, "verified")
        self.assertTrue(audit.verified)
        self.assertEqual(audit.verify_mismatched, [])
        self.assertEqual(audit.verify_unverifiable, [])
        self.assertFalse(audit.verify_read_failed)

    def test_downgraded_8point_apply_discloses_and_verifies_sent_host_curve(self) -> None:
        host_curve = (
            SensitivityAnchor(0, 0),
            SensitivityAnchor(50, 40),
            SensitivityAnchor(100, 100),
        )
        shell = make_shell(settings_service=MagicMock())
        shell.last_controller_snapshot = _snapshot()
        applied: dict = {}

        def fake_apply(snapshot, _replacing=()):
            applied["snapshot"] = snapshot
            return SimpleNamespace(
                failed=[],
                sensitivity_downgrades=("sens_left",),
                left_out_curves=("sens_right",),
                kept_bindings=("START",),
            )

        shell._apply_snapshot_to_controller = MagicMock(side_effect=fake_apply)
        self._full_ui(shell)
        self._scan(
            shell,
            _export_dict(
                sensitivity_left=host_curve,
                sensitivity_left_8point=_ANCHORS_8,
            ),
        )
        shell.restore_point_service.read_current_state_with_provenance = MagicMock(
            side_effect=lambda: (
                dataclasses.replace(
                    applied["snapshot"], sensitivity_left_8point=None
                ),
                {},
                {},
            )
        )

        with patch("zd_app.ui.app_shell.time.sleep"):
            shell.safe_import_apply(apply_to_controller=True)

        audit = shell._safe_import_result.audit
        self.assertEqual(audit.sensitivity_downgrades, ("sens_left",))
        self.assertEqual(audit.controller_write, "verified")
        self.assertTrue(audit.verified)
        self.assertEqual(audit.verify_mismatched, [])
        self.assertEqual(audit.verify_unverifiable, [])
        joined = "\n".join(self._labels(safe_import.RESULT_MODAL))
        self.assertIn(i18n.t("apply.result.sens_8point_downgraded"), joined)
        self.assertIn(i18n.t("apply.result.sens_curve_left_out"), joined)
        self.assertIn("Left as they are: Start.", joined)

    def test_matching_final_read_supersedes_inconclusive_verified_write(self) -> None:
        shell, applied = self._apply_shell()

        def fake_apply(snapshot, _replacing=()):
            applied["snapshot"] = snapshot
            return ApplyResult(
                total_attempted=1, succeeded=1, unverified_writes=("step_size",),
            )

        shell._apply_snapshot_to_controller = MagicMock(side_effect=fake_apply)
        shell.restore_point_service.read_current_state_with_provenance = MagicMock(
            side_effect=lambda: (applied["snapshot"], {}, {})
        )

        with patch("zd_app.ui.app_shell.time.sleep"):
            shell.safe_import_apply(apply_to_controller=True)

        audit = shell._safe_import_result.audit
        self.assertEqual(audit.unverified_writes, ())
        self.assertEqual(audit.controller_write, "verified")
        self.assertTrue(audit.verified)
        self.assertEqual(audit.verify_mismatched, [])
        self.assertEqual(audit.verify_unverifiable, [])
        joined = "\n".join(self._labels(safe_import.RESULT_MODAL))
        self.assertNotIn(i18n.t("apply.result.write_unverified"), joined)
        # The footer doesn't say otherwise.
        said = str(shell.device_service.record_apply_result.call_args.args[1])
        self.assertIn("Saved profile:", said)
        self.assertNotIn(i18n.t("apply.result.write_unverified"), said)

    def test_final_read_keeps_only_unmatched_lighting_disclosure(self) -> None:
        lighting = LightingSettings(
            True,
            LightingMode.ALWAYS_ON,
            200,
            RgbColor(10, 20, 30),
        )
        shell, applied = self._apply_shell(
            lighting_zones={LightingZone.HOME: lighting},
        )

        def fake_apply(snapshot, _replacing=()):
            applied["snapshot"] = snapshot
            return ApplyResult(
                total_attempted=2,
                succeeded=2,
                unverified_writes=("step_size", "lighting_HOME"),
            )

        shell._apply_snapshot_to_controller = MagicMock(side_effect=fake_apply)
        shell.restore_point_service.read_current_state_with_provenance = MagicMock(
            side_effect=lambda: (
                dataclasses.replace(
                    applied["snapshot"],
                    lighting_zones={
                        LightingZone.HOME: dataclasses.replace(lighting, light_on=False),
                    },
                ),
                {},
                {},
            )
        )

        with patch("zd_app.ui.app_shell.time.sleep"):
            shell.safe_import_apply(apply_to_controller=True)

        audit = shell._safe_import_result.audit
        self.assertEqual(audit.unverified_writes, ("lighting_HOME",))
        self.assertEqual(audit.controller_write, "sent")
        self.assertFalse(audit.verified)
        self.assertEqual(audit.verify_mismatched, ["lighting_zones[HOME]"])
        joined = "\n".join(self._labels(safe_import.RESULT_MODAL))
        self.assertIn(i18n.t("apply.result.write_unverified"), joined)

    def test_mismatched_readback_downgrades_to_sent_and_names_field(self) -> None:
        shell, applied = self._apply_shell()

        def differing_readback():
            altered = dataclasses.replace(
                applied["snapshot"], deadzones=StickDeadzones(9, 9, 90, 90)
            )
            return altered, {}, {}

        shell.restore_point_service.read_current_state_with_provenance = MagicMock(
            side_effect=differing_readback
        )
        with patch("zd_app.ui.app_shell.time.sleep"):
            shell.safe_import_apply(apply_to_controller=True)

        audit = shell._safe_import_result.audit
        self.assertEqual(audit.controller_write, "sent")
        self.assertFalse(audit.verified)
        self.assertEqual(audit.verify_mismatched, ["deadzones"])
        self.assertEqual(audit.verify_unverifiable, [])
        # The result modal names the differing field instead of a bare "sent".
        self.assertTrue(dpg.does_item_exist(safe_import.RESULT_MODAL))
        joined = "\n".join(self._labels(safe_import.RESULT_MODAL))
        self.assertIn(
            i18n.t("safe_import.result.write_sent_mismatch", fields="deadzones"),
            joined,
        )
        self._assert_no_placeholders(safe_import.RESULT_MODAL)

    def test_readback_failure_downgrades_to_sent_flow_completes(self) -> None:
        shell, applied = self._apply_shell()
        shell.restore_point_service.read_current_state_with_provenance = MagicMock(
            side_effect=OSError("HID read timed out after 1000ms")
        )
        with patch("zd_app.ui.app_shell.time.sleep"):
            shell.safe_import_apply(apply_to_controller=True)

        audit = shell._safe_import_result.audit
        self.assertEqual(audit.controller_write, "sent")
        self.assertFalse(audit.verified)
        self.assertTrue(audit.verify_read_failed)
        self.assertEqual(audit.verify_mismatched, [])
        self.assertEqual(audit.verify_unverifiable, [])
        # Verify is best-effort: the flow completed — profile saved, modal up.
        shell.wrapper_profile_store.save_new.assert_called()
        self.assertTrue(dpg.does_item_exist(safe_import.RESULT_MODAL))
        joined = "\n".join(self._labels(safe_import.RESULT_MODAL))
        self.assertIn(i18n.t("safe_import.result.write_sent_verify_failed"), joined)
        self._assert_no_placeholders(safe_import.RESULT_MODAL)

    def test_readback_replaces_the_values_from_before_the_import(self) -> None:
        # An edit after the import sends whole groups of values, so it must not
        # start from what the controller had before.
        shell, applied = self._apply_shell()
        shell._take_read(_snapshot(), "unknown")
        kept = StickDeadzones(9, 9, 90, 90)  # What was read, not what was asked for.
        shell.restore_point_service.read_current_state_with_provenance = MagicMock(
            side_effect=lambda: (
                dataclasses.replace(applied["snapshot"], deadzones=kept), {}, {}
            )
        )
        with patch("zd_app.ui.app_shell.time.sleep"):
            shell.safe_import_apply(apply_to_controller=True)
        self.assertNotEqual(applied["snapshot"].deadzones, kept)
        self.assertEqual(
            shell.last_controller_snapshot,
            dataclasses.replace(applied["snapshot"], deadzones=kept),
        )
        self.assertEqual(shell.draft.was("deadzones"), kept)

    def test_values_from_before_the_import_are_dropped_without_a_readback(self) -> None:
        shell, _applied = self._apply_shell()
        shell._take_read(_snapshot(), "unknown")
        self.assertIsNotNone(shell.draft)
        shell.restore_point_service.read_current_state_with_provenance = MagicMock(
            side_effect=TimeoutError("no answer")
        )
        with patch("zd_app.ui.app_shell.time.sleep"):
            shell.safe_import_apply(apply_to_controller=True)
        self.assertIsNone(shell.last_controller_snapshot)
        self.assertIsNone(shell.draft)

    def test_import_that_sends_nothing_does_not_claim_a_write(self) -> None:
        shell, _applied = self._apply_shell()
        before = shell.last_controller_snapshot
        shell._apply_snapshot_to_controller = MagicMock(return_value=ApplyResult())
        readback = MagicMock()
        shell.restore_point_service.read_current_state_with_provenance = readback
        shell.safe_import_apply(apply_to_controller=True)
        audit = shell._safe_import_result.audit
        self.assertEqual(audit.controller_write, "not_performed")
        self.assertFalse(audit.verified)
        readback.assert_not_called()
        self.assertEqual(shell.last_controller_snapshot, before)
        # The save is logged, but not as a write to the controller.
        shell.device_service.record_apply_result.assert_not_called()

    def _said_after_an_import(self, **left_out) -> str:
        shell, applied = self._apply_shell()
        shell.device_service = DeviceService()

        def read():
            # The controller has settings the import doesn't.
            held = dataclasses.replace(
                _full_snapshot(),
                step_size=50,
                button_bindings={slot: ButtonMapping(0x01, 0x00, 0x10) for slot in ButtonSlot},
                lighting_zones={
                    zone: LightingSettings(True, LightingMode.ALWAYS_ON, 50, RgbColor(1, 2, 3))
                    for zone in LightingZone
                },
                back_paddle_bindings={slot: BackPaddleBinding(None) for slot in MacroSlot},
            )
            written = {
                name: {**getattr(held, name), **value} if isinstance(value, dict) else value
                for name, value in vars(applied["snapshot"]).items()
                if value
            }
            return dataclasses.replace(held, **written, **left_out), {}, {}

        shell.restore_point_service.read_current_state_with_provenance = read
        with patch("zd_app.ui.app_shell.time.sleep"):
            shell.safe_import_apply(apply_to_controller=True)
        said = shell._last_result_text()
        wrote = render_log_message(shell.device_service.last_apply_result)
        self.assertTrue(said.startswith(wrote), said)
        return said

    def test_import_says_what_could_not_be_read_after_it(self) -> None:
        extra = {slot: BackPaddleBinding(None) for slot in MacroSlot if slot != MacroSlot.LK}
        said = self._said_after_an_import(trigger_right=None, back_paddle_bindings=extra)
        self.assertTrue(
            said.endswith("Read failed for: Right trigger, Extra button LK"), said
        )

    def test_import_says_nothing_more_if_everything_was_read_after_it(self) -> None:
        self.assertNotIn("Read failed for:", self._said_after_an_import())

    def _swap_after(self, result: ApplyResult):
        shell, _applied = self._apply_shell()

        def swap(_snapshot, _replacing=()):
            shell._controller_presence_generation += 1
            return result

        shell._apply_snapshot_to_controller = swap
        with patch("zd_app.ui.app_shell.time.sleep"):
            shell.safe_import_apply(apply_to_controller=True)
        return shell._safe_import_result.audit, shell.device_service.record_apply_result

    def test_a_swap_after_an_import_that_sent_nothing_does_not_claim_a_write(self) -> None:
        audit, record = self._swap_after(ApplyResult(kept_bindings=("A",)))
        self.assertEqual(audit.controller_write, "not_performed")
        record.assert_not_called()

    def test_a_swap_after_an_import_that_sent_something_says_it_may_have(self) -> None:
        audit, record = self._swap_after(
            ApplyResult(total_attempted=1, attempted_labels=("vibration",))
        )
        self.assertEqual(audit.controller_write, "sent")
        record.assert_called_once()

    def test_import_refused_before_the_first_write_keeps_everything(self) -> None:
        # Skipped fields still count as attempted, but no setter was called.
        shell, _applied = self._apply_shell()
        before = shell.last_controller_snapshot
        shell._supersede_slider_writes = MagicMock()
        shell._apply_snapshot_to_controller = MagicMock(
            return_value=ApplyResult(
                total_attempted=1,
                failed=[
                    ApplyFailure(setting_label="deadzones", error="gone", is_transient=True)
                ],
            )
        )
        shell.safe_import_apply(apply_to_controller=True)
        self.assertEqual(
            shell._safe_import_result.audit.controller_write, "not_performed"
        )
        shell._supersede_slider_writes.assert_not_called()
        self.assertEqual(shell.last_controller_snapshot, before)
        shell.device_service.record_apply_result.assert_not_called()

    def _assert_import_keeps_the_last_write(self, prepare, *, to_controller: bool) -> None:
        shell, applied = self._apply_shell()
        service = DeviceService()
        service.record_apply_result(True, "the last write")
        written_at = service.state.last_apply_time
        shell.device_service = service
        prepare(shell)
        logged = len(service.event_log)
        shell.safe_import_apply(apply_to_controller=to_controller)
        self.assertEqual(applied, {})
        self.assertEqual(service.last_apply_result, "the last write")
        self.assertEqual(service.state.last_apply_time, written_at)
        self.assertEqual(service.state.last_write_result, "worked")
        # It's still logged.
        self.assertGreater(len(service.event_log), logged)

    @staticmethod
    def _save_fails(shell) -> None:
        shell.wrapper_profile_store.save_new.side_effect = WrapperProfileError("full")

    def test_import_without_a_restore_point_keeps_the_last_write(self) -> None:
        def no_restore_point(shell) -> None:
            shell._create_safe_import_restore_point = MagicMock(return_value=None)

        self._assert_import_keeps_the_last_write(no_restore_point, to_controller=True)

    def test_import_that_cannot_save_before_applying_keeps_the_last_write(self) -> None:
        self._assert_import_keeps_the_last_write(self._save_fails, to_controller=True)

    def test_plain_save_keeps_the_last_write(self) -> None:
        self._assert_import_keeps_the_last_write(lambda shell: None, to_controller=False)

    def test_plain_save_that_fails_keeps_the_last_write(self) -> None:
        self._assert_import_keeps_the_last_write(self._save_fails, to_controller=False)

    def test_failed_apply_is_sent_and_reads_back_only_for_its_details(self) -> None:
        shell = make_shell(settings_service=MagicMock())
        for getter in ("get_axis_inversion", "get_sensitivity_curves", "get_trigger_settings"):
            getattr(shell.settings_service, getter).return_value = (None, None)
        shell.last_controller_snapshot = _snapshot()
        failure = ApplyFailure(
            setting_label="deadzones", error="write failed", is_transient=False
        )
        shell._apply_snapshot_to_controller = MagicMock(
            return_value=ApplyResult(
                failed=[failure], total_attempted=1, attempted_labels=("deadzones",)
            )
        )
        readback = MagicMock()
        shell.restore_point_service.read_current_state_with_provenance = readback
        self._full_ui(shell)
        self._scan(shell, _export_dict())

        with patch("zd_app.ui.app_shell.time.sleep") as sleep_mock:
            shell.safe_import_apply(apply_to_controller=True)

        audit = shell._safe_import_result.audit
        self.assertEqual(audit.controller_write, "sent")
        self.assertFalse(audit.verified)
        self.assertFalse(audit.verify_read_failed)
        self.assertEqual(audit.verify_mismatched, [])
        self.assertEqual(audit.verify_unverifiable, [])
        readback.assert_not_called()
        sleep_mock.assert_called_once()
        found = shell._last_apply_result.readback_verification
        self.assertEqual([field.field_name for field in found.fields if field.write_problem == "failed"][:1], ["vibration"])

    def test_failed_apply_shows_only_failure_modal_not_result_modal(self) -> None:
        # A5: on a partial/failed Save + Apply, the per-field failure modal
        # (with Retry) must be the single visible modal. Creating the "Saved as"
        # result modal in the same completion pass too stacks two modals, and
        # per the benched modal law (see _defer_modal_swap) the second never
        # renders — which would hide the failure breakdown the user needs. This
        # matches the regular profile-apply path, which shows only the failure
        # modal. The "Saved as <name>" outcome stays in the result banner.
        shell = make_shell(settings_service=MagicMock())
        shell.last_controller_snapshot = _snapshot()
        failure = ApplyFailure(
            setting_label="deadzones", error="write failed", is_transient=False
        )
        shell._apply_snapshot_to_controller = MagicMock(
            return_value=ApplyResult(
                failed=[failure], total_attempted=1, attempted_labels=("deadzones",)
            )
        )
        shell.restore_point_service.read_current_state_with_provenance = MagicMock()
        self._full_ui(shell)
        self._scan(shell, _export_dict())

        with patch("zd_app.ui.app_shell.time.sleep"):
            shell.safe_import_apply(apply_to_controller=True)

        # The failure modal (with Retry) is the single visible modal; the
        # "Saved as" result modal must NOT be created alongside it.
        self.assertTrue(dpg.does_item_exist("apply_failure_modal"))
        self.assertFalse(dpg.does_item_exist(safe_import.RESULT_MODAL))
        joined = "\n".join(self._labels("apply_failure_modal"))
        self.assertIn(i18n.t("apply.retry_failed_button"), joined)

    def test_settle_sleep_precedes_readback(self) -> None:
        # The verify read must give the firmware its post-burst quiet interval
        # (POST_APPLY_READ_SETTLE_S) BEFORE the feature-report read batch.
        shell, applied = self._apply_shell()
        order: list = []

        def record_read():
            order.append("read")
            return applied["snapshot"], {}, {}

        shell.restore_point_service.read_current_state_with_provenance = MagicMock(
            side_effect=record_read
        )
        with patch(
            "zd_app.ui.app_shell.time.sleep",
            side_effect=lambda s: order.append(("sleep", s)),
        ):
            shell.safe_import_apply(apply_to_controller=True)

        settle = ("sleep", app_shell_module.POST_APPLY_READ_SETTLE_S)
        self.assertIn(settle, order)
        self.assertLess(order.index(settle), order.index("read"))

    def test_missing_restore_point_service_aborts_before_apply(self) -> None:
        shell, applied = self._apply_shell()
        shell.restore_point_service = None
        shell.settings_service.get_all_settings = MagicMock(
            side_effect=lambda: applied["snapshot"]
        )
        with patch("zd_app.ui.app_shell.time.sleep"):
            shell.safe_import_apply(apply_to_controller=True)

        audit = shell._safe_import_result.audit
        self.assertEqual(audit.controller_write, "aborted")
        self.assertTrue(audit.aborted_no_restore_point)
        self.assertNotIn("snapshot", applied)
        shell.settings_service.get_all_settings.assert_not_called()


class ProfilesPageTests(_DpgTestCase):
    def test_import_button_opens_safe_import(self) -> None:
        shell = make_shell(settings_service=MagicMock())
        shell.open_safe_import = MagicMock()
        self._full_ui(shell)
        found = [
            item
            for item in dpg.get_all_items()
            if dpg.get_item_label(item) == i18n.t("page.profiles.choose")
        ]
        self.assertEqual(len(found), 1)
        dpg.get_item_callback(found[0])()
        shell.open_safe_import.assert_called_once()


class CopyDisciplineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.locale_dir = Path("zd_app/i18n/locales")
        self.en = json.loads((self.locale_dir / "en.json").read_text(encoding="utf-8"))
        self.zh = json.loads((self.locale_dir / "zh-CN.json").read_text(encoding="utf-8"))

    def test_safe_import_and_badge_namespaces_have_parity(self) -> None:
        for prefix in ("safe_import.", "badge."):
            en_keys = {k for k in self.en if k.startswith(prefix)}
            zh_keys = {k for k in self.zh if k.startswith(prefix)}
            self.assertEqual(en_keys, zh_keys)
            self.assertGreater(len(en_keys), 0)

    def test_no_banned_tournament_or_bansafe_claims(self) -> None:
        # Per the no-claims policy: no positive tournament/ban/anti-cheat *claims*. The
        # approved disclaimer "...not a tournament or anti-cheat certification"
        # is a negation and is allowed, so we match specific banned phrases.
        banned = (
            "tournament-safe",
            "tournament safe",
            "tournament-approved",
            "tournament approved",
            "tournament-certified",
            "ban-safe",
            "ban safe",
            "anti-cheat safe",
            "ban-proof",
            "competitive-approved",
            "guaranteed safe",
            "cannot get you banned",
        )
        for data in (self.en, self.zh):
            for key, value in data.items():
                if not (key.startswith("safe_import.") or key.startswith("badge.")):
                    continue
                lowered = value.lower()
                for phrase in banned:
                    self.assertNotIn(phrase, lowered, f"{key}: {value!r}")

    def test_trust_statement_present_in_both_locales(self) -> None:
        self.assertIn("safe_import.trust_statement", self.en)
        self.assertIn("safe_import.trust_statement", self.zh)
        self.assertNotEqual(self.en["safe_import.trust_statement"], self.zh["safe_import.trust_statement"])


class AboutTrustStatementTests(_DpgTestCase):
    def test_about_renders_security_trust_statement(self) -> None:
        from zd_app.ui.screens import about

        shell = make_shell(settings_service=MagicMock())
        with dpg.window():
            with dpg.child_window(tag="content_region"):
                pass
            about.build(shell, "content_region")
        self.assertTrue(dpg.does_item_exist("about_security_trust_statement"))
        self.assertEqual(
            dpg.get_value("about_security_trust_statement"),
            i18n.t("safe_import.trust_statement"),
        )


class DeviceSettingsHelpersTests(unittest.TestCase):
    """Device settings: shared device-settings helpers + maps."""

    def test_device_setting_keys_match_snapshot_field_category(self) -> None:
        # The UI's field-category map must mark exactly the shared DEVICE keys
        # as DEVICE (Save As exclusion + per-card badge agree).
        device_in_map = {
            key
            for key, category in model.SNAPSHOT_FIELD_CATEGORY.items()
            if category is RiskCategory.DEVICE
        }
        self.assertEqual(device_in_map, set(model.DEVICE_SETTING_KEYS))

    def test_filtered_snapshot_clears_step_size_with_device(self) -> None:
        # Adding step_size → DEVICE means filtered_snapshot also nulls it when
        # DEVICE is excluded.
        original = _snapshot(step_size=120)
        keep = {RiskCategory.FEEL, RiskCategory.LAYOUT, RiskCategory.COSMETIC}
        cleared = model.filtered_snapshot(original, keep)
        self.assertIsNone(cleared.step_size)


if __name__ == "__main__":
    unittest.main()
