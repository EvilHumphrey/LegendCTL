"""Tests for the RestorePointService capture + restore flows.

The service is exercised against a stub SettingsService that lets each test
choose which fresh-read getters return a value vs raise / return None. The
apply coordinator is a real :class:`SettingsApplyCoordinator` wrapping the
same stub, so the test setup mirrors the real wiring with no production-code
mocks.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Optional
from unittest.mock import MagicMock, patch

from zd_app.services.restore_point_service import (
    any_read_succeeded,
    ControllerPresenceChangedError,
    RestorePointService,
    RestorePreviewOutdatedError,
    _COLLECTION_FIELDS,
    _SCALAR_FIELDS,
    _build_field_outcomes,
    _filter_snapshot_for_restore,
    restorable_field_names,
    verify_applied_snapshot,
)
from zd_app.services.settings_apply_coordinator import (
    ApplyResult,
    SettingsApplyCoordinator,
)
from zd_app.services.write_verification import apply_labels_for
from zd_app.services.settings_service import (
    AxisInversion,
    BackPaddleBinding,
    ButtonMapping,
    ButtonSlot,
    ControllerButtonTarget,
    ControllerSnapshot,
    LightingMode,
    LightingSettings,
    LightingZone,
    MacroSlot,
    PaddleStep,
    MotionMappingMode,
    MotionMappingTarget,
    MotionSettings,
    PollingRate,
    RgbColor,
    SENSITIVITY_STICK_LEFT,
    SENSITIVITY_STICK_RIGHT,
    SensitivityAnchor,
    SetAxisInversionOutcome,
    SetAxisInversionResult,
    SetBackPaddleBindingOutcome,
    SetBackPaddleBindingResult,
    SetButtonBindingOutcome,
    SetButtonBindingResult,
    SetDeadzoneOutcome,
    SetDeadzoneResult,
    SetLightingOutcome,
    SetLightingResult,
    SetPollingRateOutcome,
    SetPollingRateResult,
    SetSensitivityCurveOutcome,
    SetSensitivityCurveResult,
    SetStepSizeOutcome,
    SetStepSizeResult,
    SetTriggerSettingsOutcome,
    SetTriggerSettingsResult,
    SetVibrationOutcome,
    SetVibrationResult,
    StickDeadzones,
    TriggerMode,
    TriggerSettings,
    TriggerVibrationMode,
    VibrationSettings,
    WriteOutcome,
)
from zd_app.storage._import_guards import MAX_IMPORT_BYTES
from zd_app.storage.restore_point_models import (
    CaptureSource,
    CoverageState,
    DeviceIdentity,
    IdentityConfidence,
    RestorePointTrigger,
    RestoreResult,
    RestoreResultLabel,
)
from zd_app.storage.restore_point_store import RestorePointStore, RestorePointStoreError


# ---------------------------------------------------------------------------
# Stubs
# ---------------------------------------------------------------------------


class _StubSettingsService:
    """Captures the read-path return values + records the write calls.

    A real :class:`SettingsService` requires a Windows HID device. The stub
    is intentionally tight: every getter returns the value its public
    ``get_*`` would return on success (or None for "read failed"), and every
    setter returns a real ``Set*Result`` so the apply coordinator's success
    classification can run unchanged.
    """

    def __init__(self) -> None:
        self.polling_rate: Optional[PollingRate] = None
        self.vibration: Optional[VibrationSettings] = None
        self.deadzones: Optional[StickDeadzones] = None
        self.axis_inversion: Optional[tuple[AxisInversion, AxisInversion]] = None
        self.sensitivity: Optional[tuple[
            tuple[SensitivityAnchor, SensitivityAnchor, SensitivityAnchor],
            tuple[SensitivityAnchor, SensitivityAnchor, SensitivityAnchor],
        ]] = None
        self.trigger: Optional[tuple[TriggerSettings, TriggerSettings]] = None
        self.motion: Optional[MotionSettings] = None
        self.step_size: Optional[int] = None
        self.button_bindings: dict[ButtonSlot, ButtonMapping] = {}
        self.lighting_zones: dict[LightingZone, LightingSettings] = {}
        self.back_paddles: dict[MacroSlot, BackPaddleBinding] = {}

        # 8-point (cat 0x86) sensitivity, modelled like the real service: a
        # legacy device reports not-capable and returns None for both curves.
        # A capable-device test flips ``supports_8point`` True and sets the two
        # curves. ``get_sensitivity_curve_8point`` keys off the same stick
        # selectors the production read path passes.
        self.supports_8point: bool = False
        self.sensitivity_8point: Optional[tuple[
            tuple[SensitivityAnchor, ...],
            tuple[SensitivityAnchor, ...],
        ]] = None

        # Failure injection: setter labels that should fail.
        self.fail_labels: set[str] = set()
        self.write_calls: list[str] = []
        self.bindings_seen: dict[ButtonSlot, ButtonMapping] = {}

    # -- getters ------------------------------------------------------------

    def get_polling_rate(self) -> Optional[PollingRate]:
        return self.polling_rate

    def get_vibration(self) -> Optional[VibrationSettings]:
        return self.vibration

    def get_deadzones(self) -> Optional[StickDeadzones]:
        return self.deadzones

    def get_axis_inversion(self):
        return self.axis_inversion

    def get_sensitivity_curves(self):
        return self.sensitivity

    def supports_8point_sensitivity(self) -> bool:
        return self.supports_8point

    def get_sensitivity_curve_8point(self, stick: int):
        if self.sensitivity_8point is None:
            return None
        if stick == SENSITIVITY_STICK_LEFT:
            return self.sensitivity_8point[0]
        if stick == SENSITIVITY_STICK_RIGHT:
            return self.sensitivity_8point[1]
        return None

    def get_trigger_settings(self):
        return self.trigger

    def get_motion_settings(self):
        return self.motion

    def get_step_size(self) -> Optional[int]:
        return self.step_size

    def get_button_binding(self, slot: ButtonSlot) -> Optional[ButtonMapping]:
        mapping = self.button_bindings.get(slot)
        if mapping is not None:
            self.bindings_seen[slot] = mapping
        return mapping

    def last_seen_button_binding(self, slot: ButtonSlot) -> Optional[ButtonMapping]:
        return self.bindings_seen.get(slot)

    def get_zone_lighting(self, zone: LightingZone) -> Optional[LightingSettings]:
        return self.lighting_zones.get(zone)

    def get_back_paddle_binding(self, slot):
        return self.back_paddles.get(slot)

    # -- setters ------------------------------------------------------------

    def _result_for(
        self,
        label: str,
        ok_factory: Callable[[], Any],
        fail_factory: Callable[[], Any],
    ):
        self.write_calls.append(label)
        if label in self.fail_labels:
            return fail_factory()
        return ok_factory()

    def set_polling_rate(self, rate: PollingRate) -> SetPollingRateResult:
        return self._result_for(
            "polling",
            lambda: SetPollingRateResult(
                outcome=SetPollingRateOutcome.OK,
                rate=rate,
                error_code=None,
                bytes_written=65,
                payload_hex=None,
                elapsed_ms=1,
            ),
            lambda: SetPollingRateResult(
                outcome=SetPollingRateOutcome.WRITE_FAILED,
                rate=rate,
                error_code=5,
                bytes_written=0,
                payload_hex=None,
                elapsed_ms=1,
            ),
        )

    def set_step_size(self, value: int) -> SetStepSizeResult:
        return self._result_for(
            "step_size",
            lambda: SetStepSizeResult(
                outcome=SetStepSizeOutcome.OK,
                value=value,
                error_code=None,
                bytes_written=65,
                payload_hex=None,
                elapsed_ms=1,
            ),
            lambda: SetStepSizeResult(
                outcome=SetStepSizeOutcome.WRITE_FAILED,
                value=value,
                error_code=5,
                bytes_written=0,
                payload_hex=None,
                elapsed_ms=1,
            ),
        )

    def set_step_size_verified(self, value: int, attempts: int = 3, settle_s: float = 0.1) -> SetStepSizeResult:
        # The apply pipeline calls the verified setter; this fake stands in for
        # the whole write+read-back op via its scripted set_step_size outcome.
        return self.set_step_size(value)

    def set_vibration(self, settings: VibrationSettings) -> SetVibrationResult:
        return self._result_for(
            "vibration",
            lambda: SetVibrationResult(
                outcome=SetVibrationOutcome.OK,
                settings=settings,
                error_code=None,
                bytes_written=65,
                payload_hex=None,
                elapsed_ms=1,
            ),
            lambda: SetVibrationResult(
                outcome=SetVibrationOutcome.WRITE_FAILED,
                settings=settings,
                error_code=5,
                bytes_written=0,
                payload_hex=None,
                elapsed_ms=1,
            ),
        )

    def set_all_deadzones(self, deadzones: StickDeadzones) -> SetDeadzoneResult:
        return self._result_for(
            "deadzones",
            lambda: SetDeadzoneResult(
                outcome=SetDeadzoneOutcome.OK,
                deadzones=deadzones,
                error_code=None,
                bytes_written=65,
                payload_hex=None,
                elapsed_ms=1,
            ),
            lambda: SetDeadzoneResult(
                outcome=SetDeadzoneOutcome.WRITE_FAILED,
                deadzones=deadzones,
                error_code=5,
                bytes_written=0,
                payload_hex=None,
                elapsed_ms=1,
            ),
        )

    def _axis_result(self, label: str, inversion: AxisInversion) -> SetAxisInversionResult:
        return self._result_for(
            label,
            lambda: SetAxisInversionResult(
                outcome=SetAxisInversionOutcome.OK,
                stick=label,
                inversion=inversion,
                error_code=None,
                bytes_written=65,
                payload_hex=None,
                elapsed_ms=1,
            ),
            lambda: SetAxisInversionResult(
                outcome=SetAxisInversionOutcome.WRITE_FAILED,
                stick=label,
                inversion=inversion,
                error_code=5,
                bytes_written=0,
                payload_hex=None,
                elapsed_ms=1,
            ),
        )

    def set_left_stick_inversion(self, inv: AxisInversion):
        return self._axis_result("axis_inv_left", inv)

    def set_right_stick_inversion(self, inv: AxisInversion):
        return self._axis_result("axis_inv_right", inv)

    def _sens_result(self, label, anchors) -> SetSensitivityCurveResult:
        return self._result_for(
            label,
            lambda: SetSensitivityCurveResult(
                outcome=SetSensitivityCurveOutcome.OK,
                anchors=anchors,
                error_code=None,
                bytes_written=65,
                payload_hex=None,
                elapsed_ms=1,
            ),
            lambda: SetSensitivityCurveResult(
                outcome=SetSensitivityCurveOutcome.WRITE_FAILED,
                anchors=anchors,
                error_code=5,
                bytes_written=0,
                payload_hex=None,
                elapsed_ms=1,
            ),
        )

    def set_left_stick_sensitivity_curve(self, anchors):
        return self._sens_result("sens_left", anchors)

    def set_right_stick_sensitivity_curve(self, anchors):
        return self._sens_result("sens_right", anchors)

    def set_left_stick_sensitivity_curve_8point(self, anchors):
        # Same coordinator label as the 3-point writer — the apply path emits
        # ``sens_left`` whether it writes 0x06 or 0x86 for that stick.
        return self._sens_result("sens_left", anchors)

    def set_right_stick_sensitivity_curve_8point(self, anchors):
        return self._sens_result("sens_right", anchors)

    def _trigger_result(self, label, settings):
        return self._result_for(
            label,
            lambda: SetTriggerSettingsResult(
                outcome=SetTriggerSettingsOutcome.OK,
                trigger=label,
                settings=settings,
                error_code=None,
                bytes_written=65,
                payload_hex=None,
                elapsed_ms=1,
            ),
            lambda: SetTriggerSettingsResult(
                outcome=SetTriggerSettingsOutcome.WRITE_FAILED,
                trigger=label,
                settings=settings,
                error_code=5,
                bytes_written=0,
                payload_hex=None,
                elapsed_ms=1,
            ),
        )

    def set_left_trigger_settings(self, settings):
        return self._trigger_result("trigger_left", settings)

    def set_right_trigger_settings(self, settings):
        return self._trigger_result("trigger_right", settings)

    def set_button_binding(self, slot: ButtonSlot, mapping: ButtonMapping):
        label = f"binding_{slot.name}"
        return self._result_for(
            label,
            lambda: SetButtonBindingResult(
                outcome=SetButtonBindingOutcome.OK,
                slot=slot,
                mapping=mapping,
                error_code=None,
                bytes_written=65,
                payload_hex=None,
                elapsed_ms=1,
            ),
            lambda: SetButtonBindingResult(
                outcome=SetButtonBindingOutcome.WRITE_FAILED,
                slot=slot,
                mapping=mapping,
                error_code=5,
                bytes_written=0,
                payload_hex=None,
                elapsed_ms=1,
            ),
        )

    def set_zone_lighting(self, zone: LightingZone, settings: LightingSettings):
        label = f"lighting_{zone.name}"
        return self._result_for(
            label,
            lambda: SetLightingResult(
                outcome=SetLightingOutcome.OK,
                zone=zone.name,
                settings=settings,
                error_code=None,
                bytes_written=65,
                payload_hex=None,
                elapsed_ms=1,
            ),
            lambda: SetLightingResult(
                outcome=SetLightingOutcome.WRITE_FAILED,
                zone=zone.name,
                settings=settings,
                error_code=5,
                bytes_written=0,
                payload_hex=None,
                elapsed_ms=1,
            ),
        )

    def set_zone_lighting_verified(self, zone: LightingZone, settings: LightingSettings, attempts: int = 3, settle_s: float = 0.1):
        # The apply pipeline calls the verified setter; this fake stands in for the
        # whole write+read-back op via its scripted set_zone_lighting outcome.
        return self.set_zone_lighting(zone, settings)

    def set_back_paddle_binding(self, slot, binding):
        label = f"back_paddle_{slot.name}"
        return self._result_for(
            label,
            lambda: SetBackPaddleBindingResult(
                outcome=SetBackPaddleBindingOutcome.OK,
                slot=slot,
                binding=binding,
                error_code=None,
                bytes_written=65,
                payload_hex=None,
                elapsed_ms=1,
            ),
            lambda: SetBackPaddleBindingResult(
                outcome=SetBackPaddleBindingOutcome.WRITE_FAILED,
                slot=slot,
                binding=binding,
                error_code=5,
                bytes_written=0,
                payload_hex=None,
                elapsed_ms=1,
            ),
        )


def _make_service(
    *,
    tmpdir: str,
    settings_stub: Optional[_StubSettingsService] = None,
    clock_now: float = 1000.0,
) -> tuple[RestorePointService, _StubSettingsService, RestorePointStore]:
    stub = settings_stub if settings_stub is not None else _StubSettingsService()
    store = RestorePointStore(tmpdir)
    coordinator = SettingsApplyCoordinator(stub, field_trailer_delay_s=0, step_size_trailer_delay_s=0)  # type: ignore[arg-type]
    id_counter = {"n": 0}

    def _next_id(_moment) -> str:
        n = id_counter["n"]
        id_counter["n"] += 1
        # Hex tail must be exactly 6 chars per FILENAME_PATTERN.
        return f"rp_20260524_190355_{n:06x}"

    service = RestorePointService(
        store=store,
        settings_service=stub,  # type: ignore[arg-type]
        apply_coordinator=coordinator,
        app_version="2.0.0-test",
        app_build_commit="abc1234",
        clock=lambda: clock_now,
        utc_now=lambda: datetime(2026, 5, 24, 19, 3, 55, tzinfo=timezone.utc),
        id_factory=_next_id,
    )
    return service, stub, store


def _prepare_and_restore(
    service: RestorePointService,
    rp_id: str,
    *,
    excluded_fields: Optional[set[str]] = None,
    presence_guard=None,
) -> RestoreResult:
    """Drive the supported prepare/confirm/restore service contract."""

    prepared = service.prepare_restore(rp_id, excluded_fields=excluded_fields)
    return service.restore(
        prepared,
        acknowledge_identity_unknown=True,
        presence_guard=presence_guard,
    )


def _full_populated_stub() -> _StubSettingsService:
    stub = _StubSettingsService()
    stub.polling_rate = PollingRate.HZ_1000
    stub.step_size = 128
    stub.vibration = VibrationSettings(10, 20, 30, 40, TriggerVibrationMode.NATIVE)
    stub.deadzones = StickDeadzones(5, 6, 90, 91)
    stub.axis_inversion = (AxisInversion(False, False), AxisInversion(False, False))
    stub.sensitivity = (
        (SensitivityAnchor(0, 0), SensitivityAnchor(50, 50), SensitivityAnchor(100, 100)),
        (SensitivityAnchor(0, 0), SensitivityAnchor(50, 50), SensitivityAnchor(100, 100)),
    )
    stub.trigger = (
        TriggerSettings(0, 100, TriggerMode.LONG),
        TriggerSettings(0, 100, TriggerMode.LONG),
    )
    stub.motion = MotionSettings(
        MotionMappingTarget.LEFT_JOYSTICK,
        0x06,
        MotionMappingMode.INSTANT,
        42,
    )
    stub.button_bindings = {
        ButtonSlot.A: ButtonMapping.controller_button(ControllerButtonTarget.B),
    }
    stub.lighting_zones = {
        LightingZone.HOME: LightingSettings(
            True, LightingMode.ALWAYS_ON, 200, RgbColor(10, 20, 30)
        ),
    }
    return stub


# 8-point curves for the capable-device restore tests. Distinct per stick (and
# distinct from the 3-point curve in _full_populated_stub) so a verify mismatch
# is unambiguous.
_LEFT_8POINT = tuple(SensitivityAnchor(i * 10, i * 10) for i in range(8))
_RIGHT_8POINT = tuple(SensitivityAnchor(i * 10, min(100, i * 12)) for i in range(8))


def _full_populated_stub_8point() -> _StubSettingsService:
    """Capable 1.2.9 / fw-1.24 stub: everything :func:`_full_populated_stub`
    records, plus cat-0x86 capability and a distinct 8-point curve per stick.
    """

    stub = _full_populated_stub()
    stub.supports_8point = True
    stub.sensitivity_8point = (_LEFT_8POINT, _RIGHT_8POINT)
    return stub


def _basic_trigger() -> RestorePointTrigger:
    return RestorePointTrigger(
        type="before_safe_import_apply",
        source_label="Safe Import",
        reason="Created before applying imported profile to controller",
    )


def _identity() -> DeviceIdentity:
    return DeviceIdentity(
        vid="413D",
        pid="2104",
        product_string="ZD Ultimate Legend",
        firmware_version="1.18",
        identity_confidence=IdentityConfidence.READABLE,
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class ReuseIdenticalCaptureTests(unittest.TestCase):
    _TRIGGER = RestorePointTrigger(
        type="first_readable_connect", source_label="First read", reason="test"
    )

    def _capture(self, service):
        return service.capture(self._TRIGGER, reuse_identical=True)

    def test_an_unchanged_controller_adds_no_second_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, stub, store = _make_service(tmpdir=tmp)
            stub.polling_rate = PollingRate.HZ_4000
            stub.step_size = 255
            first = self._capture(service)
            self.assertEqual(self._capture(service).id, first.id)
            self.assertEqual(len(store.list()[0]), 1)

    def test_a_changed_or_differently_read_setting_is_saved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, stub, store = _make_service(tmpdir=tmp)
            stub.polling_rate = PollingRate.HZ_4000
            stub.step_size = 255
            self._capture(service)
            stub.step_size = 200
            self._capture(service)
            stub.step_size = None
            self._capture(service)
            self.assertEqual(len(store.list()[0]), 3)

    def test_only_copies_that_cleanup_keeps_are_reused(self) -> None:
        # B sits between A and C, where cleanup may remove it.
        with tempfile.TemporaryDirectory() as tmp:
            service, stub, store = _make_service(tmpdir=tmp)
            moments = iter(range(4))
            service._utc_now = lambda: datetime(
                2026, 5, 24, 19, next(moments), tzinfo=timezone.utc
            )
            for step_size in (10, 20, 30, 20):
                stub.step_size = step_size
                self._capture(service)
            points = store.list()[0]
            self.assertEqual(len(points), 4)
            store.prune(max_count=1)
            self.assertEqual(
                {rp.snapshot.step_size for rp in store.list()[0]}, {10, 20}
            )

    def test_a_copy_whose_id_is_shared_is_not_reused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, stub, store = _make_service(tmpdir=tmp)
            stub.step_size = 10
            first = self._capture(service)
            source = next(Path(tmp).glob("*.json"))
            source.with_name(source.name.replace("first_readable_connect", "manual")).write_bytes(
                source.read_bytes()
            )
            self.assertEqual([rp.id for rp in store.list()[0]], [first.id] * 2)
            self.assertNotEqual(self._capture(service).id, first.id)

    def test_nothing_is_reused_while_a_point_cannot_be_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, stub, store = _make_service(tmpdir=tmp)
            stub.step_size = 10
            first = self._capture(service)
            (Path(tmp) / "locked.json").write_text("{", encoding="utf-8")
            self.assertNotEqual(self._capture(service).id, first.id)

    def test_a_controller_change_during_the_lookup_is_noticed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, stub, store = _make_service(tmpdir=tmp)
            stub.step_size = 10
            present = [True]
            listing = store.list

            def list_while_unplugged():
                present[0] = False
                return listing()

            store.list = list_while_unplugged
            self.assertIsNone(
                service.capture(
                    self._TRIGGER,
                    reuse_identical=True,
                    presence_guard=lambda: present[0],
                )
            )
            self.assertEqual(listing()[0], [])

    def test_other_captures_always_save(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, stub, store = _make_service(tmpdir=tmp)
            stub.step_size = 255
            self._capture(service)
            service.capture(self._TRIGGER)
            self.assertEqual(len(store.list()[0]), 2)


class CaptureFreshReadTests(unittest.TestCase):
    def test_oversized_capture_reports_error_without_saved_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, store = _make_service(
                tmpdir=tmp, settings_stub=_full_populated_stub()
            )
            with self.assertRaises(RestorePointStoreError):
                service.capture(_basic_trigger(), title="x" * MAX_IMPORT_BYTES)
            self.assertEqual(store.list(), ([], []))
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_fresh_read_builds_restore_point_with_fresh_capture_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, store = _make_service(
                tmpdir=tmp, settings_stub=_full_populated_stub()
            )
            rp = service.capture(_basic_trigger(), device_identity=_identity())
            self.assertIsNotNone(rp)
            assert rp is not None
            self.assertEqual(rp.coverage.capture_source, CaptureSource.FRESH_READ)
            self.assertEqual(rp.app_version, "2.0.0-test")
            self.assertEqual(rp.title, "Safe Import — 2026-05-24 19:03")
            self.assertEqual(rp.device_identity, _identity())
            # Round-trip via the store: load returns the same record.
            loaded = store.load(rp.id)
            self.assertEqual(loaded.id, rp.id)

    def test_fresh_read_with_all_failures_and_no_cache_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, store = _make_service(tmpdir=tmp)
            rp = service.capture(_basic_trigger(), device_identity=_identity())
            self.assertIsNone(rp)
            valid, _ = store.list()
            self.assertEqual(valid, [])

    def test_fresh_read_with_partial_failures_uses_fresh_with_coverage_holes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            stub.deadzones = None  # one read fails
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            rp = service.capture(_basic_trigger(), device_identity=_identity())
            self.assertIsNotNone(rp)
            assert rp is not None
            self.assertEqual(rp.coverage.capture_source, CaptureSource.FRESH_READ)
            self.assertEqual(
                rp.coverage.fields["deadzones"].state,
                CoverageState.NOT_CAPTURED,
            )
            self.assertEqual(
                rp.coverage.fields["polling_rate"].state,
                CoverageState.CAPTURED,
            )

    def test_mapping_this_app_cannot_restore_is_not_counted_or_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            stub.button_bindings = {
                **stub.button_bindings,
                ButtonSlot.B: ButtonMapping(0x01, 0x16, 0x11),
                ButtonSlot.X: ButtonMapping(0x02, 0x00, 0x04),
                ButtonSlot.Y: ButtonMapping(0x03, 0x00, 0x01),  # A macro.
            }
            service, _stub, store = _make_service(tmpdir=tmp, settings_stub=stub)
            rp = service.capture(_basic_trigger(), device_identity=_identity())
            assert rp is not None
            coverage = rp.coverage.fields["button_bindings"]
            self.assertEqual(coverage.state, CoverageState.PARTIAL)
            self.assertIn("Captured 3 of 16", coverage.note or "")
            self.assertEqual(
                set(store.load(rp.id).snapshot.button_bindings),
                {ButtonSlot.A, ButtonSlot.B, ButtonSlot.X},
            )

    def test_capture_default_title_when_none_provided(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, _store = _make_service(
                tmpdir=tmp, settings_stub=_full_populated_stub()
            )
            rp = service.capture(_basic_trigger())
            assert rp is not None
            self.assertIn("Safe Import", rp.title)


# ---------------------------------------------------------------------------
# Capture retention prune (prune_on_capture)
# ---------------------------------------------------------------------------


class _PruneRecordingStore(RestorePointStore):
    """Real store that counts prune() calls (optionally into a shared call log)."""

    def __init__(self, base_dir, call_log: Optional[list[str]] = None) -> None:
        super().__init__(base_dir)
        self.prune_calls = 0
        self._call_log = call_log

    def save(self, rp):
        if self._call_log is not None:
            self._call_log.append("save")
        return super().save(rp)

    def prune(self, **kwargs):
        self.prune_calls += 1
        if self._call_log is not None:
            self._call_log.append("prune")
        return super().prune(**kwargs)


class _LowCapStore(RestorePointStore):
    """Real store with smaller retention caps for boundary tests."""

    def __init__(self, base_dir, *, max_count: int, max_disk_mb: int = 25) -> None:
        super().__init__(base_dir)
        self._test_max_count = max_count
        self._test_max_disk_mb = max_disk_mb

    def prune(self, **kwargs):
        kwargs.setdefault("max_count", self._test_max_count)
        kwargs.setdefault("max_disk_mb", self._test_max_disk_mb)
        return super().prune(**kwargs)


class _PruneRaisingStore(RestorePointStore):
    """Real store whose prune() always raises (failure-isolation tests)."""

    def prune(self, **kwargs):
        raise RuntimeError("prune exploded")


class _LedgerCallLogRecorder:
    """Wraps a WearLedgerService so append() lands in a shared call log."""

    def __init__(self, ledger, call_log: list[str]) -> None:
        self._ledger = ledger
        self._call_log = call_log

    def append(self, *args, **kwargs):
        self._call_log.append("ledger")
        return self._ledger.append(*args, **kwargs)


def _make_prune_service(
    store: RestorePointStore,
    *,
    wear_ledger=None,
    prune_on_capture: bool = True,
) -> RestorePointService:
    """Like :func:`_make_service` but with a caller-supplied store + a ticking
    clock — prune orders by ``created_at``, so unlike the frozen-time shared
    helper, each capture here must get a distinct timestamp."""

    stub = _full_populated_stub()
    coordinator = SettingsApplyCoordinator(stub, field_trailer_delay_s=0, step_size_trailer_delay_s=0)  # type: ignore[arg-type]
    tick = {"n": 0}

    def _next_moment() -> datetime:
        tick["n"] += 1
        return datetime(2026, 6, 10, 12, 0, tick["n"], tzinfo=timezone.utc)

    return RestorePointService(
        store=store,
        settings_service=stub,  # type: ignore[arg-type]
        apply_coordinator=coordinator,
        app_version="2.0.0-test",
        app_build_commit="abc1234",
        clock=lambda: 1000.0,
        utc_now=_next_moment,
        wear_ledger=wear_ledger,
        prune_on_capture=prune_on_capture,
    )


class CapturePruneRetentionTests(unittest.TestCase):
    """capture() prunes the vault after save + ledger."""

    def test_capture_survives_count_limit_saturated_by_manual_points(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = RestorePointStore(tmp)
            service = _make_prune_service(store)
            manual = RestorePointTrigger("manual", "Manual", "User checkpoint")
            manual_ids = set()
            for _ in range(50):
                saved = service.capture(manual)
                assert saved is not None
                manual_ids.add(saved.id)

            checkpoint = service.capture(_basic_trigger())

            assert checkpoint is not None
            self.assertEqual(store.load(checkpoint.id), checkpoint)
            valid, skipped = store.list()
            self.assertEqual(skipped, [])
            self.assertEqual({rp.id for rp in valid}, manual_ids | {checkpoint.id})

    def test_capture_survives_disk_limit_saturated_by_protected_baselines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = _LowCapStore(tmp, max_count=50, max_disk_mb=1)
            service = _make_prune_service(store, prune_on_capture=False)
            baseline_ids = set()
            for product in ("Controller A", "Controller B"):
                baseline = service.capture(
                    RestorePointTrigger("first_readable_connect", "Connect", "Baseline"),
                    device_identity=replace(_identity(), product_string=product),
                )
                assert baseline is not None
                # Each record remains below the parser's one-MiB limit, but
                # together the protected baselines exhaust this vault's cap.
                store.save(replace(baseline, title="baseline " + "x" * 600_000))
                baseline_ids.add(baseline.id)
            service._prune_on_capture = True

            checkpoint = service.capture(_basic_trigger())

            assert checkpoint is not None
            self.assertEqual(store.load(checkpoint.id), checkpoint)
            valid, skipped = store.list()
            self.assertEqual(skipped, [])
            self.assertEqual({rp.id for rp in valid}, baseline_ids | {checkpoint.id})

    def test_restore_checkpoint_survives_from_first_write_through_completion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = _LowCapStore(tmp, max_count=2)
            service = _make_prune_service(store)
            manual = RestorePointTrigger("manual", "Manual", "User checkpoint")
            target = service.capture(manual)
            other = service.capture(manual)
            assert target is not None and other is not None
            apply_snapshot = service._apply_coordinator.apply_snapshot
            checkpoint_ids = []

            def apply_with_checkpoint(snapshot, **_how):
                valid, _ = store.list()
                before = [rp for rp in valid if rp.trigger.type == "before_restore"]
                self.assertEqual(len(before), 1)
                checkpoint_ids.append(before[0].id)
                return apply_snapshot(snapshot)

            service._apply_coordinator.apply_snapshot = apply_with_checkpoint

            result = _prepare_and_restore(service, target.id)

            self.assertEqual(checkpoint_ids, [result.before_restore_point_id])
            assert result.before_restore_point_id is not None
            before = store.load(result.before_restore_point_id)
            self.assertEqual(before.trigger.type, "before_restore")
            self.assertEqual(store.load(target.id).id, target.id)

    def test_the_result_says_which_of_the_controllers_profiles_it_was_for(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, stub, _ = _make_service(tmpdir=tmp, settings_stub=_full_populated_stub())
            stub.profile = 2
            target = service.capture(_basic_trigger())
            assert target is not None
            self.assertEqual(_prepare_and_restore(service, target.id).controller_profile, 3)

    def test_restoring_the_oldest_point_of_a_full_list_keeps_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = _LowCapStore(tmp, max_count=2)
            service = _make_prune_service(store)
            target = service.capture(_basic_trigger())
            other = service.capture(_basic_trigger())
            assert target is not None and other is not None

            result = _prepare_and_restore(service, target.id)

            self.assertEqual(
                {rp.id for rp in store.list()[0]}, {target.id, result.before_restore_point_id}
            )
            self.assertIsNotNone(store.load(target.id).last_restore_attempt)

    def test_capture_past_cap_prunes_oldest_auto_and_keeps_new_capture(self) -> None:
        # T6
        with tempfile.TemporaryDirectory() as tmp:
            store = _LowCapStore(tmp, max_count=2)
            service = _make_prune_service(store)
            rp1 = service.capture(_basic_trigger(), device_identity=_identity())
            rp2 = service.capture(_basic_trigger(), device_identity=_identity())
            assert rp1 is not None and rp2 is not None
            with self.assertLogs(
                "zd_app.services.restore_point_service", level="INFO"
            ) as logs:
                rp3 = service.capture(_basic_trigger(), device_identity=_identity())
            assert rp3 is not None
            valid, _ = store.list()
            ids = {rp.id for rp in valid}
            self.assertEqual(ids, {rp2.id, rp3.id})  # oldest auto RP pruned,
            self.assertNotIn(rp1.id, ids)            # the fresh capture survives
            self.assertTrue(any(rp1.id in line for line in logs.output))

    def test_prune_failure_never_fails_or_rolls_back_capture(self) -> None:
        # T7
        with tempfile.TemporaryDirectory() as tmp:
            store = _PruneRaisingStore(tmp)
            service = _make_prune_service(store)
            with self.assertLogs(
                "zd_app.services.restore_point_service", level="WARNING"
            ) as logs:
                rp = service.capture(_basic_trigger(), device_identity=_identity())
            self.assertIsNotNone(rp)
            assert rp is not None
            self.assertEqual(store.load(rp.id).id, rp.id)  # saved despite prune
            self.assertTrue(any("prune" in line.lower() for line in logs.output))

    def test_prune_on_capture_false_never_prunes(self) -> None:
        # T8
        with tempfile.TemporaryDirectory() as tmp:
            store = _PruneRecordingStore(tmp)
            service = _make_prune_service(store, prune_on_capture=False)
            rp = service.capture(_basic_trigger(), device_identity=_identity())
            self.assertIsNotNone(rp)
            self.assertEqual(store.prune_calls, 0)

    def test_ledger_event_still_recorded_when_prune_fires(self) -> None:
        # Order is save -> ledger -> prune; the ledger append must not
        # be skipped or reordered by the prune step.
        from zd_app.services.wear_ledger import WearLedgerService

        with tempfile.TemporaryDirectory() as tmp:
            calls: list[str] = []
            store = _PruneRecordingStore(str(Path(tmp) / "rp"), call_log=calls)
            ledger = WearLedgerService(base_dir=Path(tmp) / "wear_ledger")
            service = _make_prune_service(
                store,
                wear_ledger=_LedgerCallLogRecorder(ledger, calls),
            )
            rp = service.capture(_basic_trigger(), device_identity=_identity())
            self.assertIsNotNone(rp)
            assert rp is not None
            events = [e for e in ledger.read_events() if e.event_type == "rp_capture"]
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].details["rp_id"], rp.id)
            self.assertEqual(calls, ["save", "ledger", "prune"])
            self.assertEqual(store.prune_calls, 1)


class CoverageMapInferenceTests(unittest.TestCase):
    def test_motion_settings_unsupported_when_not_captured(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            stub.motion = None
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            rp = service.capture(_basic_trigger(), device_identity=_identity())
            assert rp is not None
            self.assertEqual(
                rp.coverage.fields["motion_settings"].state,
                CoverageState.UNSUPPORTED,
            )
            self.assertFalse(rp.coverage.fields["motion_settings"].writable)

    def test_motion_settings_captured_when_read_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            rp = service.capture(_basic_trigger(), device_identity=_identity())
            assert rp is not None
            self.assertEqual(
                rp.coverage.fields["motion_settings"].state,
                CoverageState.CAPTURED,
            )
            self.assertFalse(rp.coverage.fields["motion_settings"].writable)

    def test_lighting_partial_when_subset_captured(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            # Only HOME zone captured; LEFT_LIGHT / RIGHT_LIGHT empty.
            self.assertEqual(set(stub.lighting_zones.keys()), {LightingZone.HOME})
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            rp = service.capture(_basic_trigger(), device_identity=_identity())
            assert rp is not None
            coverage = rp.coverage.fields["lighting_zones"]
            self.assertEqual(coverage.state, CoverageState.PARTIAL)
            self.assertIsNotNone(coverage.note)

    def test_counts_exclude_unsupported_from_supported_total(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, _store = _make_service(
                tmpdir=tmp, settings_stub=_full_populated_stub()
            )
            rp = service.capture(_basic_trigger(), device_identity=_identity())
            assert rp is not None
            # motion_settings is the only UNSUPPORTED scalar. With 11 scalar
            # fields (10 supported + 1 unsupported) plus 3 collection fields,
            # supported total is 13.
            self.assertEqual(rp.coverage.total_supported_count, 13)
            self.assertGreater(rp.coverage.captured_supported_count, 0)


class _SessionSettingsStub(_StubSettingsService):
    """Concrete admission seam: no device access, one opaque endpoint epoch."""

    def __init__(self):
        self.__dict__.update(_full_populated_stub().__dict__)
        self.session = object()
        self.bound_session = None

    def admit_read_batch(self):
        return self.bound_session if self.bound_session is not None else self.session

    admit_write_operation = admit_read_batch

    def session_admission_is_current(self, token):
        return token is self.session

    session_admission_matches_cached = session_admission_is_current

    def run_session_operation(self, token, callback):
        previous = self.bound_session
        self.bound_session = previous if previous is not None else token
        try:
            return callback()
        finally:
            self.bound_session = previous

    run_write_operation = run_session_operation


class RestoreSessionPinningTests(unittest.TestCase):
    def _prepare(self, tmp):
        stub = _SessionSettingsStub()
        service, _, store = _make_service(tmpdir=tmp, settings_stub=stub)
        captured = service.capture(_basic_trigger(), device_identity=_identity())
        return service, stub, store, captured

    def test_preview_is_bound_before_reads_and_token_is_not_persisted_or_represented(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, stub, _, captured = self._prepare(tmp)
            read = service._do_fresh_read

            def pinned_read():
                self.assertIs(stub.bound_session, stub.session)
                return read()

            with patch.object(service, "_do_fresh_read", side_effect=pinned_read):
                prepared = service.prepare_restore(captured.id)
            self.assertIs(prepared.session_admission, stub.session)
            self.assertNotIn("session_admission", prepared.payload_json)
            self.assertNotIn(repr(stub.session), repr(prepared))
            self.assertIsNone(stub.bound_session)

    def test_rollover_during_preview_refuses_confirmation(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, stub, _, captured = self._prepare(tmp)
            read = service._do_fresh_read

            def rollover():
                result = read()
                stub.session = object()
                return result

            with patch.object(service, "_do_fresh_read", side_effect=rollover):
                with self.assertRaises(ControllerPresenceChangedError):
                    service.prepare_restore(captured.id)

    def test_missing_admission_refuses_before_preview_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, stub, _, captured = self._prepare(tmp)
            stub.session = None
            with patch.object(service, "_do_fresh_read") as read:
                with self.assertRaises(ControllerPresenceChangedError):
                    service.prepare_restore(captured.id)
                read.assert_not_called()

    def test_stale_unpinned_and_foreign_prepared_refuse_before_device_effects(self):
        for mutation in ("rollover", "missing", "foreign"):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as tmp:
                service, stub, _, captured = self._prepare(tmp)
                prepared = service.prepare_restore(captured.id)
                if mutation == "rollover":
                    stub.session = object()
                elif mutation == "missing":
                    prepared = replace(prepared, session_admission=None)
                else:
                    service._settings_service = _SessionSettingsStub()
                with (
                    patch.object(service, "capture") as capture,
                    patch.object(service, "_do_fresh_read") as read,
                    patch.object(service._apply_coordinator, "apply_snapshot") as apply,
                ):
                    with self.assertRaises(ControllerPresenceChangedError) as error:
                        service.restore(prepared, acknowledge_identity_unknown=True)
                    self.assertFalse(error.exception.writes_may_have_occurred)
                    capture.assert_not_called()
                    read.assert_not_called()
                    apply.assert_not_called()

    def test_original_token_spans_capture_coordinator_and_readback(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, stub, _, captured = self._prepare(tmp)
            prepared = service.prepare_restore(captured.id)
            read = service._do_fresh_read
            apply = service._apply_coordinator.apply_snapshot
            reads = []

            def pinned_read():
                self.assertIs(stub.bound_session, prepared.session_admission)
                reads.append(True)
                return read()

            def pinned_apply(snapshot, **_how):
                self.assertIs(stub.bound_session, prepared.session_admission)
                return apply(snapshot)

            with (
                patch.object(service, "_do_fresh_read", side_effect=pinned_read),
                patch.object(service._apply_coordinator, "apply_snapshot", side_effect=pinned_apply),
            ):
                result = service.restore(prepared, acknowledge_identity_unknown=True)
            self.assertGreater(result.attempted, 0)
            self.assertEqual(len(reads), 2)
            self.assertIsNone(stub.bound_session)

    def test_rollover_during_safety_capture_cannot_persist_or_apply(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, stub, store, captured = self._prepare(tmp)
            prepared = service.prepare_restore(captured.id)
            before_ids = {rp.id for rp in store.list()[0]}
            read = service._do_fresh_read

            def rollover():
                result = read()
                stub.session = object()
                return result

            with (
                patch.object(service, "_do_fresh_read", side_effect=rollover),
                patch.object(service._apply_coordinator, "apply_snapshot") as apply,
            ):
                with self.assertRaises(ControllerPresenceChangedError) as error:
                    service.restore(prepared, acknowledge_identity_unknown=True)
                self.assertFalse(error.exception.writes_may_have_occurred)
                apply.assert_not_called()
            self.assertEqual({rp.id for rp in store.list()[0]}, before_ids)

    def test_rollover_after_apply_refuses_readback_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, stub, store, captured = self._prepare(tmp)
            prepared = service.prepare_restore(captured.id)
            apply = service._apply_coordinator.apply_snapshot

            def rollover(snapshot, **_how):
                result = apply(snapshot)
                stub.session = object()
                return result

            with patch.object(service._apply_coordinator, "apply_snapshot", side_effect=rollover):
                with self.assertRaises(ControllerPresenceChangedError) as error:
                    service.restore(prepared, acknowledge_identity_unknown=True)
                self.assertTrue(error.exception.writes_may_have_occurred)
            self.assertIsNone(store.load(captured.id).last_restore_attempt)


class RestoreKeepsWhatItCannotPutBackTests(unittest.TestCase):
    def test_a_macro_set_since_then_is_left_alone_and_named(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, stub, _store = _make_service(tmpdir=tmp, settings_stub=_full_populated_stub())
            target = service.capture(_basic_trigger(), device_identity=_identity())
            macro = ButtonMapping(0x03, 0x00, 0x01)
            stub.button_bindings = {ButtonSlot.A: macro}

            preview = service.compute_restore_preview(target.id)
            self.assertEqual(preview.kept_bindings, ("A",))
            self.assertNotIn("button_bindings[A]", [d.field_name for d in preview.fields])

            result = _prepare_and_restore(service, target.id)
            self.assertIn("vibration", stub.write_calls)
            self.assertNotIn("binding_A", stub.write_calls)
            self.assertEqual(result.kept_bindings, ("A",))
            self.assertEqual(result.mismatched, 0)
            self.assertNotIn("button_bindings", [f.field_name for f in result.fields])

    def test_a_keyboard_key_is_put_back(self) -> None:
        plain = ButtonMapping.controller_button(ControllerButtonTarget.B)
        key = ButtonMapping(0x02, 0xE0, 0x06)
        for saved, now in ((key, plain), (plain, key), (key, ButtonMapping(0x01, 0x16, 0x11))):
            with self.subTest(saved=saved), tempfile.TemporaryDirectory() as tmp:
                service, stub, store = _make_service(tmpdir=tmp)
                stub.button_bindings = {ButtonSlot.A: saved}
                target = service.capture(_basic_trigger(), device_identity=_identity())
                stub.button_bindings = {ButtonSlot.A: now}
                preview = service.compute_restore_preview(target.id)
                self.assertEqual(
                    [d.field_name for d in preview.fields], ["button_bindings[A]"]
                )
                result = _prepare_and_restore(service, target.id)
                self.assertEqual(stub.write_calls, ["binding_A"])
                self.assertEqual(result.kept_bindings, ())
                before = store.load(result.before_restore_point_id).snapshot
                self.assertEqual(before.button_bindings, {ButtonSlot.A: now})

    def test_a_keyboard_key_the_confirmation_did_not_show_stops_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, stub, _store = _make_service(tmpdir=tmp)
            stub.button_bindings = {
                ButtonSlot.A: ButtonMapping.controller_button(ControllerButtonTarget.B)
            }
            target = service.capture(_basic_trigger(), device_identity=_identity())
            stub.button_bindings = {}
            prepared = service.prepare_restore(target.id)
            stub.button_bindings = {ButtonSlot.A: ButtonMapping(0x02, 0x00, 0x04)}
            with self.assertRaises(RestorePreviewOutdatedError):
                service.restore(prepared, acknowledge_identity_unknown=True)
            self.assertEqual(stub.write_calls, [])

    def test_a_macro_set_after_the_safety_copy_is_left_alone(self) -> None:
        for shown in (True, False):  # Or the button couldn't be read until then.
            with self.subTest(shown=shown), tempfile.TemporaryDirectory() as tmp:
                service, stub, _store = _make_service(
                    tmpdir=tmp, settings_stub=_full_populated_stub()
                )
                target = service.capture(_basic_trigger(), device_identity=_identity())
                stub.button_bindings = {ButtonSlot.A: ButtonMapping(0x02, 0x00, 0x04)} if shown else {}
                prepared = service.prepare_restore(target.id)
                capture = service.capture

                def then_a_macro(*args, **kwargs):
                    saved = capture(*args, **kwargs)
                    stub.button_bindings = {ButtonSlot.A: ButtonMapping(0x03, 0x00, 0x01)}
                    return saved

                with patch.object(service, "capture", then_a_macro):
                    result = service.restore(prepared, acknowledge_identity_unknown=True)
                self.assertIn("vibration", stub.write_calls)
                self.assertNotIn("binding_A", stub.write_calls)
                self.assertEqual(result.kept_bindings, ("A",))

    def test_what_the_confirmation_promised_holds_if_the_later_reads_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, stub, _store = _make_service(tmpdir=tmp, settings_stub=_full_populated_stub())
            target = service.capture(_basic_trigger(), device_identity=_identity())
            stub.button_bindings = {ButtonSlot.A: ButtonMapping(0x03, 0x00, 0x01)}
            prepared = service.prepare_restore(target.id)
            stub.button_bindings = {}
            result = service.restore(
                prepared,
                acknowledge_identity_unknown=True,
            )
            self.assertIn("vibration", stub.write_calls)
            self.assertNotIn("binding_A", stub.write_calls)
            self.assertEqual(result.kept_bindings, ("A",))

    def test_the_safety_capture_counts_when_the_last_look_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, stub, _store = _make_service(tmpdir=tmp, settings_stub=_full_populated_stub())
            target = service.capture(_basic_trigger(), device_identity=_identity())
            prepared = service.prepare_restore(target.id)
            stub.button_bindings = {ButtonSlot.A: ButtonMapping(0x03, 0x00, 0x01)}
            capture = service.capture

            def capture_then_go_quiet(*args, **kwargs):
                rp = capture(*args, **kwargs)
                stub.button_bindings = {}
                return rp

            with patch.object(service, "capture", side_effect=capture_then_go_quiet):
                result = service.restore(
                    prepared,
                    acknowledge_identity_unknown=True,
                )
            self.assertIn("vibration", stub.write_calls)
            self.assertNotIn("binding_A", stub.write_calls)
            self.assertEqual(result.kept_bindings, ("A",))

    def test_losing_the_controller_after_writing_nothing_says_so(self) -> None:
        plain = ButtonMapping.controller_button(ControllerButtonTarget.B)
        for live, wrote in ((ButtonMapping(0x03, 0x00, 0x01), False), (plain, True)):
            with tempfile.TemporaryDirectory() as tmp:
                service, stub, _store = _make_service(tmpdir=tmp)
                stub.button_bindings = {ButtonSlot.A: plain}
                target = service.capture(_basic_trigger(), device_identity=_identity())
                stub.button_bindings = {ButtonSlot.A: live}
                present = [True]
                apply = service._apply_coordinator.apply_snapshot

                def apply_then_unplug(*args, **kwargs):
                    result = apply(*args, **kwargs)
                    present[0] = False
                    return result

                with patch.object(
                    service._apply_coordinator, "apply_snapshot", side_effect=apply_then_unplug
                ), self.assertRaises(ControllerPresenceChangedError) as caught:
                    _prepare_and_restore(
                        service, target.id, presence_guard=lambda: present[0]
                    )
                self.assertIs(caught.exception.writes_may_have_occurred, wrote)

    def test_a_safety_capture_of_only_a_macro_still_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plain = ButtonMapping.controller_button(ControllerButtonTarget.B)
            service, stub, _store = _make_service(tmpdir=tmp)
            stub.button_bindings = {ButtonSlot.A: plain, ButtonSlot.B: plain}
            target = service.capture(_basic_trigger(), device_identity=_identity())
            prepared = service.prepare_restore(target.id)
            stub.button_bindings = {ButtonSlot.A: ButtonMapping(0x03, 0x00, 0x01)}
            capture = service.capture

            def capture_then_go_quiet(*args, **kwargs):
                rp = capture(*args, **kwargs)
                self.assertIsNone(rp)
                stub.button_bindings = {}
                return rp

            with patch.object(service, "capture", side_effect=capture_then_go_quiet):
                result = service.restore(prepared, acknowledge_identity_unknown=True)
            self.assertEqual(stub.write_calls, ["binding_B"])
            self.assertEqual(result.kept_bindings, ("A",))

    def test_nothing_restorable_is_not_a_restore_point(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, stub, store = _make_service(tmpdir=tmp)
            stub.button_bindings = {ButtonSlot.A: ButtonMapping(0x03, 0x00, 0x01)}
            # Read and recorded, but never written back.
            stub.motion = _full_populated_stub().motion
            self.assertIsNone(service.capture(_basic_trigger(), device_identity=_identity()))
            self.assertEqual(store.list()[0], [])

    def test_a_restore_with_everything_left_alone_is_not_a_failed_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, stub, store = _make_service(tmpdir=tmp)
            stub.button_bindings = {ButtonSlot.A: ButtonMapping.controller_button(ControllerButtonTarget.B)}
            target = service.capture(_basic_trigger(), device_identity=_identity())
            stub.button_bindings = {ButtonSlot.A: ButtonMapping(0x03, 0x00, 0x01)}
            result = _prepare_and_restore(service, target.id)
            self.assertEqual((result.attempted, result.kept_bindings), (0, ("A",)))
            self.assertIsNone(store.load(target.id).last_restore_attempt)


class RestoreFlowTests(unittest.TestCase):
    def test_long_historical_title_keeps_before_restore_record_loadable(self) -> None:
        for title in ("x" * (600 * 1024), "\U0001f3ae" * 50000, "\u754c" * 100000):
            with self.subTest(title_kind=title[0]):
                with tempfile.TemporaryDirectory() as tmp:
                    service, _stub, store = _make_service(
                        tmpdir=tmp, settings_stub=_full_populated_stub()
                    )
                    target = service.capture(_basic_trigger(), title=title)
                    self.assertIsNotNone(target)
                    source_path = next(Path(tmp).glob("*.json"))
                    source_bytes = source_path.read_bytes()
                    result = _prepare_and_restore(service, target.id)
                    self.assertIsNotNone(result.before_restore_point_id)
                    before = store.load(result.before_restore_point_id)
                    fragment = before.title.removeprefix("Before restoring ")
                    self.assertLessEqual(len(fragment), 256)
                    self.assertTrue(fragment.endswith("\u2026"))
                    self.assertTrue(title.startswith(fragment[:-1]))
                    self.assertEqual(
                        before.trigger.reason,
                        f"Created automatically before restoring '{fragment}'",
                    )
                    self.assertEqual(store.load(target.id).title, title)
                    self.assertEqual(source_path.read_bytes(), source_bytes)
                    valid, skipped = store.list()
                    self.assertEqual(skipped, [])
                    self.assertEqual(len(valid), 2)
                    self.assertTrue(all(
                        path.stat().st_size <= MAX_IMPORT_BYTES
                        for path in Path(tmp).glob("*.json")
                    ))

    def test_normal_unicode_title_is_preserved_in_before_restore_metadata(self) -> None:
        title = "Weekend \U0001f3ae \u914d\u7f6e"
        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, store = _make_service(
                tmpdir=tmp, settings_stub=_full_populated_stub()
            )
            target = service.capture(_basic_trigger(), title=title)
            result = _prepare_and_restore(service, target.id)
            before = store.load(result.before_restore_point_id)
            self.assertEqual(before.title, f"Before restoring {title}")
            self.assertEqual(
                before.trigger.reason,
                f"Created automatically before restoring '{title}'",
            )

    def test_unknown_identity_requires_literal_true_before_any_device_effect(self) -> None:
        for schema_version in (1, 2):
            with self.subTest(schema=schema_version), tempfile.TemporaryDirectory() as tmp:
                service, stub, store = _make_service(tmpdir=tmp, settings_stub=_full_populated_stub())
                captured = service.capture(_basic_trigger(), device_identity=_identity())
                store.save(replace(captured, schema_version=schema_version))
                prepared = service.prepare_restore(captured.id)
                stub.write_calls.clear()
                before_ids = {rp.id for rp in store.list()[0]}
                with (
                    patch.object(service, "capture") as capture,
                    patch.object(service, "_do_fresh_read") as read,
                    patch.object(service._apply_coordinator, "apply_snapshot") as apply,
                ):
                    for invalid in (False, None, "true", "false", 1, 0, [], object()):
                        with self.subTest(ack=repr(invalid)), self.assertRaisesRegex(
                            PermissionError, "unknown controller identity"
                        ):
                            service.restore(
                                prepared,
                                acknowledge_identity_unknown=invalid,
                            )
                    with self.assertRaises(PermissionError):
                        service.restore(prepared)
                    capture.assert_not_called()
                    read.assert_not_called()
                    apply.assert_not_called()
                self.assertEqual(stub.write_calls, [])
                self.assertEqual({rp.id for rp in store.list()[0]}, before_ids)

    def test_restore_rejects_unprepared_id_before_any_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None
            stub.write_calls.clear()

            with self.assertRaisesRegex(TypeError, "PreparedRestore"):
                service.restore(captured.id)  # type: ignore[arg-type]

            self.assertEqual(stub.write_calls, [])

    def test_prepared_restore_ignores_same_id_source_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            service, _stub, store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None
            prepared = service.prepare_restore(captured.id)

            mutated = replace(
                captured,
                snapshot=replace(
                    captured.snapshot,
                    polling_rate=PollingRate.HZ_8000,
                ),
            )
            store.save(mutated)
            stub.write_calls.clear()

            result = service.restore(prepared, acknowledge_identity_unknown=True)

            # The stub's readback remains at the originally prepared 1000 Hz.
            # Applying the substituted 8000-Hz file would produce a mismatch.
            self.assertEqual(result.label, RestoreResultLabel.VERIFIED)
            self.assertIn("polling", stub.write_calls)
            # Post-write attempt metadata must not overwrite the intervening
            # source edit with the older prepared payload.
            self.assertEqual(store.load(captured.id).snapshot.polling_rate, PollingRate.HZ_8000)

    def test_extra_buttons_are_saved_and_put_back_with_their_macros(self) -> None:
        macro = BackPaddleBinding.from_steps((PaddleStep(0x0F, 300, 600),), loop=True)
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            stub.back_paddles = {MacroSlot.M1: macro}
            service, _stub, store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            stub.back_paddles = {MacroSlot.M1: BackPaddleBinding(ControllerButtonTarget.A)}
            prepared = service.prepare_restore(captured.id)
            [shown] = [
                field for field in prepared.preview.fields
                if field.field_name.startswith("back_paddle_bindings")
            ]
            self.assertEqual(shown.field_name, "back_paddle_bindings[M1]")
            self.assertTrue(shown.will_change)
            self.assertIn("Macro", shown.target_value)
            sent = []
            stub.set_back_paddle_binding = lambda slot, binding: (
                sent.append((slot, binding)),
                stub.back_paddles.update({slot: binding}),
                type(stub).set_back_paddle_binding(stub, slot, binding),
            )[-1]
            result = service.restore(prepared, acknowledge_identity_unknown=True)
            self.assertEqual(sent, [(MacroSlot.M1, macro)])
            [field] = [f for f in result.fields if f.field_name == "back_paddle_bindings"]
            self.assertTrue(field.verify_matched)
            # What it replaced can be put back too.
            safety = store.load(result.before_restore_point_id).snapshot
            self.assertEqual(
                safety.back_paddle_bindings,
                {MacroSlot.M1: BackPaddleBinding(ControllerButtonTarget.A)},
            )

    def test_capture_guard_refuses_persistence_after_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, store = _make_service(
                tmpdir=tmp,
                settings_stub=_full_populated_stub(),
            )
            calls = {"n": 0}

            def guard() -> bool:
                calls["n"] += 1
                return calls["n"] < 2

            captured = service.capture(
                _basic_trigger(),
                device_identity=_identity(),
                presence_guard=guard,
            )

            self.assertIsNone(captured)
            valid, skipped = store.list()
            self.assertEqual(valid, [])
            self.assertEqual(skipped, [])

    def test_restore_guard_refuses_before_coordinator_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            service, _stub, store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None
            calls = {"n": 0}

            def guard() -> bool:
                calls["n"] += 1
                return calls["n"] < 4

            with self.assertRaises(ControllerPresenceChangedError) as raised:
                _prepare_and_restore(service, captured.id, presence_guard=guard)

            self.assertFalse(raised.exception.writes_may_have_occurred)
            self.assertEqual(stub.write_calls, [])
            self.assertIsNone(store.load(captured.id).last_restore_attempt)

    def test_restore_guard_discards_result_and_attribution_after_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            service, _stub, store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None
            def guard() -> bool:
                # Refuse after observable setter dispatch, independent of the
                # number of harmless pre-write presence checks.
                return not stub.write_calls

            with self.assertRaises(ControllerPresenceChangedError) as raised:
                _prepare_and_restore(service, captured.id, presence_guard=guard)

            self.assertTrue(raised.exception.writes_may_have_occurred)
            self.assertTrue(stub.write_calls)
            self.assertIsNone(store.load(captured.id).last_restore_attempt)

    def test_restore_creates_before_restore_snapshot_first(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            service, _stub, store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None
            result = _prepare_and_restore(service, captured.id)
            valid, _ = store.list()
            ids = {rp.id for rp in valid}
            self.assertIsNotNone(result.before_restore_point_id)
            self.assertIn(result.before_restore_point_id, ids)
            before_rp = next(
                rp for rp in valid if rp.id == result.before_restore_point_id
            )
            self.assertEqual(before_rp.trigger.type, "before_restore")

    def test_before_restore_does_not_copy_historical_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, stub, store = _make_service(
                tmpdir=tmp, settings_stub=_full_populated_stub()
            )
            target = service.capture(_basic_trigger(), device_identity=_identity())
            assert target is not None
            stub.polling_rate = PollingRate.HZ_4000

            result = _prepare_and_restore(service, target.id)

            assert result.before_restore_point_id is not None
            before = store.load(result.before_restore_point_id)
            self.assertEqual(before.snapshot.polling_rate, PollingRate.HZ_4000)
            self.assertEqual(
                before.device_identity,
                DeviceIdentity(None, None, None, None, IdentityConfidence.UNKNOWN),
            )
            self.assertEqual(store.load(target.id).device_identity, _identity())
            # Publish the observed state, even when it differs from the target;
            # the UI must never hydrate the requested values as read evidence.
            assert result.readback_snapshot is not None
            self.assertEqual(result.readback_snapshot.polling_rate, PollingRate.HZ_4000)

    def test_restore_verified_when_all_writes_match_readback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None
            result = _prepare_and_restore(service, captured.id)
            self.assertEqual(result.label, RestoreResultLabel.VERIFIED)
            self.assertEqual(result.write_failed, 0)
            self.assertEqual(result.mismatched, 0)
            self.assertGreater(result.attempted, 0)
            assert result.readback_snapshot is not None
            self.assertEqual(result.readback_snapshot.polling_rate, stub.polling_rate)
            self.assertEqual(result.readback_snapshot.button_bindings, stub.button_bindings)

    def _restore_with_failed_verify_getters(self, tmpdir, readable_getter=None):
        stub = _full_populated_stub()
        service, _stub, _store = _make_service(tmpdir=tmpdir, settings_stub=stub)
        target = service.capture(_basic_trigger())
        assert target is not None
        apply_snapshot = service._apply_coordinator.apply_snapshot

        def failed_read(*_args):
            raise TimeoutError("verification getter failed")

        def apply_then_fail_reads(snapshot, **_how):
            applied = apply_snapshot(snapshot)
            # Exercise the real fresh_read error/provenance path after a
            # successful before-capture and write burst, without mocking it.
            for name in dir(stub):
                if name.startswith("get_") and name != readable_getter:
                    setattr(stub, name, failed_read)
            return applied

        service._apply_coordinator.apply_snapshot = apply_then_fail_reads
        with self.assertLogs("zd_app.services.restore_point_service", level="WARNING"):
            return _prepare_and_restore(service, target.id)

    def test_restore_does_not_publish_totally_failed_readback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = self._restore_with_failed_verify_getters(tmp)

            self.assertIsNone(result.readback_snapshot)
            self.assertEqual(result.label, RestoreResultLabel.RESTORED_WITH_WARNINGS)
            self.assertGreater(result.wrote_succeeded, 0)
            self.assertEqual(result.could_not_verify, result.wrote_succeeded)
            self.assertTrue(all(field.verify_matched is None for field in result.fields))

    def test_restore_publishes_partial_scalar_or_collection_readback(self) -> None:
        for getter in ("get_polling_rate", "get_button_binding"):
            with self.subTest(getter=getter), tempfile.TemporaryDirectory() as tmp:
                result = self._restore_with_failed_verify_getters(tmp, getter)

                assert result.readback_snapshot is not None
                self.assertIsNone(result.readback_snapshot.vibration)
                self.assertGreater(result.could_not_verify, 0)
                if getter == "get_polling_rate":
                    self.assertEqual(result.readback_snapshot.polling_rate, PollingRate.HZ_1000)
                    self.assertEqual(result.readback_snapshot.button_bindings, {})
                else:
                    self.assertIsNone(result.readback_snapshot.polling_rate)
                    self.assertEqual(set(result.readback_snapshot.button_bindings), {ButtonSlot.A})

    def test_restore_final_match_supersedes_inconclusive_step_size_disclosure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None

            original_set_step_size_verified = stub.set_step_size_verified

            def set_step_size_verified_inconclusive(value, attempts=3, settle_s=0.1):
                result = original_set_step_size_verified(value, attempts, settle_s)
                result.verify_inconclusive = True
                return result

            stub.set_step_size_verified = set_step_size_verified_inconclusive
            result = _prepare_and_restore(service, captured.id)

            self.assertEqual(result.unverified_writes, ())
            self.assertEqual(result.label, RestoreResultLabel.VERIFIED)
            step_size = next(
                field for field in result.fields if field.field_name == "step_size"
            )
            self.assertIs(step_size.verify_matched, True)

    def test_restore_final_match_supersedes_inconclusive_lighting_disclosure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None

            original_set_zone_lighting_verified = stub.set_zone_lighting_verified

            def set_zone_lighting_verified_inconclusive(
                zone,
                settings,
                attempts=3,
                settle_s=0.1,
            ):
                result = original_set_zone_lighting_verified(
                    zone,
                    settings,
                    attempts,
                    settle_s,
                )
                result.verify_inconclusive = True
                return result

            stub.set_zone_lighting_verified = set_zone_lighting_verified_inconclusive
            result = _prepare_and_restore(service, captured.id)

            self.assertEqual(result.unverified_writes, ())
            lighting = next(
                field for field in result.fields if field.field_name == "lighting_zones"
            )
            self.assertIs(lighting.verify_matched, True)

    def test_restore_partial_when_one_field_write_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None
            stub.fail_labels = {"polling"}
            stub.polling_rate = None
            result = _prepare_and_restore(service, captured.id)
            self.assertEqual(result.label, RestoreResultLabel.PARTIALLY_RESTORED)
            self.assertEqual(result.write_failed, 1)
            self.assertEqual(result.could_not_verify, 0)
            polling_outcome = next(
                f for f in result.fields if f.field_name == "polling_rate"
            )
            self.assertFalse(polling_outcome.write_succeeded)
            self.assertIsNone(polling_outcome.verify_matched)

    def test_restore_failed_when_every_field_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None
            stub.fail_labels = set()
            # Fail every label we know the apply pipeline will emit for this
            # snapshot.
            for slot in stub.button_bindings:
                stub.fail_labels.add(f"binding_{slot.name}")
            for zone in stub.lighting_zones:
                stub.fail_labels.add(f"lighting_{zone.name}")
            stub.fail_labels.update({
                "polling", "step_size", "vibration", "deadzones",
                "axis_inv_left", "axis_inv_right",
                "sens_left", "sens_right",
                "trigger_left", "trigger_right",
            })
            result = _prepare_and_restore(service, captured.id)
            self.assertEqual(result.label, RestoreResultLabel.RESTORE_FAILED)
            self.assertEqual(result.write_failed, result.attempted)

    def test_restore_mismatch_when_readback_differs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None
            # Restore as normal but flip the polling rate after capture: the
            # stub's writes "succeed" (label='polling'), but the readback
            # returns the new value, which won't match the captured value.
            stub.polling_rate = PollingRate.HZ_8000
            result = _prepare_and_restore(service, captured.id)
            self.assertEqual(result.label, RestoreResultLabel.MISMATCH_AFTER_RESTORE)
            self.assertEqual(result.write_failed, 0)
            self.assertGreater(result.mismatched, 0)

    def test_restore_warnings_when_readback_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None
            # Drop one field's read source so the verification can't run.
            stub.polling_rate = None
            result = _prepare_and_restore(service, captured.id)
            self.assertEqual(result.label, RestoreResultLabel.RESTORED_WITH_WARNINGS)
            self.assertGreater(result.could_not_verify, 0)

    def test_mismatch_field_outcome_carries_expected_and_observed(self) -> None:
        """Restore-result enrichment: when a verify lands on mismatch,
        the per-field outcome carries ``expected_value`` + ``observed_value``
        as str() values so the result page can show the actual numbers
        inline. Avoids the problem local testing surfaced, where the user had to Read
        the controller separately to see what value the device actually had.
        """
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None
            # Capture pinned polling_rate at HZ_1000 (the _full_populated_stub
            # default). Flip the stub to HZ_8000 post-capture so the writes
            # report OK but the readback returns the new value.
            stub.polling_rate = PollingRate.HZ_8000
            result = _prepare_and_restore(service, captured.id)
            polling_outcome = next(
                f for f in result.fields if f.field_name == "polling_rate"
            )
            self.assertIs(polling_outcome.verify_matched, False)
            self.assertIsNotNone(polling_outcome.expected_value)
            self.assertIsNotNone(polling_outcome.observed_value)
            self.assertEqual(polling_outcome.expected_value, "1000 Hz")
            self.assertEqual(polling_outcome.observed_value, "8000 Hz")

    def test_verified_field_outcome_leaves_expected_observed_none(self) -> None:
        """On verified fields, ``expected_value`` / ``observed_value`` stay
        ``None`` — the per-field record only carries diagnostic values when
        something actually went wrong, keeping the common-case JSON small.
        """
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None
            result = _prepare_and_restore(service, captured.id)
            verified_outcomes = [
                f for f in result.fields if f.verify_matched is True
            ]
            self.assertGreater(len(verified_outcomes), 0)
            for outcome in verified_outcomes:
                self.assertIsNone(
                    outcome.expected_value,
                    f"{outcome.field_name}: expected_value should stay None on success",
                )
                self.assertIsNone(
                    outcome.observed_value,
                    f"{outcome.field_name}: observed_value should stay None on success",
                )

    def test_could_not_verify_carries_read_exception_text(self) -> None:
        """Restore-result enrichment: when the verify-read raises (e.g.
        HID timeout), ``verify_note`` must include the underlying exception
        text so the result page can show "verify-read failed: TimeoutError:
        HID read timed out after 967ms" instead of forcing the user to grep
        zd_wrapper.log. Reproduces the shape local testing surfaced, where
        polling_rate's verify timed out at 967ms inside the burst.
        """
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None
            # Make the polling-rate read raise on every call: capture()'s
            # before_restore snapshot will miss polling_rate (one of many
            # fields) and the verify-read will raise too. _safe_call swallows
            # both; the verify-read's exception text propagates onto the
            # per-field outcome.
            def _raise_polling():
                raise TimeoutError("HID read timed out after 967ms")
            stub.get_polling_rate = _raise_polling
            result = _prepare_and_restore(service, captured.id)
            polling_outcome = next(
                f for f in result.fields if f.field_name == "polling_rate"
            )
            self.assertIsNone(polling_outcome.verify_matched)
            self.assertIsNotNone(polling_outcome.verify_note)
            self.assertIn("TimeoutError", polling_outcome.verify_note)
            self.assertIn("967ms", polling_outcome.verify_note)
            self.assertIn("verify-read failed", polling_outcome.verify_note)

    def test_could_not_verify_falls_back_to_generic_note_when_no_exception(self) -> None:
        """When a getter returns ``None`` without raising (e.g. the stub's
        ``polling_rate=None`` mode), no exception text is captured and the
        verify_note keeps the original generic copy. Pins that the
        exception-text branch only fires when there's actually an exception
        to attribute to the field.
        """
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None
            # Drop polling_rate to None — the getter returns None cleanly
            # (no exception raised). This must keep the bare-bones note.
            stub.polling_rate = None
            result = _prepare_and_restore(service, captured.id)
            polling_outcome = next(
                f for f in result.fields if f.field_name == "polling_rate"
            )
            self.assertIsNone(polling_outcome.verify_matched)
            self.assertEqual(
                polling_outcome.verify_note,
                "read-back did not return a value",
            )

    def test_restore_skips_unwritable_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None
            stub.write_calls.clear()
            _prepare_and_restore(service, captured.id)
            self.assertNotIn("motion", stub.write_calls)
            # The set_motion_settings setter isn't even defined on the stub
            # because the coordinator should never try to call it.

    def test_tampered_coverage_cannot_promote_motion_to_verified_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None

            path = next(Path(tmp).glob("*.json"))
            payload = json.loads(path.read_text(encoding="utf-8"))
            motion_coverage = payload["coverage"]["fields"]["motion_settings"]
            motion_coverage["writable"] = True
            motion_coverage["state"] = CoverageState.CAPTURED.value
            path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

            statically_writable = {
                name
                for name, _category, writable in _SCALAR_FIELDS
                if writable
            } | {
                name
                for name, _category, writable, _expected in _COLLECTION_FIELDS
                if writable
            }
            stub.write_calls.clear()
            result = _prepare_and_restore(
                service,
                captured.id,
                excluded_fields=statically_writable,
            )

            self.assertEqual(result.attempted, 0)
            self.assertEqual(result.label, RestoreResultLabel.RESTORE_FAILED)
            self.assertEqual(result.fields, ())
            self.assertEqual(stub.write_calls, [])

    def test_persisted_false_cannot_disable_static_writable_policy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None

            path = next(Path(tmp).glob("*.json"))
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["coverage"]["fields"]["polling_rate"]["writable"] = False
            path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

            statically_writable = {
                name
                for name, _category, writable in _SCALAR_FIELDS
                if writable
            } | {
                name
                for name, _category, writable, _expected in _COLLECTION_FIELDS
                if writable
            }
            stub.write_calls.clear()
            result = _prepare_and_restore(
                service,
                captured.id,
                excluded_fields=statically_writable - {"polling_rate"},
            )

            self.assertEqual(result.attempted, 1)
            self.assertEqual(result.label, RestoreResultLabel.VERIFIED)
            self.assertEqual([field.field_name for field in result.fields], ["polling_rate"])
            self.assertEqual(stub.write_calls, ["polling"])

    def test_restore_persists_attempt_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            service, _stub, store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None
            result = _prepare_and_restore(service, captured.id)
            reloaded = store.load(captured.id)
            self.assertIsNotNone(reloaded.last_restore_attempt)
            self.assertEqual(reloaded.last_restore_attempt.label, result.label)
            self.assertEqual(reloaded.last_restore_attempt.attempted, result.attempted)


class ListPassThroughTests(unittest.TestCase):
    def test_list_with_skipped_round_trips_via_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, _store = _make_service(
                tmpdir=tmp, settings_stub=_full_populated_stub()
            )
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None
            valid, skipped = service.list_with_skipped()
            self.assertEqual([rp.id for rp in valid], [captured.id])
            self.assertEqual(skipped, [])


class ReadCurrentStateWithProvenanceTests(unittest.TestCase):
    """The public passthrough the Device-vs-Profile screen reads through."""

    def test_returns_snapshot_success_and_error_triple(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, _store = _make_service(
                tmpdir=tmp, settings_stub=_full_populated_stub()
            )
            snapshot, read_success, read_errors = (
                service.read_current_state_with_provenance()
            )
            # Snapshot is a real fresh read; provenance maps carry the per-field
            # success signal the diff screen needs to tell unreadable from absent.
            self.assertEqual(snapshot.polling_rate, PollingRate.HZ_1000)
            self.assertIs(read_success["polling_rate"], True)
            self.assertIsInstance(read_success["button_bindings"], set)
            self.assertEqual(read_errors, {})

    def test_read_failure_surfaces_in_error_map(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()

            def _boom() -> None:
                raise TimeoutError("HID read timed out after 967ms")

            stub.get_polling_rate = _boom  # type: ignore[method-assign]
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            snapshot, read_success, read_errors = (
                service.read_current_state_with_provenance()
            )
            self.assertIsNone(snapshot.polling_rate)
            self.assertIs(read_success["polling_rate"], False)
            self.assertIn("TimeoutError", read_errors["polling_rate"])


# ---------------------------------------------------------------------------
# compute_restore_preview — pre-restore diff exposed to the CONFIRM modal.
# ---------------------------------------------------------------------------


class OutdatedPreviewTests(unittest.TestCase):
    def _prepared(self, tmp, *, before=lambda stub: None):
        service, stub, _store = _make_service(tmpdir=tmp, settings_stub=_full_populated_stub())
        target = service.capture(_basic_trigger(), device_identity=_identity())
        before(stub)
        return service, stub, target, service.prepare_restore(target.id)

    def test_a_change_since_the_preview_stops_it_before_anything_is_sent(self) -> None:
        def rate(stub):
            stub.polling_rate = PollingRate.HZ_8000

        def button(stub):
            stub.button_bindings = {
                ButtonSlot.A: ButtonMapping.controller_button(ControllerButtonTarget.Y)
            }

        for change in (rate, button):
            with self.subTest(change.__name__), tempfile.TemporaryDirectory() as tmp:
                service, stub, target, prepared = self._prepared(tmp)
                self.assertEqual(prepared.preview.fields_changing, 0)
                change(stub)
                with self.assertRaises(RestorePreviewOutdatedError):
                    service.restore(prepared, acknowledge_identity_unknown=True)
                self.assertEqual(stub.write_calls, [])
                # Once it was shown, it goes ahead.
                self.assertEqual(service.prepare_restore(target.id).preview.fields_changing, 1)
                _prepare_and_restore(service, target.id)
                self.assertIn("vibration", stub.write_calls)

    def test_a_button_that_changed_a_moment_ago_stops_it_too(self) -> None:
        # The safety copy read it, or missed it. The last look before sending sees Y.
        for read, stops in (
            ("same", True),
            ("same, but not in the preview", True),
            ("nothing", True),
            ("nothing, also in the preview", False),
        ):
            with self.subTest(read), tempfile.TemporaryDirectory() as tmp:
                service, stub, target, _prepared = self._prepared(tmp)
                was = dict(stub.button_bindings)
                if "preview" in read:
                    stub.button_bindings = {}
                prepared = service.prepare_restore(target.id)
                stub.button_bindings = was if "same" in read else {}
                capture = service.capture

                def changed_after(*args, **kwargs):
                    saved = capture(*args, **kwargs)
                    stub.button_bindings = {
                        ButtonSlot.A: ButtonMapping.controller_button(ControllerButtonTarget.Y)
                    }
                    return saved

                with patch.object(service, "capture", changed_after):
                    if stops:
                        with self.assertRaises(RestorePreviewOutdatedError):
                            service.restore(prepared, acknowledge_identity_unknown=True)
                        self.assertEqual(stub.write_calls, [])
                    else:
                        service.restore(prepared, acknowledge_identity_unknown=True)
                        self.assertIn("vibration", stub.write_calls)

    def test_a_macro_the_preview_missed_has_to_be_shown_first(self) -> None:
        macro = BackPaddleBinding.from_steps((PaddleStep(0x0F, 300, 600), PaddleStep(0x10, 9, 9)))
        has_it = {MacroSlot.M1: macro}
        for found_by, first, then in (
            ("the safety copy", has_it, {}), ("the last look", {}, has_it)
        ):
            with self.subTest(found_by), tempfile.TemporaryDirectory() as tmp:
                stub = _full_populated_stub()
                stub.back_paddles = {MacroSlot.M1: BackPaddleBinding(ControllerButtonTarget.A)}
                service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
                target = service.capture(_basic_trigger(), device_identity=_identity())
                stub.back_paddles = {}
                prepared = service.prepare_restore(target.id)
                capture = service.capture

                def saved(*args, **kwargs):
                    stub.back_paddles = dict(first)
                    found = capture(*args, **kwargs)
                    stub.back_paddles = dict(then)
                    return found

                with patch.object(service, "capture", saved):
                    with self.assertRaises(RestorePreviewOutdatedError):
                        service.restore(prepared, acknowledge_identity_unknown=True)
                self.assertEqual(stub.write_calls, [])
                # Once it was shown, it's replaced.
                stub.back_paddles = dict(has_it)
                result = _prepare_and_restore(service, target.id)
                self.assertEqual(result.kept_bindings, ())
                self.assertIn("back_paddle_M1", stub.write_calls)

    def test_a_macro_that_was_shown_is_replaced_if_only_the_safety_copy_missed_it(self) -> None:
        macro = BackPaddleBinding.from_steps((PaddleStep(0x0F, 300, 600), PaddleStep(0x10, 9, 9)))
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            stub.back_paddles = {MacroSlot.M1: BackPaddleBinding(ControllerButtonTarget.A)}
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            target = service.capture(_basic_trigger(), device_identity=_identity())
            stub.back_paddles = {MacroSlot.M1: macro}
            prepared = service.prepare_restore(target.id)
            capture = service.capture

            def missed(*args, **kwargs):
                stub.back_paddles = {}
                saved = capture(*args, **kwargs)
                stub.back_paddles = {MacroSlot.M1: macro}
                return saved

            with patch.object(service, "capture", missed):
                result = service.restore(prepared, acknowledge_identity_unknown=True)
            self.assertEqual(result.kept_bindings, ())
            self.assertIn("back_paddle_M1", stub.write_calls)

    def test_it_names_what_the_safety_copy_has_not_got(self) -> None:
        def missed(stub):
            stub.polling_rate = None
            stub.button_bindings = {}

        for miss, missing in ((lambda stub: None, ()), (missed, ("polling_rate", "button_bindings[A]"))):
            with tempfile.TemporaryDirectory() as tmp:
                service, stub, _target, prepared = self._prepared(tmp)
                miss(stub)
                result = service.restore(prepared, acknowledge_identity_unknown=True)
                self.assertEqual(result.missing_before, missing)

    def test_the_safety_copy_does_not_need_what_was_not_sent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, stub, _target, prepared = self._prepared(tmp)
            stub.polling_rate = None
            stub.set_polling_rate = lambda _rate: SimpleNamespace(
                outcome=SetPollingRateOutcome.NOT_SENT, error_code=None
            )
            result = service.restore(prepared, acknowledge_identity_unknown=True)
            problems = {field.field_name: field.write_problem for field in result.fields}
            self.assertEqual(problems["polling_rate"], "not_sent")
            self.assertEqual(result.missing_before, ())

    def _two_buttons(self, tmp, *, a_goes: SetButtonBindingOutcome):
        """Restore buttons A and B, where sending A goes as given and B arrives."""

        service, stub, _store = _make_service(tmpdir=tmp, settings_stub=_full_populated_stub())
        x = ButtonMapping.controller_button(ControllerButtonTarget.X)
        stub.button_bindings = {ButtonSlot.A: x, ButtonSlot.B: x}
        target = service.capture(_basic_trigger(), device_identity=_identity())
        prepared = service.prepare_restore(target.id)
        stub.set_button_binding = lambda slot, _mapping: SimpleNamespace(
            outcome=a_goes if slot is ButtonSlot.A else SetButtonBindingOutcome.OK, error_code=None
        )
        return service, stub, prepared

    def test_the_safety_copy_does_not_need_one_button_that_was_not_sent(self) -> None:
        for how, missing in (
            (SetButtonBindingOutcome.NOT_SENT, ("button_bindings[B]",)),
            (SetButtonBindingOutcome.UNKNOWN, ("button_bindings[A]", "button_bindings[B]")),
        ):
            with self.subTest(how), tempfile.TemporaryDirectory() as tmp:
                service, stub, prepared = self._two_buttons(tmp, a_goes=how)
                stub.button_bindings = {}
                result = service.restore(prepared, acknowledge_identity_unknown=True)
                self.assertEqual(result.missing_before, missing)

    def test_a_button_that_went_wrong_does_not_hide_another_that_differs(self) -> None:
        y = ButtonMapping.controller_button(ControllerButtonTarget.Y)
        for how, problem in (
            (SetButtonBindingOutcome.WRITE_FAILED, "failed"),
            (SetButtonBindingOutcome.NOT_SENT, "partly_sent"),
        ):
            for a, b, differs in ((None, y, True), (y, None, False)):
                with self.subTest(how=how, differs=differs), tempfile.TemporaryDirectory() as tmp:
                    service, stub, prepared = self._two_buttons(tmp, a_goes=how)
                    was = dict(stub.button_bindings)
                    now = {ButtonSlot.A: a or was[ButtonSlot.A], ButtonSlot.B: b or was[ButtonSlot.B]}
                    setter = stub.set_button_binding

                    def write(slot, mapping, stub=stub, now=now, setter=setter):
                        stub.button_bindings = now
                        return setter(slot, mapping)

                    stub.set_button_binding = write
                    result = service.restore(prepared, acknowledge_identity_unknown=True)
                    found = next(f for f in result.fields if f.field_name == "button_bindings")
                    self.assertEqual(found.write_problem, problem)
                    # What's on A was never confirmed as sent, so only B can differ.
                    self.assertIs(found.verify_matched, False if differs else None)
                    self.assertEqual(result.mismatched, int(differs))
                    self.assertEqual(found.expected_value is not None, differs)
                    if differs:
                        self.assertTrue(found.expected_value.startswith("B="), found.expected_value)

    def test_an_8_point_curve_alone_is_enough_of_an_answer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub_8point()
            service, stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            read = {"sensitivity_left_8point": True, "sensitivity_right_8point": True}
            self.assertEqual(
                {k: v for k, v in service._do_fresh_read()[1].items() if k.endswith("_8point")}, read
            )
            self.assertTrue(any_read_succeeded({"vibration": False, **read}))
            stub.supports_8point = False
            self.assertNotIn("sensitivity_left_8point", service._do_fresh_read()[1])

    def test_what_could_not_be_read_does_not_stop_it(self) -> None:
        def unreadable(stub):
            stub.polling_rate = None

        def readable(stub):
            stub.polling_rate = PollingRate.HZ_8000

        for before, after in ((unreadable, readable), (readable, unreadable)):
            with self.subTest(before.__name__), tempfile.TemporaryDirectory() as tmp:
                service, stub, _target, prepared = self._prepared(tmp, before=before)
                after(stub)
                service.restore(prepared, acknowledge_identity_unknown=True)
                self.assertIn("vibration", stub.write_calls)

    def test_a_3_point_curve_over_an_8_point_one_is_a_change(self) -> None:
        def finer(stub):
            stub.supports_8point = True
            stub.sensitivity_8point = (_LEFT_8POINT, None)

        with tempfile.TemporaryDirectory() as tmp:
            prepared = self._prepared(tmp, before=finer)[3]
        changing = [delta for delta in prepared.preview.fields if delta.will_change]
        self.assertEqual([delta.field_name for delta in changing], ["sensitivity_left"])
        self.assertIn("70", changing[0].current_value)

    def test_a_controller_without_8_point_curves_shows_the_curve_it_has(self) -> None:
        other = (SensitivityAnchor(20, 90), SensitivityAnchor(50, 95), SensitivityAnchor(80, 99))
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub_8point()
            service, stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            target = service.capture(_basic_trigger(), device_identity=_identity())
            stub.supports_8point = False
            prepared = service.prepare_restore(target.id)
            self.assertEqual(prepared.preview.fields_changing, 0)
            self.assertEqual(prepared.preview.fields_unreadable, 0)
            stub.sensitivity = (other, stub.sensitivity[1])
            changing = [
                delta
                for delta in service.prepare_restore(target.id).preview.fields
                if delta.will_change
            ]
            self.assertEqual([delta.field_name for delta in changing], ["sensitivity_left"])
            self.assertIn("95", changing[0].current_value)
            with self.assertRaises(RestorePreviewOutdatedError):
                service.restore(prepared, acknowledge_identity_unknown=True)
            self.assertEqual(stub.write_calls, [])

    def test_another_kind_of_curve_than_the_one_shown_stops_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, stub, _store = _make_service(
                tmpdir=tmp, settings_stub=_full_populated_stub_8point()
            )
            target = service.capture(_basic_trigger(), device_identity=_identity())
            prepared = service.prepare_restore(target.id)
            stub.supports_8point = False
            with self.assertRaises(RestorePreviewOutdatedError):
                service.restore(prepared, acknowledge_identity_unknown=True)
            self.assertEqual(stub.write_calls, [])


class ComputeRestorePreviewTests(unittest.TestCase):
    """Coverage for :meth:`RestorePointService.compute_restore_preview`.

    The preview mirrors the field surface of :meth:`restore` and never
    raises — read failures become per-field notes. These tests pin the count fields, the per-field
    will_change semantics, and the unreadable-fallback wording so the
    CONFIRM modal's render logic stays trustworthy.
    """

    def _capture_and_drift(
        self,
        *,
        tmpdir: str,
        mutate: Optional[Callable[[_StubSettingsService], None]] = None,
    ):
        """Build a service + RP at one device state; then optionally drift
        the stub so the preview compares two different states.
        Returns ``(service, stub, captured_rp)``.
        """

        stub = _full_populated_stub()
        service, stub, _store = _make_service(tmpdir=tmpdir, settings_stub=stub)
        captured = service.capture(_basic_trigger(), device_identity=_identity())
        assert captured is not None
        if mutate is not None:
            mutate(stub)
        return service, stub, captured

    def test_preview_with_no_drift_reports_zero_changing(self) -> None:
        """When the live device matches the captured RP exactly, the
        preview reports zero changing fields and zero unreadable — every
        delta is the unchanged steady state. The CONFIRM modal uses this
        to render the "No changes detected" copy.
        """
        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, captured = self._capture_and_drift(tmpdir=tmp)
            preview = service.compute_restore_preview(captured.id)
            self.assertEqual(preview.fields_changing, 0)
            self.assertEqual(preview.fields_unreadable, 0)
            self.assertGreater(preview.fields_unchanged, 0)
            for delta in preview.fields:
                self.assertFalse(
                    delta.will_change,
                    f"{delta.field_name}: should be unchanged",
                )
                self.assertIsNone(delta.note)
                self.assertIsNotNone(delta.current_value)
                self.assertIsNotNone(delta.target_value)

    def test_preview_with_all_drift_reports_every_field_changing(self) -> None:
        """When every readable field has drifted post-capture, the preview
        reports each one as changing with both current and target values
        populated.
        """
        def _drift(stub: _StubSettingsService) -> None:
            stub.polling_rate = PollingRate.HZ_8000
            stub.step_size = 999
            stub.vibration = VibrationSettings(
                99, 99, 99, 99, TriggerVibrationMode.NATIVE
            )
            stub.deadzones = StickDeadzones(99, 99, 99, 99)
            stub.axis_inversion = (
                AxisInversion(True, True), AxisInversion(True, True),
            )
            stub.sensitivity = (
                (
                    SensitivityAnchor(99, 99),
                    SensitivityAnchor(99, 99),
                    SensitivityAnchor(99, 99),
                ),
                (
                    SensitivityAnchor(99, 99),
                    SensitivityAnchor(99, 99),
                    SensitivityAnchor(99, 99),
                ),
            )
            stub.trigger = (
                TriggerSettings(99, 99, TriggerMode.LONG),
                TriggerSettings(99, 99, TriggerMode.LONG),
            )
            stub.button_bindings = {
                ButtonSlot.A: ButtonMapping.controller_button(
                    ControllerButtonTarget.X
                ),
            }
            stub.lighting_zones = {
                LightingZone.HOME: LightingSettings(
                    True, LightingMode.ALWAYS_ON, 50, RgbColor(99, 99, 99)
                ),
            }

        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, captured = self._capture_and_drift(
                tmpdir=tmp, mutate=_drift
            )
            preview = service.compute_restore_preview(captured.id)
            self.assertGreater(preview.fields_changing, 0)
            self.assertEqual(preview.fields_unchanged, 0)
            self.assertEqual(preview.fields_unreadable, 0)
            for delta in preview.fields:
                self.assertTrue(
                    delta.will_change,
                    f"{delta.field_name}: should be changing",
                )
                self.assertIsNotNone(delta.current_value)
                self.assertIsNotNone(delta.target_value)
                self.assertNotEqual(delta.current_value, delta.target_value)

    def test_preview_reports_unreadable_when_getter_raises(self) -> None:
        """When a fresh-read getter raises (HID timeout, OSError), the
        preview's matching delta has ``current_value=None`` and a note
        containing the exception text. The preview must NOT propagate.
        """
        with tempfile.TemporaryDirectory() as tmp:
            service, stub, captured = self._capture_and_drift(tmpdir=tmp)

            def _raise_polling():
                raise TimeoutError("HID read timed out after 967ms")

            stub.get_polling_rate = _raise_polling
            preview = service.compute_restore_preview(captured.id)
            polling = next(
                d for d in preview.fields if d.field_name == "polling_rate"
            )
            self.assertIsNone(polling.current_value)
            self.assertFalse(polling.will_change)
            self.assertIsNotNone(polling.note)
            self.assertIn("TimeoutError", polling.note)
            self.assertIn("967ms", polling.note)
            self.assertGreaterEqual(preview.fields_unreadable, 1)

    def test_preview_reports_unreadable_when_getter_returns_none(self) -> None:
        """When a getter returns ``None`` cleanly (no exception), the
        impacted delta still surfaces as unreadable with the
        "device not readable" fallback note — the user sees the same
        column for both unsupported-getter and exception cases.
        """
        with tempfile.TemporaryDirectory() as tmp:
            service, stub, captured = self._capture_and_drift(tmpdir=tmp)
            stub.polling_rate = None
            preview = service.compute_restore_preview(captured.id)
            polling = next(
                d for d in preview.fields if d.field_name == "polling_rate"
            )
            self.assertIsNone(polling.current_value)
            self.assertFalse(polling.will_change)
            self.assertEqual(polling.note, "device not readable")

    def test_preview_includes_every_writable_scalar_target_field(self) -> None:
        """The preview mirrors the restore() field surface — every
        writable scalar that the captured RP recorded shows up as one
        delta with ``target_value`` set.
        """
        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, captured = self._capture_and_drift(tmpdir=tmp)
            preview = service.compute_restore_preview(captured.id)
            names = {d.field_name for d in preview.fields}
            for expected in (
                "polling_rate",
                "step_size",
                "vibration",
                "deadzones",
                "axis_inversion_left",
                "axis_inversion_right",
                "sensitivity_left",
                "sensitivity_right",
                "trigger_left",
                "trigger_right",
            ):
                self.assertIn(expected, names, f"missing scalar {expected}")

    def test_preview_breaks_collections_into_per_slot_entries(self) -> None:
        """``button_bindings`` and ``lighting_zones`` expand to one delta
        per captured slot/zone so the modal can call out exactly which
        binding or zone changed.
        """
        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, captured = self._capture_and_drift(tmpdir=tmp)
            preview = service.compute_restore_preview(captured.id)
            names = {d.field_name for d in preview.fields}
            # _full_populated_stub captures button_bindings[A] + lighting_zones[HOME].
            self.assertIn("button_bindings[A]", names)
            self.assertIn("lighting_zones[HOME]", names)

    def test_preview_renders_scalar_str_values_inline(self) -> None:
        """Per-field ``target_value`` / ``current_value`` are compact
        renderings (same convention the restore-result-enrichment work uses on
        :class:`RestoreFieldOutcome`). For ``PollingRate``, that means a
        user-facing Hz value rather than the enum repr.
        """
        def _drift(stub: _StubSettingsService) -> None:
            stub.polling_rate = PollingRate.HZ_8000

        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, captured = self._capture_and_drift(
                tmpdir=tmp, mutate=_drift
            )
            preview = service.compute_restore_preview(captured.id)
            polling = next(
                d for d in preview.fields if d.field_name == "polling_rate"
            )
            self.assertTrue(polling.will_change)
            self.assertEqual(polling.target_value, "1000 Hz")
            self.assertEqual(polling.current_value, "8000 Hz")

    def test_preview_renders_collection_values_compactly(self) -> None:
        """Per the compact-preview rendering: collection-type fields
        (vibration, deadzones, axis_inversion, trigger, sensitivity,
        button binding entries, lighting zone entries) render via the
        :mod:`zd_app.services.restore_field_formatting` helper — NOT
        ``str(dataclass)`` — so the modal does not leak class names
        like ``VibrationSettings(``.

        Drifts every collection-type field so each one populates both
        ``current_value`` and ``target_value``.
        """
        def _drift(stub: _StubSettingsService) -> None:
            stub.vibration = VibrationSettings(
                99, 99, 99, 99, TriggerVibrationMode.STEREO_RESONANCE
            )
            stub.deadzones = StickDeadzones(99, 99, 99, 99)
            stub.axis_inversion = (
                AxisInversion(True, True),
                AxisInversion(True, True),
            )
            stub.sensitivity = (
                (
                    SensitivityAnchor(11, 22),
                    SensitivityAnchor(33, 44),
                    SensitivityAnchor(55, 66),
                ),
                (
                    SensitivityAnchor(11, 22),
                    SensitivityAnchor(33, 44),
                    SensitivityAnchor(55, 66),
                ),
            )
            stub.trigger = (
                TriggerSettings(20, 80, TriggerMode.SHORT),
                TriggerSettings(20, 80, TriggerMode.SHORT),
            )
            stub.button_bindings = {
                ButtonSlot.A: ButtonMapping.controller_button(
                    ControllerButtonTarget.X
                ),
            }
            stub.lighting_zones = {
                LightingZone.HOME: LightingSettings(
                    True, LightingMode.BREATH, 50, RgbColor(99, 88, 77)
                ),
            }

        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, captured = self._capture_and_drift(
                tmpdir=tmp, mutate=_drift
            )
            preview = service.compute_restore_preview(captured.id)
            by_name = {d.field_name: d for d in preview.fields}

            for field in (
                "vibration",
                "deadzones",
                "axis_inversion_left",
                "axis_inversion_right",
                "sensitivity_left",
                "sensitivity_right",
                "trigger_left",
                "trigger_right",
                "button_bindings[A]",
                "lighting_zones[HOME]",
            ):
                delta = by_name[field]
                for rendered in (delta.current_value, delta.target_value):
                    self.assertIsNotNone(rendered, f"{field}: rendered None")
                    for fragment in (
                        "VibrationSettings(",
                        "StickDeadzones(",
                        "AxisInversion(",
                        "TriggerSettings(",
                        "ButtonMapping(",
                        "LightingSettings(",
                        "SensitivityAnchor(",
                        "RgbColor(",
                    ):
                        self.assertNotIn(
                            fragment,
                            rendered,
                            f"{field}: leaked class name {fragment!r} in {rendered!r}",
                        )

            # Spot-check that the compact info actually made it through —
            # vibration carries all four strength bytes plus mode name.
            vibration = by_name["vibration"]
            for fragment in ("10", "20", "30", "40", "Native"):
                self.assertIn(fragment, vibration.target_value)
            for fragment in ("99", "Stereo resonance"):
                self.assertIn(fragment, vibration.current_value)

            # Deadzones carry all four values (captured 5/6/90/91).
            deadzones = by_name["deadzones"]
            for fragment in ("5", "6", "90", "91"):
                self.assertIn(fragment, deadzones.target_value)

            # Button mapping renders the target name (X in drift, B in capture).
            self.assertIn("X", by_name["button_bindings[A]"].current_value)
            self.assertIn("B", by_name["button_bindings[A]"].target_value)

    def test_preview_step_size_drift_picked_up(self) -> None:
        """Specific drift case from today's smoke: step_size is one of the
        burst-vulnerable fields that motivated this preview. The user
        drifts step_size via the wrapper, then chooses Restore — the
        preview must show the diff so they understand what's about to
        change.
        """
        def _drift(stub: _StubSettingsService) -> None:
            stub.step_size = 75   # drifted from captured 128

        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, captured = self._capture_and_drift(
                tmpdir=tmp, mutate=_drift
            )
            preview = service.compute_restore_preview(captured.id)
            step = next(d for d in preview.fields if d.field_name == "step_size")
            self.assertTrue(step.will_change)
            self.assertEqual(step.current_value, "75")
            self.assertEqual(step.target_value, "128")

    def test_preview_does_not_raise_when_every_getter_fails(self) -> None:
        """End-to-end honesty: even if every read fails (HID is
        completely unreachable), the preview returns a sensible
        all-unreadable result rather than raising. The CONFIRM modal
        then renders the unreadable count.
        """
        with tempfile.TemporaryDirectory() as tmp:
            service, stub, captured = self._capture_and_drift(tmpdir=tmp)

            def _raise(*_a, **_kw):
                raise TimeoutError("HID read timed out")

            stub.get_polling_rate = _raise
            stub.get_vibration = _raise
            stub.get_deadzones = _raise
            stub.get_axis_inversion = _raise
            stub.get_sensitivity_curves = _raise
            stub.get_trigger_settings = _raise
            stub.get_motion_settings = _raise
            stub.get_step_size = _raise
            stub.get_button_binding = lambda _slot: _raise()
            stub.get_zone_lighting = lambda _zone: _raise()
            stub.get_back_paddle_binding = lambda _slot: _raise()

            preview = service.compute_restore_preview(captured.id)
            self.assertEqual(preview.fields_changing, 0)
            self.assertEqual(preview.fields_unchanged, 0)
            self.assertGreater(preview.fields_unreadable, 0)
            for delta in preview.fields:
                self.assertIsNone(delta.current_value)
                self.assertIsNotNone(delta.note)


class DeleteTests(unittest.TestCase):
    """service.delete() — thin pass-through to :meth:`RestorePointStore.delete`."""

    def test_delete_passes_through_to_store_and_removes_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, store = _make_service(
                tmpdir=tmp, settings_stub=_full_populated_stub()
            )
            rp = service.capture(_basic_trigger(), device_identity=_identity())
            assert rp is not None
            self.assertTrue(service.delete(rp.id))
            with self.assertRaises(FileNotFoundError):
                store.load(rp.id)

    def test_delete_returns_false_for_unknown_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, _store = _make_service(
                tmpdir=tmp, settings_stub=_full_populated_stub()
            )
            self.assertFalse(service.delete("rp_does_not_exist"))

    def test_delete_without_ledger_does_not_crash(self) -> None:
        # Default _make_service has wear_ledger=None — delete must work
        # without firing any event (mirrors the capture/restore contract).
        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, store = _make_service(
                tmpdir=tmp, settings_stub=_full_populated_stub()
            )
            rp = service.capture(_basic_trigger(), device_identity=_identity())
            assert rp is not None
            self.assertTrue(service.delete(rp.id))
            valid, _ = store.list()
            self.assertEqual(valid, [])


class WearLedgerIntegrationTests(unittest.TestCase):
    """RestorePointService writes wear-ledger events on capture + restore +
    delete."""

    def _service_with_ledger(self, tmp: str) -> tuple[
        RestorePointService,
        _StubSettingsService,
        "WearLedgerService",
    ]:
        from zd_app.services.wear_ledger import WearLedgerService

        stub = _full_populated_stub()
        store = RestorePointStore(tmp + "/restore_points")
        coordinator = SettingsApplyCoordinator(stub, field_trailer_delay_s=0, step_size_trailer_delay_s=0)  # type: ignore[arg-type]
        ledger = WearLedgerService(base_dir=Path(tmp) / "wear_ledger")
        service = RestorePointService(
            store=store,
            settings_service=stub,  # type: ignore[arg-type]
            apply_coordinator=coordinator,
            app_version="2.0.0-test",
            app_build_commit="abc1234",
            clock=lambda: 1000.0,
            utc_now=lambda: datetime(2026, 5, 24, 19, 3, 55, tzinfo=timezone.utc),
            wear_ledger=ledger,
        )
        return service, stub, ledger

    def test_capture_emits_rp_capture_event(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, ledger = self._service_with_ledger(tmp)
            rp = service.capture(_basic_trigger(), device_identity=_identity())
            self.assertIsNotNone(rp)
            assert rp is not None
            events = ledger.read_events()
            capture_events = [e for e in events if e.event_type == "rp_capture"]
            self.assertEqual(len(capture_events), 1)
            self.assertEqual(capture_events[0].details["rp_id"], rp.id)
            self.assertEqual(capture_events[0].details["title"], rp.title)
            self.assertIn(rp.title, capture_events[0].summary)

    def test_a_restore_that_wrote_nothing_is_not_an_event(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, stub, ledger = self._service_with_ledger(tmp)
            plain = ButtonMapping.controller_button(ControllerButtonTarget.B)
            stub.__init__()
            stub.button_bindings = {ButtonSlot.A: plain}
            rp = service.capture(_basic_trigger(), device_identity=_identity())
            assert rp is not None
            stub.button_bindings = {ButtonSlot.A: ButtonMapping(0x03, 0x00, 0x01)}
            self.assertTrue(_prepare_and_restore(service, rp.id).nothing_written)
            self.assertNotIn("rp_restore", [e.event_type for e in ledger.read_events()])

    def test_a_restore_refused_before_sending_is_not_an_event_either(self) -> None:
        for outcome, sent in (
            (WriteOutcome.NOT_SENT, False), (WriteOutcome.WRITE_FAILED, True),
            (RuntimeError("boom"), True),
        ):
            with self.subTest(outcome), tempfile.TemporaryDirectory() as tmp:
                service, stub, ledger = self._service_with_ledger(tmp)
                stub.__init__()
                stub.polling_rate = PollingRate.HZ_8000
                rp = service.capture(_basic_trigger(), device_identity=_identity())
                assert rp is not None
                stub.polling_rate = PollingRate.HZ_1000
                wrong = isinstance(outcome, Exception)
                stub.set_polling_rate = MagicMock(
                    side_effect=outcome if wrong else None,
                    return_value=SimpleNamespace(outcome=outcome, error_code=None),
                )
                result = _prepare_and_restore(service, rp.id)
                counts = {
                    "attempted": 1, "write_failed": int(sent and not wrong),
                    "not_sent": int(not sent), "write_unknown": int(wrong),
                }
                self.assertEqual({name: getattr(result, name) for name in counts}, counts)
                self.assertEqual(result.label, RestoreResultLabel.RESTORE_FAILED)
                self.assertEqual(result.nothing_written, not sent)
                self.assertEqual(
                    "rp_restore" in [e.event_type for e in ledger.read_events()], sent
                )
                attempt = service._store.load(rp.id).last_restore_attempt
                self.assertEqual(attempt is not None, sent)
                if sent:
                    self.assertEqual({name: getattr(attempt, name) for name in counts}, counts)
                    (details,) = (
                        e.details for e in ledger.read_events() if e.event_type == "rp_restore"
                    )
                    self.assertEqual({name: details[name] for name in counts}, counts)

    def test_restore_emits_rp_restore_event_with_result_label(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, ledger = self._service_with_ledger(tmp)
            rp = service.capture(_basic_trigger(), device_identity=_identity())
            assert rp is not None
            result = _prepare_and_restore(service, rp.id)
            restore_events = [
                e for e in ledger.read_events() if e.event_type == "rp_restore"
            ]
            self.assertEqual(len(restore_events), 1)
            self.assertEqual(restore_events[0].details["rp_id"], rp.id)
            self.assertEqual(
                restore_events[0].details["result_label"], result.label.value
            )
            self.assertIn(rp.title, restore_events[0].summary)

    def test_capture_without_ledger_does_not_crash(self) -> None:
        # Default _make_service has wear_ledger=None — capture/restore must
        # continue to work without firing any event.
        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, _store = _make_service(
                tmpdir=tmp, settings_stub=_full_populated_stub()
            )
            rp = service.capture(_basic_trigger(), device_identity=_identity())
            self.assertIsNotNone(rp)

    def test_delete_emits_rp_delete_event_with_title(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, ledger = self._service_with_ledger(tmp)
            rp = service.capture(_basic_trigger(), device_identity=_identity())
            assert rp is not None
            self.assertTrue(service.delete(rp.id))
            delete_events = [
                e for e in ledger.read_events() if e.event_type == "rp_delete"
            ]
            self.assertEqual(len(delete_events), 1)
            self.assertEqual(delete_events[0].details["rp_id"], rp.id)
            self.assertEqual(delete_events[0].details["title"], rp.title)
            self.assertIn(rp.title, delete_events[0].summary)

    def test_delete_miss_emits_no_event(self) -> None:
        # A no-op delete (id not in the vault) must not pollute the
        # maintenance log with a "Deleted" line for something that never
        # went away.
        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, ledger = self._service_with_ledger(tmp)
            self.assertFalse(service.delete("rp_does_not_exist"))
            self.assertEqual(
                [e for e in ledger.read_events() if e.event_type == "rp_delete"],
                [],
            )


class Restore8PointSensitivityTests(unittest.TestCase):
    """The 1.2.9 / fw-1.24 8-point (cat 0x86) curve survives capture → store →
    restore and is written + verified in place of the 3-point curve on a capable
    device, while a legacy controller is byte-for-byte unaffected (fold design,
    see ``_SENSITIVITY_8POINT_RIDERS``).
    """

    # -- capable device ------------------------------------------------------

    def test_capture_records_8point_curve_on_capable_device(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, store = _make_service(
                tmpdir=tmp, settings_stub=_full_populated_stub_8point()
            )
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None
            # In-memory snapshot carries it...
            self.assertEqual(captured.snapshot.sensitivity_left_8point, _LEFT_8POINT)
            self.assertEqual(captured.snapshot.sensitivity_right_8point, _RIGHT_8POINT)
            # ...and so does the snapshot after a codec round-trip through the
            # store (the dependency this work builds on top of).
            reloaded = store.load(captured.id)
            self.assertEqual(reloaded.snapshot.sensitivity_left_8point, _LEFT_8POINT)
            self.assertEqual(reloaded.snapshot.sensitivity_right_8point, _RIGHT_8POINT)

    def test_restore_writes_and_verifies_8point_on_capable_device(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub_8point()
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None
            result = _prepare_and_restore(service, captured.id)

            self.assertEqual(result.label, RestoreResultLabel.VERIFIED)
            self.assertEqual(result.write_failed, 0)
            self.assertEqual(result.mismatched, 0)
            # The 8-point write actually went to the device via the 0x86 setters.
            self.assertIn(
                "sens_left",
                stub.write_calls,
            )
            # The verify set carries the 8-point fields, not the 3-point hosts.
            names = {f.field_name for f in result.fields}
            self.assertIn("sensitivity_left_8point", names)
            self.assertIn("sensitivity_right_8point", names)
            self.assertNotIn("sensitivity_left", names)
            self.assertNotIn("sensitivity_right", names)
            left = next(
                f for f in result.fields if f.field_name == "sensitivity_left_8point"
            )
            self.assertTrue(left.write_succeeded)
            self.assertIs(left.verify_matched, True)

    def test_restore_downgrade_verifies_the_sent_3point_hosts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub_8point()
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None

            # The point was captured on a capable controller, then the restore
            # probe cannot confirm cat-0x86. The coordinator writes the host
            # curves; the 8-point read-back is unavailable and must not turn
            # the actual 3-point restore into an "unverified" result.
            stub.supports_8point = False
            result = _prepare_and_restore(service, captured.id)

            self.assertEqual(
                result.sensitivity_downgrades,
                ("sens_left", "sens_right"),
            )
            self.assertEqual(result.label, RestoreResultLabel.VERIFIED)
            names = {field.field_name for field in result.fields}
            self.assertIn("sensitivity_left", names)
            self.assertIn("sensitivity_right", names)
            self.assertNotIn("sensitivity_left_8point", names)
            self.assertNotIn("sensitivity_right_8point", names)
            self.assertTrue(
                next(
                    field
                    for field in result.fields
                    if field.field_name == "sensitivity_left"
                ).verify_matched
            )

    def test_a_3_point_curve_is_only_confirmed_if_the_8_point_one_goes_through_it(self) -> None:
        bend = (SensitivityAnchor(25, 10), SensitivityAnchor(50, 30), SensitivityAnchor(75, 65))

        def finer(*points):
            return tuple(SensitivityAnchor(x, y) for x, y in points)

        through = finer((5, 2), (25, 10), (30, 14), (45, 26), (60, 41), (75, 65), (90, 85), (100, 100))
        straight = finer(*((x, x) for x in (10, 20, 30, 40, 55, 70, 85, 100)))
        short = finer(*((x, x) for x in (30, 35, 40, 45, 50, 55, 60, 65)))
        for curve, matched in ((through, True), (straight, None), (short, None)):
            with self.subTest(curve=curve), tempfile.TemporaryDirectory() as tmp:
                stub = _full_populated_stub()
                stub.sensitivity = (bend, bend)
                service, stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
                target = service.capture(_basic_trigger(), device_identity=_identity())
                stub.supports_8point = True
                stub.sensitivity_8point = (curve, through)
                result = _prepare_and_restore(service, target.id)
                left, right = (
                    next(field for field in result.fields if field.field_name == name)
                    for name in ("sensitivity_left", "sensitivity_right")
                )
                self.assertTrue(left.write_succeeded)
                self.assertIs(left.verify_matched, matched)
                self.assertIs(right.verify_matched, True)
                unclear = verify_applied_snapshot(
                    target.snapshot,
                    replace(
                        target.snapshot,
                        sensitivity_left_8point=curve,
                        sensitivity_right_8point=through,
                    ),
                )[1]
                self.assertEqual("sensitivity_left" in unclear, matched is None)
                self.assertNotIn("sensitivity_right", unclear)

    def test_an_8_point_curve_can_be_put_back_without_its_3_point_one(self) -> None:
        for capable in (True, False):
            with self.subTest(capable=capable), tempfile.TemporaryDirectory() as tmp:
                stub = _full_populated_stub_8point()
                curves = stub.sensitivity
                stub.sensitivity = None  # That answer was missed.
                service, stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
                saved = service.capture(_basic_trigger(), device_identity=_identity())
                self.assertEqual(saved.coverage.fields["sensitivity_left"].state, CoverageState.CAPTURED)
                self.assertIn("sensitivity_left_8point", restorable_field_names(saved))
                self.assertNotIn(
                    "sensitivity_left_8point",
                    _filter_snapshot_for_restore(saved.snapshot, saved.coverage, {"sensitivity_left"})[1],
                )
                stub.sensitivity = curves
                stub.supports_8point = capable
                preview = service.prepare_restore(saved.id).preview
                self.assertEqual(
                    [d.field_name for d in preview.fields if d.current_value is None],
                    [] if capable else ["sensitivity_left_8point", "sensitivity_right_8point"],
                )
                self.assertEqual(preview.fields_changing, 0)
                stub.sensitivity = None if capable else curves
                result = _prepare_and_restore(service, saved.id)
                sent = [call for call in stub.write_calls if call.startswith("sens")]
                self.assertEqual(sent, ["sens_left", "sens_right"] if capable else [])
                # On its own it was enough to go back to.
                self.assertEqual(result.missing_before, ())
                self.assertEqual(
                    result.left_out_curves, () if capable else ("sens_left", "sens_right")
                )
                names = [field.field_name for field in result.fields]
                self.assertEqual("sensitivity_left_8point" in names, capable)
                self.assertNotIn("sensitivity_left", names)

    def test_restore_8point_uses_0x86_setter_not_3point(self) -> None:
        # The coordinator must reach for the 8-point setter on a capable device;
        # the 3-point setter must not fire for a stick that has an 8-point curve.
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub_8point()

            calls: dict[str, object] = {}
            orig_8 = stub.set_left_stick_sensitivity_curve_8point
            orig_3 = stub.set_left_stick_sensitivity_curve

            def _rec_8(anchors):
                calls["8point"] = anchors
                return orig_8(anchors)

            def _rec_3(anchors):
                calls["3point"] = anchors
                return orig_3(anchors)

            stub.set_left_stick_sensitivity_curve_8point = _rec_8  # type: ignore[assignment]
            stub.set_left_stick_sensitivity_curve = _rec_3  # type: ignore[assignment]

            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None
            _prepare_and_restore(service, captured.id)

            self.assertEqual(calls.get("8point"), _LEFT_8POINT)
            self.assertNotIn("3point", calls)

    def test_restore_partial_when_8point_write_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub_8point()
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None
            # The 8-point writer emits the shared ``sens_left`` label; failing it
            # must flip the 8-point field outcome.
            stub.fail_labels = {"sens_left"}
            result = _prepare_and_restore(service, captured.id)

            self.assertEqual(result.label, RestoreResultLabel.PARTIALLY_RESTORED)
            left = next(
                f for f in result.fields if f.field_name == "sensitivity_left_8point"
            )
            self.assertFalse(left.write_succeeded)

    def test_restore_mismatch_when_8point_readback_differs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub_8point()
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None
            # Drift the live 8-point curve after capture: writes report OK but
            # the read-back differs from the captured curve.
            drifted = tuple(SensitivityAnchor(a.x, a.y + 1) for a in _LEFT_8POINT)
            stub.sensitivity_8point = (drifted, _RIGHT_8POINT)
            result = _prepare_and_restore(service, captured.id)

            self.assertEqual(result.label, RestoreResultLabel.MISMATCH_AFTER_RESTORE)
            left = next(
                f for f in result.fields if f.field_name == "sensitivity_left_8point"
            )
            self.assertIs(left.verify_matched, False)
            self.assertIsNotNone(left.expected_value)
            self.assertIsNotNone(left.observed_value)

    def test_a_rough_copy_of_an_unread_curve_is_not_saved(self) -> None:
        both, left, neither = (
            {"sensitivity_left", "sensitivity_right"}, {"sensitivity_left"}, set()
        )
        for curves, capable, known, saved in (
            ((_LEFT_8POINT, _RIGHT_8POINT), True, True, both),
            ((_LEFT_8POINT, None), True, True, left),
            ((None, None), True, True, neither),
            ((None, None), False, None, neither),  # It didn't get to answer.
            ((None, None), False, False, both),  # It only has 3-point curves.
        ):
            with self.subTest(curves=curves, known=known), tempfile.TemporaryDirectory() as tmp:
                stub = _full_populated_stub_8point()
                stub.sensitivity_8point = curves
                stub.supports_8point = capable
                stub.has_8point_sensitivity = known
                service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
                captured = service.capture(_basic_trigger(), device_identity=_identity())
                for field in both:
                    self.assertEqual(
                        getattr(captured.snapshot, field) is not None, field in saved, field
                    )
                    self.assertEqual(
                        captured.coverage.fields[field].state is CoverageState.CAPTURED,
                        field in saved,
                        field,
                    )
                    _snapshot, _read, errors = service._do_fresh_read()
                    self.assertEqual(field in errors, field not in saved, field)

    def test_mixed_one_stick_8point_other_unread(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub_8point()
            # Only LEFT could be read.
            stub.sensitivity_8point = (_LEFT_8POINT, None)
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None
            result = _prepare_and_restore(service, captured.id)

            names = {f.field_name for f in result.fields}
            self.assertIn("sensitivity_left_8point", names)
            self.assertNotIn("sensitivity_right", names)
            self.assertNotIn("sensitivity_left", names)
            self.assertNotIn("sensitivity_right_8point", names)
            self.assertEqual(result.label, RestoreResultLabel.VERIFIED)

    def test_excluding_host_stick_drops_the_8point_rider(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub_8point()
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None
            result = _prepare_and_restore(
                service,
                captured.id,
                excluded_fields={"sensitivity_left"},
            )
            names = {f.field_name for f in result.fields}
            # Excluding the host drops its rider too — neither left field is
            # attempted; the right stick still rides 8-point.
            self.assertNotIn("sensitivity_left", names)
            self.assertNotIn("sensitivity_left_8point", names)
            self.assertIn("sensitivity_right_8point", names)

    def test_coverage_folds_8point_into_sensitivity_no_extra_entries(self) -> None:
        # The fold guarantee: a capable device produces NO per-stick 8-point
        # coverage row and the supported total is unchanged from a legacy device.
        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, _store = _make_service(
                tmpdir=tmp, settings_stub=_full_populated_stub_8point()
            )
            rp = service.capture(_basic_trigger(), device_identity=_identity())
            assert rp is not None
            self.assertNotIn("sensitivity_left_8point", rp.coverage.fields)
            self.assertNotIn("sensitivity_right_8point", rp.coverage.fields)
            self.assertEqual(rp.coverage.total_supported_count, 13)

    def test_preview_shows_8point_delta_on_capable_device(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub_8point()
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None
            preview = service.compute_restore_preview(captured.id)
            names = {d.field_name for d in preview.fields}
            self.assertIn("sensitivity_left_8point", names)
            self.assertIn("sensitivity_right_8point", names)
            self.assertNotIn("sensitivity_left", names)
            self.assertNotIn("sensitivity_right", names)
            left = next(
                d for d in preview.fields
                if d.field_name == "sensitivity_left_8point"
            )
            # All 8 anchor pairs render (no truncation in the diff helper).
            self.assertIn("0/0", left.target_value)
            self.assertIn("70/70", left.target_value)

    # -- legacy device (regression guard) ------------------------------------

    def test_legacy_device_restore_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()  # not capable
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None
            # No 8-point captured; the probe answered not-capable.
            self.assertIsNone(captured.snapshot.sensitivity_left_8point)
            self.assertIsNone(captured.snapshot.sensitivity_right_8point)

            result = _prepare_and_restore(service, captured.id)
            names = {f.field_name for f in result.fields}
            # Still verifies the 3-point hosts; no 8-point field appears anywhere.
            self.assertIn("sensitivity_left", names)
            self.assertIn("sensitivity_right", names)
            self.assertNotIn("sensitivity_left_8point", names)
            self.assertNotIn("sensitivity_right_8point", names)
            self.assertEqual(result.label, RestoreResultLabel.VERIFIED)

    def test_legacy_device_never_probes_per_stick_8point(self) -> None:
        # A not-capable device must answer the capability probe False and never
        # issue the per-stick 0x86 reads (mirrors get_all_settings).
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            calls = {"per_stick": 0}
            orig = stub.get_sensitivity_curve_8point

            def _count(stick):
                calls["per_stick"] += 1
                return orig(stick)

            stub.get_sensitivity_curve_8point = _count  # type: ignore[assignment]
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            service.capture(_basic_trigger(), device_identity=_identity())
            self.assertEqual(calls["per_stick"], 0)


def _exhausting_clock(*ticks: float, then: float = 10_000.0) -> Callable[[], float]:
    """Scripted clock: yields ``ticks`` in order, then sticks at ``then``."""

    remaining = list(ticks)

    def _clock() -> float:
        if remaining:
            return remaining.pop(0)
        return then

    return _clock


_BUDGET_SKIP = "skipped: batch read budget exhausted"


class BatchReadBudgetTests(unittest.TestCase):
    """B4/B5: ``_do_fresh_read`` under an exhausted batch budget.

    Skipped fields must be recorded as UNREADABLE (``read_errors`` carries the
    "skipped:" marker) — never as legitimately absent — and ``capture()`` must
    still succeed with honestly-reduced coverage counts.
    """

    # Every snapshot field downstream of the first getter (polling_rate). The
    # 8-point riders are included: the capability probe was budget-skipped, so
    # capability is unknown and the riders are unread, unlike a not-capable
    # device where they are legitimately absent.
    _EXPECTED_SKIPPED_FIELDS = frozenset(
        {
            "vibration",
            "deadzones",
            "axis_inversion_left",
            "axis_inversion_right",
            "sensitivity_left",
            "sensitivity_right",
            "sensitivity_left_8point",
            "sensitivity_right_8point",
            "trigger_left",
            "trigger_right",
            "motion_settings",
            "step_size",
            "button_bindings",
            "lighting_zones",
            "back_paddle_bindings",
        }
    )

    def _budget_service(
        self, tmpdir: str
    ) -> tuple[RestorePointService, _StubSettingsService, RestorePointStore]:
        # Deadline is computed at tick 0.0 (-> 8.0); the first getter's guard
        # sees 1.0 (issued), and every guard after that sees 10_000
        # (exhausted), so exactly one getter — polling_rate — runs.
        stub = _full_populated_stub()
        store = RestorePointStore(tmpdir)
        service = RestorePointService(
            store=store,
            settings_service=stub,  # type: ignore[arg-type]
            apply_coordinator=SettingsApplyCoordinator(stub, field_trailer_delay_s=0, step_size_trailer_delay_s=0),  # type: ignore[arg-type]
            app_version="2.0.0-test",
            app_build_commit="abc1234",
            clock=_exhausting_clock(0.0, 1.0),
            utc_now=lambda: datetime(2026, 6, 10, 12, 0, 0, tzinfo=timezone.utc),
        )
        return service, stub, store

    def test_fresh_read_budget_skip_provenance(self) -> None:
        # B4 (read side): skipped scalars land in read_errors with the
        # "skipped:" prefix; collection read_success sets stay empty.
        with tempfile.TemporaryDirectory() as tmp:
            service, stub, _store = self._budget_service(tmp)

            with self.assertLogs(
                "zd_app.services.restore_point_service", level="WARNING"
            ) as cm:
                snapshot, read_success, read_errors = (
                    service.read_current_state_with_provenance()
                )

            # The first getter completed before the deadline...
            self.assertEqual(snapshot.polling_rate, stub.polling_rate)
            self.assertTrue(read_success["polling_rate"])
            self.assertNotIn("polling_rate", read_errors)
            # ...and every later field is marked unreadable, not absent.
            self.assertEqual(
                read_errors,
                {name: _BUDGET_SKIP for name in self._EXPECTED_SKIPPED_FIELDS},
            )
            for name in self._EXPECTED_SKIPPED_FIELDS:
                self.assertTrue(read_errors[name].startswith("skipped:"), name)
            self.assertIsNone(snapshot.vibration)
            self.assertIsNone(snapshot.deadzones)
            self.assertIsNone(snapshot.step_size)
            self.assertIsNone(snapshot.sensitivity_left_8point)
            self.assertEqual(snapshot.button_bindings, {})
            # Collection read_success sets stay partial/empty rather than lying.
            self.assertEqual(read_success["button_bindings"], set())
            self.assertEqual(read_success["lighting_zones"], set())
            self.assertEqual(read_success["back_paddle_bindings"], set())
            self.assertFalse(read_success["vibration"])
            # Exactly one budget warning for the whole fresh read.
            self.assertEqual(len(cm.records), 1)
            self.assertIn("batch read budget", cm.output[0])

    def test_capture_succeeds_with_not_captured_coverage_under_exhaustion(
        self,
    ) -> None:
        # B4 (capture side): a budget-truncated fresh read still counts as
        # FRESH_READ and saves; the skipped fields surface as NOT_CAPTURED.
        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, store = self._budget_service(tmp)

            rp = service.capture(_basic_trigger(), device_identity=_identity())

            self.assertIsNotNone(rp)
            assert rp is not None
            self.assertEqual(rp.coverage.capture_source, CaptureSource.FRESH_READ)
            self.assertEqual(
                rp.coverage.fields["polling_rate"].state, CoverageState.CAPTURED
            )
            for name in (
                "vibration",
                "deadzones",
                "sensitivity_left",
                "trigger_right",
                "step_size",
                "button_bindings",
                "lighting_zones",
            ):
                self.assertEqual(
                    rp.coverage.fields[name].state, CoverageState.NOT_CAPTURED, name
                )
            # Saved to the vault despite the truncated read.
            points, skipped_files = store.list()
            self.assertEqual([p.id for p in points], [rp.id])
            self.assertEqual(skipped_files, [])

    def test_capture_coverage_counts_reflect_budget_skips(self) -> None:
        # B5: the headline coverage counts admit the truncation — only
        # polling_rate (supported, DEVICE category) was captured.
        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, _store = self._budget_service(tmp)

            rp = service.capture(_basic_trigger(), device_identity=_identity())

            self.assertIsNotNone(rp)
            assert rp is not None
            self.assertEqual(rp.coverage.captured_supported_count, 1)
            self.assertLess(
                rp.coverage.captured_supported_count,
                rp.coverage.total_supported_count,
            )

    def test_budget_zero_disables_fresh_read_cap(self) -> None:
        # Mirror of the SettingsService B3: budget 0 = disabled, so even a
        # clock already sitting far past any window reads every field.
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            service = RestorePointService(
                store=RestorePointStore(tmp),
                settings_service=stub,  # type: ignore[arg-type]
                apply_coordinator=SettingsApplyCoordinator(stub, field_trailer_delay_s=0, step_size_trailer_delay_s=0),  # type: ignore[arg-type]
                app_version="2.0.0-test",
                clock=_exhausting_clock(),  # 10_000.0 from the first call
                batch_read_budget_s=0,
            )

            snapshot, read_success, read_errors = (
                service.read_current_state_with_provenance()
            )

            self.assertEqual(read_errors, {})
            self.assertEqual(snapshot.polling_rate, stub.polling_rate)
            self.assertEqual(snapshot.vibration, stub.vibration)
            self.assertEqual(snapshot.step_size, stub.step_size)
            self.assertEqual(read_success["button_bindings"], {ButtonSlot.A})
            self.assertEqual(read_success["lighting_zones"], {LightingZone.HOME})


class _ReadRecordingStub(_StubSettingsService):
    """Stub that records ``get_polling_rate`` calls into a shared event list.

    One recorded getter is enough to anchor the verify-read's position in the
    event sequence — ``_do_fresh_read`` always calls it first.
    """

    def __init__(self, events: list) -> None:
        super().__init__()
        self._events = events

    def get_polling_rate(self):
        self._events.append("read:polling_rate")
        return super().get_polling_rate()


class _RecordingCoordinator(SettingsApplyCoordinator):
    """Real coordinator that records ``apply_snapshot`` into the event list."""

    def __init__(self, stub, events: list) -> None:
        super().__init__(stub)  # type: ignore[arg-type]
        self._events = events

    def apply_snapshot(self, snapshot, **kwargs):
        self._events.append("apply")
        return super().apply_snapshot(snapshot, **kwargs)


class RestorePostApplySettleTests(unittest.TestCase):
    """restore() settles between the apply burst and the verify fresh-read.

    Mitigation for the transient first-read-after-burst HID timeout observed
    twice on hardware 2026-06-10: without a quiet interval the first verify
    read can time out and pollute the result with a spurious
    could-not-verify. The sleep seam is injectable (mirroring
    SettingsService) so these tests assert ordering without real delay.
    """

    def _make_settle_service(
        self, tmpdir: str, events: list, **service_kwargs
    ) -> RestorePointService:
        stub = _ReadRecordingStub(events)
        stub.polling_rate = PollingRate.HZ_1000
        id_counter = {"n": 0}

        def _next_id(_moment) -> str:
            n = id_counter["n"]
            id_counter["n"] += 1
            return f"rp_20260610_120000_{n:06x}"

        return RestorePointService(
            store=RestorePointStore(tmpdir),
            settings_service=stub,  # type: ignore[arg-type]
            apply_coordinator=_RecordingCoordinator(stub, events),
            app_version="2.0.0-test",
            app_build_commit="abc1234",
            clock=lambda: 1000.0,
            utc_now=lambda: datetime(2026, 6, 10, 12, 0, 0, tzinfo=timezone.utc),
            id_factory=_next_id,
            sleep=lambda seconds: events.append(("sleep", seconds)),
            **service_kwargs,
        )

    def test_restore_sleeps_default_settle_between_apply_and_verify_read(self) -> None:
        # R5a: the default settle (0.25 s) fires exactly once, strictly
        # between apply_snapshot and the verify-read getters. The leading
        # reads are the confirmation preview and before_restore capture.
        events: list = []
        with tempfile.TemporaryDirectory() as tmp:
            service = self._make_settle_service(tmp, events)
            rp = service.capture(_basic_trigger(), device_identity=_identity())
            assert rp is not None
            events.clear()
            _prepare_and_restore(service, rp.id)
        self.assertEqual(
            events,
            [
                "read:polling_rate",
                "read:polling_rate",
                "apply",
                ("sleep", 0.25),
                "read:polling_rate",
            ],
        )

    def test_restore_settle_zero_disables_sleep(self) -> None:
        # R5b: post_apply_read_settle_s=0 disables the settle entirely.
        events: list = []
        with tempfile.TemporaryDirectory() as tmp:
            service = self._make_settle_service(
                tmp, events, post_apply_read_settle_s=0
            )
            rp = service.capture(_basic_trigger(), device_identity=_identity())
            assert rp is not None
            events.clear()
            _prepare_and_restore(service, rp.id)
        self.assertEqual(
            events,
            [
                "read:polling_rate",
                "read:polling_rate",
                "apply",
                "read:polling_rate",
            ],
        )


# ---------------------------------------------------------------------------
# verify_applied_snapshot (module-level read-back comparison)
# ---------------------------------------------------------------------------


def _verify_snapshot(**overrides: Any) -> ControllerSnapshot:
    """An all-``None`` / all-empty snapshot for verify_applied_snapshot tests."""

    payload: dict[str, Any] = dict(
        polling_rate=None,
        vibration=None,
        deadzones=None,
        axis_inversion_left=None,
        axis_inversion_right=None,
        sensitivity_left=None,
        sensitivity_right=None,
        trigger_left=None,
        trigger_right=None,
        button_bindings={},
        lighting_zones={},
    )
    payload.update(overrides)
    return ControllerSnapshot(**payload)


def _successful_apply_result(*labels: str) -> ApplyResult:
    return ApplyResult(
        total_attempted=len(labels),
        succeeded=len(labels),
        attempted_labels=labels,
        succeeded_labels=labels,
    )


class StaticRestorePolicyDriftTests(unittest.TestCase):
    def test_every_static_writable_field_has_writer_label_mapping(self) -> None:
        snapshot = _verify_snapshot(
            button_bindings={
                ButtonSlot.A: ButtonMapping.controller_button(ControllerButtonTarget.B)
            },
            back_paddle_bindings={
                MacroSlot.M1: BackPaddleBinding(target=ControllerButtonTarget.A)
            },
            lighting_zones={
                LightingZone.HOME: LightingSettings(
                    True,
                    LightingMode.ALWAYS_ON,
                    200,
                    RgbColor(10, 20, 30),
                )
            },
        )
        static_fields = [
            (name, writable) for name, _category, writable in _SCALAR_FIELDS
        ] + [
            (name, writable)
            for name, _category, writable, _expected in _COLLECTION_FIELDS
        ]

        for name, writable in static_fields:
            with self.subTest(name=name):
                labels = apply_labels_for(name, snapshot)
                if writable:
                    self.assertTrue(labels)
                else:
                    self.assertEqual(labels, [])


_HOST_CURVE_A = (
    SensitivityAnchor(x=0, y=0),
    SensitivityAnchor(x=50, y=50),
    SensitivityAnchor(x=100, y=100),
)
_HOST_CURVE_B = (
    SensitivityAnchor(x=0, y=10),
    SensitivityAnchor(x=50, y=60),
    SensitivityAnchor(x=100, y=100),
)
_RIDER_CURVE_8 = tuple(
    SensitivityAnchor(x=x, y=y)
    for x, y in (
        (0, 5), (14, 20), (29, 35), (43, 50), (57, 65), (71, 80), (86, 90), (100, 100),
    )
)


class VerifyAppliedSnapshotTests(unittest.TestCase):
    """The read-back comparison Safe Import's "verified" claim rides on.

    Write ACKs alone must never produce "verified" (the in-burst firmware
    rejection family) — this helper walks exactly the applied fields,
    dispatches 8-point riders like the apply coordinator, and refuses to
    call write-only surfaces verified.
    """

    def test_all_match_returns_empty_lists(self) -> None:
        kwargs = dict(
            polling_rate=PollingRate.HZ_2000,
            deadzones=StickDeadzones(5, 5, 95, 95),
            button_bindings={ButtonSlot.A: ButtonMapping(0, 0, 0)},
        )
        self.assertEqual(
            verify_applied_snapshot(_verify_snapshot(**kwargs), _verify_snapshot(**kwargs)),
            ([], []),
        )

    def test_scalar_mismatch_is_named(self) -> None:
        applied = _verify_snapshot(deadzones=StickDeadzones(5, 5, 95, 95))
        readback = _verify_snapshot(deadzones=StickDeadzones(9, 9, 90, 90))
        self.assertEqual(
            verify_applied_snapshot(applied, readback), (["deadzones"], [])
        )

    def test_readback_none_scalar_is_unverifiable_not_mismatched(self) -> None:
        applied = _verify_snapshot(polling_rate=PollingRate.HZ_2000)
        self.assertEqual(
            verify_applied_snapshot(applied, _verify_snapshot()),
            ([], ["polling_rate"]),
        )

    def test_rider_present_skips_host_compare(self) -> None:
        # The stick was written via cat 0x86, so the rider is what gets
        # compared; the intentionally-different 3-point host values must NOT
        # surface as a mismatch.
        applied = _verify_snapshot(
            sensitivity_left=_HOST_CURVE_A,
            sensitivity_left_8point=_RIDER_CURVE_8,
        )
        readback = _verify_snapshot(
            sensitivity_left=_HOST_CURVE_B,
            sensitivity_left_8point=_RIDER_CURVE_8,
        )
        self.assertEqual(verify_applied_snapshot(applied, readback), ([], []))

    def test_rider_readback_none_is_unverifiable_under_rider_name(self) -> None:
        applied = _verify_snapshot(
            sensitivity_left=_HOST_CURVE_A,
            sensitivity_left_8point=_RIDER_CURVE_8,
        )
        readback = _verify_snapshot(sensitivity_left=_HOST_CURVE_A)
        self.assertEqual(
            verify_applied_snapshot(applied, readback),
            ([], ["sensitivity_left_8point"]),
        )

    def test_host_without_rider_still_compared(self) -> None:
        # No rider applied for the stick -> the plain 3-point compare runs.
        applied = _verify_snapshot(sensitivity_left=_HOST_CURVE_A)
        readback = _verify_snapshot(sensitivity_left=_HOST_CURVE_B)
        self.assertEqual(
            verify_applied_snapshot(applied, readback), (["sensitivity_left"], [])
        )

    def test_an_extra_button_is_compared_like_the_others(self) -> None:
        a, b = (
            _verify_snapshot(back_paddle_bindings={MacroSlot.M1: BackPaddleBinding(target)})
            for target in (ControllerButtonTarget.A, ControllerButtonTarget.B)
        )
        name = ["back_paddle_bindings[M1]"]
        self.assertEqual(verify_applied_snapshot(a, a), ([], []))
        self.assertEqual(verify_applied_snapshot(a, b), (name, []))
        self.assertEqual(verify_applied_snapshot(a, _verify_snapshot()), ([], name))

    def test_readable_collection_missing_key_is_unverifiable(self) -> None:
        # The getters give None when a read failed, so a slot that's missing
        # says nothing about what the controller has. One that differs does.
        plain = ButtonMapping(0, 0, 0)
        applied = _verify_snapshot(button_bindings={ButtonSlot.A: plain, ButtonSlot.B: plain})
        for read, expected in (
            ({}, ([], ["button_bindings[A]", "button_bindings[B]"])),
            ({ButtonSlot.B: plain}, ([], ["button_bindings[A]"])),
            (
                {ButtonSlot.B: ButtonMapping(1, 0, 1)},
                (["button_bindings[B]"], ["button_bindings[A]"]),
            ),
        ):
            self.assertEqual(
                verify_applied_snapshot(applied, _verify_snapshot(button_bindings=read)), expected
            )

    def test_a_light_missing_from_the_readback_is_unverifiable(self) -> None:
        home, other = list(LightingZone)[:2]
        sent = LightingSettings(
            light_on=True,
            mode=LightingMode.ALWAYS_ON,
            brightness_byte=100,
            color=RgbColor(1, 2, 3),
        )
        applied = _verify_snapshot(lighting_zones={home: sent, other: sent})
        names = {zone: f"lighting_zones[{zone.name}]" for zone in (home, other)}
        for read, expected in (
            ({}, ([], [names[home], names[other]])),
            ({other: sent}, ([], [names[home]])),
            ({other: replace(sent, light_on=False)}, ([names[other]], [names[home]])),
        ):
            self.assertEqual(
                verify_applied_snapshot(applied, _verify_snapshot(lighting_zones=read)), expected
            )

    def test_readable_collection_value_differs_is_mismatched(self) -> None:
        applied = _verify_snapshot(
            button_bindings={ButtonSlot.A: ButtonMapping(0, 0, 0)}
        )
        readback = _verify_snapshot(
            button_bindings={ButtonSlot.A: ButtonMapping(1, 0, 0)}
        )
        self.assertEqual(
            verify_applied_snapshot(applied, readback),
            (["button_bindings[A]"], []),
        )

    def test_motion_settings_never_compared(self) -> None:
        # motion_settings has no write path: applied carries it for record,
        # the read-back lacking it must not count as unverifiable.
        applied = _verify_snapshot(
            motion_settings=MotionSettings(
                MotionMappingTarget.LEFT_JOYSTICK,
                0x06,
                MotionMappingMode.CONTINUOUS,
                50,
            )
        )
        self.assertEqual(
            verify_applied_snapshot(applied, _verify_snapshot()), ([], [])
        )

    def test_none_applied_fields_are_not_walked(self) -> None:
        # Nothing applied -> nothing to verify, regardless of read-back state.
        readback = _verify_snapshot(polling_rate=PollingRate.HZ_2000)
        self.assertEqual(
            verify_applied_snapshot(_verify_snapshot(), readback), ([], [])
        )


class PartialCaptureCollectionVerifyTests(unittest.TestCase):
    """Restore verify compares collection fields per APPLIED
    entry (the verify_applied_snapshot core), not by whole-dict equality.

    A restore point whose capture recorded only some button bindings (per-
    slot read failures, or the batch read budget expiring mid-loop) applies
    those N entries and then reads back the device's FULL slot set — under
    whole-dict equality that reported "read-back value differs from
    expected" even when every applied entry took perfectly.
    """

    _BIND_A = ButtonMapping.controller_button(ControllerButtonTarget.B)
    _BIND_B = ButtonMapping.controller_button(ControllerButtonTarget.A)

    def test_matching_readback_without_writer_receipt_fails_closed(self) -> None:
        expected = _verify_snapshot(polling_rate=PollingRate.HZ_1000)
        outcomes = _build_field_outcomes(
            ["polling_rate"],
            expected,
            expected,
            ApplyResult(total_attempted=1, succeeded=1),
            {},
        )

        self.assertFalse(outcomes[0].write_succeeded)
        self.assertIsNotNone(outcomes[0].write_error)

    def test_matching_unsupported_field_without_writer_fails_closed(self) -> None:
        expected = _verify_snapshot(
            motion_settings=MotionSettings(
                MotionMappingTarget.LEFT_JOYSTICK,
                0x06,
                MotionMappingMode.INSTANT,
                42,
            )
        )
        outcomes = _build_field_outcomes(
            ["motion_settings"],
            expected,
            expected,
            ApplyResult(),
            {},
        )

        self.assertFalse(outcomes[0].write_succeeded)
        self.assertIsNotNone(outcomes[0].write_error)

    def _full_readback(self) -> dict:
        # The two applied entries, correct, among a wider device-enumerated set.
        return {
            ButtonSlot.A: self._BIND_A,
            ButtonSlot.B: self._BIND_B,
            ButtonSlot.X: ButtonMapping.controller_button(ControllerButtonTarget.Y),
            ButtonSlot.Y: ButtonMapping.controller_button(ControllerButtonTarget.X),
        }

    def test_restore_of_partial_binding_capture_verifies_matched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub = _full_populated_stub()
            stub.button_bindings = {
                ButtonSlot.A: self._BIND_A,
                ButtonSlot.B: self._BIND_B,
            }
            service, _stub, _store = _make_service(tmpdir=tmp, settings_stub=stub)
            captured = service.capture(_basic_trigger(), device_identity=_identity())
            assert captured is not None
            self.assertEqual(
                captured.coverage.fields["button_bindings"].state,
                CoverageState.PARTIAL,
            )

            # Post-capture the device answers for MORE slots than the capture
            # recorded (the stub's setters don't mutate stub state, so this
            # is also the post-restore readback).
            stub.button_bindings = self._full_readback()
            result = _prepare_and_restore(service, captured.id)

            outcome = next(
                f for f in result.fields if f.field_name == "button_bindings"
            )
            self.assertIs(outcome.verify_matched, True)
            self.assertIsNone(outcome.verify_note)
            self.assertEqual(result.mismatched, 0)
            self.assertEqual(result.label, RestoreResultLabel.VERIFIED)

    def test_field_outcomes_render_only_differing_entries(self) -> None:
        applied = _verify_snapshot(
            button_bindings={ButtonSlot.A: self._BIND_A, ButtonSlot.B: self._BIND_B}
        )
        readback_entries = self._full_readback()
        readback_entries[ButtonSlot.B] = ButtonMapping.controller_button(
            ControllerButtonTarget.X
        )
        readback = _verify_snapshot(button_bindings=readback_entries)

        outcomes = _build_field_outcomes(
            ["button_bindings"],
            applied,
            readback,
            _successful_apply_result("binding_A", "binding_B"),
            {},
        )

        outcome = outcomes[0]
        self.assertIs(outcome.verify_matched, False)
        self.assertEqual(
            outcome.verify_note, "read-back value differs from expected"
        )
        # Only the differing entry is rendered — not slot A, not the
        # readback-only extras.
        self.assertTrue(outcome.expected_value.startswith("B="))
        self.assertTrue(outcome.observed_value.startswith("B="))
        self.assertNotIn("A=", outcome.expected_value)
        self.assertNotIn("X=", outcome.expected_value)
        self.assertNotIn("A=", outcome.observed_value)
        self.assertNotIn("X=", outcome.observed_value)

    def test_field_outcomes_applied_entry_absent_from_readback_is_not_a_mismatch(self) -> None:
        applied = _verify_snapshot(
            button_bindings={ButtonSlot.A: self._BIND_A, ButtonSlot.B: self._BIND_B}
        )
        readback_entries = self._full_readback()
        del readback_entries[ButtonSlot.B]  # readable collection, B missing
        readback = _verify_snapshot(button_bindings=readback_entries)

        outcomes = _build_field_outcomes(
            ["button_bindings"],
            applied,
            readback,
            _successful_apply_result("binding_A", "binding_B"),
            {},
        )

        outcome = outcomes[0]
        self.assertIsNone(outcome.verify_matched)
        self.assertEqual(outcome.verify_note, "read-back did not return a value")
        self.assertIsNone(outcome.observed_value)

    def test_field_outcomes_compare_extra_buttons(self) -> None:
        a, b = (
            _verify_snapshot(back_paddle_bindings={MacroSlot.M1: BackPaddleBinding(target)})
            for target in (ControllerButtonTarget.A, ControllerButtonTarget.B)
        )
        for readback, matched in ((a, True), (b, False), (_verify_snapshot(), None)):
            [outcome] = _build_field_outcomes(
                ["back_paddle_bindings"], a, readback,
                _successful_apply_result("back_paddle_M1"), {},
            )
            self.assertIs(outcome.verify_matched, matched)

    def test_field_outcomes_empty_readable_readback_keeps_read_error_note(self) -> None:
        # A READABLE collection whose readback is entirely empty is a failed
        # verify-read, not a mismatch — and it surfaces the read_errors text.
        applied = _verify_snapshot(
            button_bindings={ButtonSlot.A: self._BIND_A}
        )
        readback = _verify_snapshot()

        outcomes = _build_field_outcomes(
            ["button_bindings"],
            applied,
            readback,
            _successful_apply_result("binding_A"),
            {"button_bindings": "TimeoutError: HID read timed out after 967ms"},
        )

        outcome = outcomes[0]
        self.assertIsNone(outcome.verify_matched)
        self.assertEqual(
            outcome.verify_note,
            "verify-read failed: TimeoutError: HID read timed out after 967ms",
        )

    def test_field_outcomes_readable_mismatch_wins_over_sibling_read_error(self) -> None:
        # ★ Honesty regression guard (2026-07-14 merge fix). A
        # collection is read per entry, so one slot's getter can raise mid-sweep
        # while its siblings read back fine — leaving read_errors[collection] set
        # AND a non-empty read-back. A sibling that DID read back and genuinely
        # differs is a KNOWN firmware mismatch and must be surfaced; it must
        # never be masked behind the errored slot's "could not verify". Before
        # the fix, any read_errors[collection] collapsed the whole field to
        # could_not_verify, hiding the known-bad — the exact "mask a known-bad
        # behind an unknown" the project's honesty doctrine forbids.
        applied = _verify_snapshot(
            button_bindings={ButtonSlot.A: self._BIND_A, ButtonSlot.B: self._BIND_B}
        )
        readback_entries = self._full_readback()
        # A reads back and matches; B reads back but genuinely differs.
        readback_entries[ButtonSlot.B] = ButtonMapping.controller_button(
            ControllerButtonTarget.X
        )
        readback = _verify_snapshot(button_bindings=readback_entries)

        outcomes = _build_field_outcomes(
            ["button_bindings"],
            applied,
            readback,
            _successful_apply_result("binding_A", "binding_B"),
            # A different slot's getter raised: the whole-collection read error
            # is recorded, but B's mismatch is unambiguous and must still show.
            {"button_bindings": "TimeoutError: HID read timed out after 967ms"},
        )

        outcome = outcomes[0]
        self.assertIs(
            outcome.verify_matched,
            False,
            "a readable, genuinely-differing entry must surface as a mismatch, "
            "never be masked by a sibling entry's read error",
        )
        self.assertEqual(outcome.verify_note, "read-back value differs from expected")
        self.assertTrue(outcome.expected_value.startswith("B="))
        self.assertTrue(outcome.observed_value.startswith("B="))
        self.assertNotIn("A=", outcome.expected_value)


class RestorePostApplyPersistTests(unittest.TestCase):
    """A6/A7: a committed apply's result must survive a post-apply persist
    failure, and a restore with no captured safety snapshot must surface that
    condition (without aborting)."""

    def test_restore_returns_result_when_post_apply_persist_fails(self) -> None:
        # A6: an OSError from post-apply attempt bookkeeping must NOT propagate and
        # discard the RestoreResult (the device change already happened).
        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, store = _make_service(
                tmpdir=tmp, settings_stub=_full_populated_stub()
            )
            target = service.capture(_basic_trigger(), device_identity=_identity())
            self.assertIsNotNone(target)

            def failing_record(source, attempt):
                raise OSError("simulated disk-full on post-apply persist")

            store.record_restore_attempt = failing_record

            result = _prepare_and_restore(service, target.id)  # must not raise

            self.assertIsInstance(result, RestoreResult)
            self.assertIsNotNone(result.before_restore_point_id)

    def test_restore_with_no_safety_snapshot_warns_and_exposes_condition(self) -> None:
        # A7: when capture() returns None (flaky controller, no fresh read /
        # cached snapshot), restore() proceeds but must surface the "no rollback
        # point" condition: a pre-apply WARNING + before_restore_point_id None.
        with tempfile.TemporaryDirectory() as tmp:
            service, _stub, _store = _make_service(
                tmpdir=tmp, settings_stub=_full_populated_stub()
            )
            target = service.capture(_basic_trigger(), device_identity=_identity())
            self.assertIsNotNone(target)

            # Simulate the before-restore safety capture failing.
            service.capture = lambda *a, **k: None  # type: ignore[assignment]

            with self.assertLogs(
                "zd_app.services.restore_point_service", level="WARNING"
            ) as cm:
                result = _prepare_and_restore(service, target.id)

            self.assertIsInstance(result, RestoreResult)
            self.assertIsNone(result.before_restore_point_id)
            joined = "\n".join(cm.output).lower()
            self.assertIn("without a rollback point", joined)


if __name__ == "__main__":
    unittest.main()
