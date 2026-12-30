"""Table-driven forbidden-phrase and claim-boundary tests.

Enforces honesty boundaries across Restore Points and Controller Health Report:
- User-facing i18n strings across all three locales (en, zh-CN, ko)
- Dataclass field names, enum values, and JSON/Markdown exporter outputs
- Verbatim presence of the required claim-boundary statements in exports
"""

from __future__ import annotations

import dataclasses
import json
import math
import unittest
from pathlib import Path
from typing import Any, Iterator

from zd_app.services.health_report import (
    CLAIM_BOUNDARY_PARAGRAPH as HR_CLAIM_BOUNDARY_PARAGRAPH,
    DeviceContext,
    HealthReport,
    Sample,
    compute_overall_status,
    compute_stick_range,
    compute_stick_rest_noise,
    compute_trigger_range,
    to_json,
    to_json_dict,
    to_markdown,
)
from zd_app.services.health_report.models import (
    StickRangeReport,
    StickRestNoiseReport,
    TriggerRangeReport,
)
from zd_app.services.restore_points import (
    CLAIM_BOUNDARY_PARAGRAPH as RP_CLAIM_BOUNDARY_PARAGRAPH,
    CLAIM_BOUNDARY_SHORT_UI as RP_CLAIM_BOUNDARY_SHORT_UI,
)
from zd_app.services.settings_service import (
    AxisInversion,
    ButtonMapping,
    ButtonSlot,
    ControllerButtonTarget,
    ControllerSnapshot,
    LightingMode,
    LightingSettings,
    LightingZone,
    PollingRate,
    RgbColor,
    SensitivityAnchor,
    StickDeadzones,
    TriggerMode,
    TriggerSettings,
    TriggerVibrationMode,
    VibrationSettings,
)
from zd_app.storage import restore_point_models
from zd_app.storage.restore_point_models import (
    CaptureSource,
    CoverageCategory,
    CoverageState,
    DeviceIdentity,
    FieldCoverage,
    IdentityConfidence,
    KIND,
    RestoreAttemptRecord,
    RestorePoint,
    RestorePointCoverage,
    RestorePointTrigger,
    RestoreResultLabel,
    SCHEMA_VERSION,
    restore_point_to_dict,
)

LOCALE_DIR = Path("zd_app/i18n/locales")
LOCALES: tuple[str, ...] = ("en", "zh-CN", "ko")

RESTORE_POINT_FORBIDDEN_TOKENS: tuple[str, ...] = (
    "factory_backup",
    "factory_restore",
    "factory_image",
    "full_backup",
    "complete_backup",
    "clone",
    "calibration_backup",
    "firmware_backup",
    "guaranteed_rollback",
    "factory",
    "backup",
)

RESTORE_POINT_DENIAL_KEYS = frozenset({
    "restore_points.list.empty_state",
    "restore_points.list.footer_caveat",
})

RESTORE_POINT_DENIAL_MARKERS: dict[str, str] = {
    "en": "not factory backups",
    "zh-CN": "\u5e76\u975e\u51fa\u5382\u5907\u4efd",
    "ko": "\ucd9c\uace0 \uc0c1\ud0dc \ubc31\uc5c5\uc774 \uc544\ub2d9\ub2c8\ub2e4",
}

HEALTH_REPORT_FORBIDDEN_PHRASES: tuple[str, ...] = (
    "input latency",
    "input lag",
    "latency",
    "lag",
    "usb polling verified",
    "true polling rate",
    "true 8000 hz",
    "bus-level polling",
    "ban-safe",
    "ban safe",
    "tournament-approved",
    "tournament approved",
    "anti-cheat safe",
    "calibrated",
    "factory calibration",
    "lab-grade",
    "health score",
    "hardware health",
    "firmware bug",
    "defect detected",
)

HEALTH_REPORT_FORBIDDEN_FIELDS: tuple[str, ...] = (
    "true_polling_rate",
    "usb_polling_verified",
    "latency_ms",
    "input_lag",
    "hardware_health_score",
    "calibrated_center",
    "defect_detected",
)

I18N_SURFACE_SPECS = (
    {
        "surface": "restore_points",
        "prefix": "restore_points.",
        "nav_key": "nav.restore_points",
        "banned": RESTORE_POINT_FORBIDDEN_TOKENS,
        "denial_keys": RESTORE_POINT_DENIAL_KEYS,
        "denial_markers": RESTORE_POINT_DENIAL_MARKERS,
        "min_keys": 30,
    },
    {
        "surface": "health_report",
        "prefix": "health_report.",
        "nav_key": "nav.health_report",
        "banned": HEALTH_REPORT_FORBIDDEN_PHRASES,
        "denial_keys": frozenset(),
        "denial_markers": {},
        "min_keys": 30,
    },
)


def _walk_keys(node: Any) -> Iterator[str]:
    if isinstance(node, dict):
        for k, v in node.items():
            yield str(k)
            yield from _walk_keys(v)
    elif isinstance(node, (list, tuple)):
        for item in node:
            yield from _walk_keys(item)


def _walk_strings(node: Any) -> Iterator[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for k, v in node.items():
            if isinstance(k, str):
                yield k
            yield from _walk_strings(v)
    elif isinstance(node, (list, tuple)):
        for item in node:
            yield from _walk_strings(item)


def _walk_dataclass_fields(cls: type) -> Iterator[str]:
    if not dataclasses.is_dataclass(cls):
        return
    for f in dataclasses.fields(cls):
        yield f.name
        if isinstance(f.type, type) and dataclasses.is_dataclass(f.type):
            yield from _walk_dataclass_fields(f.type)


def _sample_restore_point() -> RestorePoint:
    snapshot = ControllerSnapshot(
        polling_rate=PollingRate.HZ_1000,
        vibration=VibrationSettings(10, 20, 30, 40, TriggerVibrationMode.NATIVE),
        deadzones=StickDeadzones(5, 6, 90, 91),
        axis_inversion_left=AxisInversion(False, False),
        axis_inversion_right=AxisInversion(False, False),
        sensitivity_left=(SensitivityAnchor(0, 0), SensitivityAnchor(50, 50), SensitivityAnchor(100, 100)),
        sensitivity_right=(SensitivityAnchor(0, 0), SensitivityAnchor(50, 50), SensitivityAnchor(100, 100)),
        trigger_left=TriggerSettings(0, 100, TriggerMode.LONG),
        trigger_right=TriggerSettings(0, 100, TriggerMode.LONG),
        button_bindings={ButtonSlot.A: ButtonMapping.controller_button(ControllerButtonTarget.B)},
        lighting_zones={
            LightingZone.HOME: LightingSettings(True, LightingMode.ALWAYS_ON, 200, RgbColor(10, 20, 30)),
        },
        motion_settings=None,
        back_paddle_bindings={},
        step_size=128,
    )
    coverage = RestorePointCoverage(
        captured_supported_count=2,
        total_supported_count=13,
        capture_source=CaptureSource.FRESH_READ,
        fields={
            "polling_rate": FieldCoverage(CoverageState.CAPTURED, True, True, CoverageCategory.DEVICE),
            "lighting_zones": FieldCoverage(
                CoverageState.PARTIAL, True, True, CoverageCategory.COSMETIC,
                note="Only the home zone was captured during this read.",
            ),
        },
    )
    return RestorePoint(
        schema_version=SCHEMA_VERSION,
        kind=KIND,
        id="rp_20260524_190355_9b42de",
        created_at="2026-05-24T19:03:55Z",
        app_version="2.0.0",
        app_build_commit=None,
        title="Before Safe Import \u2014 2026-05-24 19:03",
        trigger=RestorePointTrigger(
            type="before_safe_import_apply",
            source_label="Safe Import",
            reason="Created before applying imported profile to controller",
        ),
        device_identity=DeviceIdentity(
            vid="413D", pid="2104", product_string="ZD Ultimate Legend",
            firmware_version="1.18", identity_confidence=IdentityConfidence.READABLE,
        ),
        snapshot=snapshot,
        coverage=coverage,
        last_restore_attempt=RestoreAttemptRecord(
            attempted_at="2026-05-24T19:05:11Z",
            label=RestoreResultLabel.VERIFIED,
            attempted=3, wrote_succeeded=3, write_failed=0,
            verified_matched=3, could_not_verify=0, mismatched=0,
        ),
    )


def _sample_health_report() -> HealthReport:
    rest = [
        Sample(i * 1_000_000, i, (i % 7) - 3, (i % 5) - 2, (i % 11) - 5, (i % 13) - 6, 0, 0)
        for i in range(600)
    ]
    rot = [
        Sample(
            (600 + i) * 1_000_000, 600 + i,
            int(85 * math.cos((i / 640) * 4.0 * math.pi)),
            int(85 * math.sin((i / 640) * 4.0 * math.pi)),
            int(85 * math.cos((i / 640) * 4.0 * math.pi)),
            int(85 * math.sin((i / 640) * 4.0 * math.pi)),
            0, 0,
        )
        for i in range(640)
    ]
    trig = [
        Sample(
            (1240 + i) * 1_000_000, 1240 + i, 0, 0, 0, 0,
            int(255 * (i / 60)) if i < 60 else int(255 * (1 - (i - 60) / 60)),
            int(255 * (i / 60)) if i < 60 else int(255 * (1 - (i - 60) / 60)),
        )
        for i in range(120)
    ]
    rl = compute_stick_rest_noise(rest, side="left")
    rr = compute_stick_rest_noise(rest, side="right")
    gl = compute_stick_range(rot, side="left", center_xy=(rl.median_center_x, rl.median_center_y))
    gr = compute_stick_range(rot, side="right", center_xy=(rr.median_center_x, rr.median_center_y))
    tl = compute_trigger_range(trig, side="left")
    tr = compute_trigger_range(trig, side="right")
    return HealthReport(
        app_version="2.0.0",
        app_build_commit="testhash",
        generated_at_local="2026-05-22T20:00:00-07:00",
        device=DeviceContext("ZD Ultimate Legend", 1000, "Apex"),
        stick_rest_noise=StickRestNoiseReport(left=rl, right=rr),
        stick_range=StickRangeReport(left=gl, right=gr),
        trigger_range=TriggerRangeReport(left=tl, right=tr),
        overall_status=compute_overall_status(
            left_rest=rl, right_rest=rr, left_range=gl, right_range=gr,
            left_trigger=tl, right_trigger=tr,
        ),
        caveats=(
            "Movement detected during the rest sample; retest suggested.",
            "Triggers may not have reached the bottom; retest if results look low.",
        ),
    )


class ClaimBoundaryTests(unittest.TestCase):
    def _load_locale(self, locale: str) -> dict[str, str]:
        return json.loads((LOCALE_DIR / f"{locale}.json").read_text(encoding="utf-8"))

    def test_i18n_surfaces_forbidden_phrases_and_denial_copy(self) -> None:
        locale_data = {loc: self._load_locale(loc) for loc in LOCALES}
        for spec in I18N_SURFACE_SPECS:
            surface = spec["surface"]
            per_locale_keys: dict[str, set[str]] = {}
            for loc in LOCALES:
                scoped = {
                    k: v for k, v in locale_data[loc].items()
                    if k.startswith(spec["prefix"]) or k == spec["nav_key"]
                }
                per_locale_keys[loc] = set(scoped)
                self.assertGreater(len(scoped), spec["min_keys"], f"{surface}/{loc} matched too few keys")
                for key, value in scoped.items():
                    if key in spec["denial_keys"]:
                        continue
                    lower = value.lower()
                    for phrase in spec["banned"]:
                        with self.subTest(surface=surface, locale=loc, key=key, phrase=phrase):
                            self.assertNotIn(
                                phrase, lower,
                                f"{loc} {key!r} ({value!r}) contains forbidden {phrase!r}",
                            )
                marker = spec["denial_markers"].get(loc)
                if marker:
                    for key in spec["denial_keys"]:
                        with self.subTest(surface=surface, locale=loc, denial_key=key):
                            self.assertIn(marker, scoped[key])
            en_keys = per_locale_keys["en"]
            for loc in LOCALES[1:]:
                with self.subTest(surface=surface, parity_locale=loc):
                    self.assertEqual(en_keys, per_locale_keys[loc])

    def test_model_and_export_field_and_enum_names(self) -> None:
        rp_classes = [
            getattr(restore_point_models, name)
            for name in dir(restore_point_models)
            if isinstance(getattr(restore_point_models, name), type)
            and dataclasses.is_dataclass(getattr(restore_point_models, name))
        ]
        rp_payload = restore_point_to_dict(_sample_restore_point())
        hr_classes = (HealthReport, StickRestNoiseReport, StickRangeReport, TriggerRangeReport, DeviceContext)
        hr_payload = to_json_dict(_sample_health_report())

        # Substring-banned Restore Point identifiers: dataclass fields, enum values, JSON keys.
        rp_surfaces = (
            ("rp_dataclass_fields", [(f"{c.__name__}.{f.name}", f.name) for c in rp_classes for f in dataclasses.fields(c)]),
            ("rp_enum_values", [
                (f"{e.__name__}.{m.name}={m.value}", m.value)
                for e in (CoverageState, CoverageCategory, CaptureSource, RestoreResultLabel)
                for m in e
            ]),
            ("rp_json_keys", [(k, k) for k in _walk_keys(rp_payload)]),
        )
        for surface_name, items in rp_surfaces:
            for label, target in items:
                lower = target.lower()
                for token in RESTORE_POINT_FORBIDDEN_TOKENS:
                    with self.subTest(surface=surface_name, item=label, token=token):
                        self.assertNotIn(token, lower, f"{surface_name}: {label!r} contains {token!r}")

        # Exact-name-banned Health Report identifiers: dataclass fields & JSON keys.
        hr_field_names = {name for cls in hr_classes for name in _walk_dataclass_fields(cls)}
        hr_json_keys = set(_walk_keys(hr_payload))
        for surface_name, names in (("hr_dataclass_fields", hr_field_names), ("hr_json_keys", hr_json_keys)):
            for forbidden in HEALTH_REPORT_FORBIDDEN_FIELDS:
                with self.subTest(surface=surface_name, forbidden=forbidden):
                    self.assertNotIn(forbidden, names)
        self.assertEqual(
            {p.lower() for p in HEALTH_REPORT_FORBIDDEN_PHRASES}
            & {f.lower() for f in HEALTH_REPORT_FORBIDDEN_FIELDS},
            set(),
        )

    def test_health_report_exporters_forbid_overclaims_and_embed_boundary(self) -> None:
        report = _sample_health_report()
        md = to_markdown(report)
        data = to_json_dict(report)
        raw_json = to_json(report)

        self.assertIn(HR_CLAIM_BOUNDARY_PARAGRAPH, md)
        self.assertEqual(data["claim_boundary_paragraph"], HR_CLAIM_BOUNDARY_PARAGRAPH)
        self.assertIn(HR_CLAIM_BOUNDARY_PARAGRAPH, raw_json)

        md_scannable = md.replace(HR_CLAIM_BOUNDARY_PARAGRAPH, "").lower()
        for phrase in HEALTH_REPORT_FORBIDDEN_PHRASES:
            with self.subTest(surface="hr_markdown", phrase=phrase):
                self.assertNotIn(phrase, md_scannable)

        for text in _walk_strings(data):
            if text == HR_CLAIM_BOUNDARY_PARAGRAPH:
                continue
            lower = text.lower()
            for phrase in HEALTH_REPORT_FORBIDDEN_PHRASES:
                with self.subTest(surface="hr_json_values", phrase=phrase, text=text):
                    self.assertNotIn(phrase, lower)

    def test_restore_point_claim_boundary_constants_and_v2_export(self) -> None:
        self.assertIn("not a factory image", RP_CLAIM_BOUNDARY_PARAGRAPH)
        self.assertIn("firmware backup", RP_CLAIM_BOUNDARY_PARAGRAPH)
        self.assertTrue(RP_CLAIM_BOUNDARY_PARAGRAPH.startswith("Restore Points save the controller settings"))
        self.assertTrue(RP_CLAIM_BOUNDARY_PARAGRAPH.endswith("missing, failed, or mismatched fields."))

        self.assertIn("not factory backups", RP_CLAIM_BOUNDARY_SHORT_UI.lower())
        self.assertTrue(RP_CLAIM_BOUNDARY_SHORT_UI.startswith("Restore Points capture app-supported, app-readable settings."))
        self.assertTrue(RP_CLAIM_BOUNDARY_SHORT_UI.endswith("could not be read, or did not match."))

        payload = restore_point_to_dict(_sample_restore_point())
        self.assertEqual(payload["schema_version"], 2)
        self.assertEqual(payload["claim_boundary_paragraph"], RP_CLAIM_BOUNDARY_PARAGRAPH)
        self.assertEqual(payload["claim_boundary_short"], RP_CLAIM_BOUNDARY_SHORT_UI)


if __name__ == "__main__":
    unittest.main()
