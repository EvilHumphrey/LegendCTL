"""Regression test for the Health Report polling-rate wiring.

The bug fixed here: ``_build_default_health_report_service`` previously read
``rate.value`` (the selector byte 1..6) into ``DeviceContext.configured_polling_hz``,
which then leaked into the preface tile, Markdown device table, JSON export, and
the cadence ``expected_interval_ms = 1000 / configured_polling_hz`` calculation.
The fix routes ``PollingRate`` through ``POLLING_RATE_HZ`` so the field really
carries Hz.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from zd_app.services.health_report import DeviceContext
from zd_app.services.settings_service import (
    POLLING_RATE_HZ,
    PollingRate,
    empty_controller_snapshot,
)
from zd_app.services.xinput_poll_service import XInputPollService
from zd_app.storage.last_applied_store import LastAppliedRecord, LastAppliedStore
from zd_app.ui.app_shell import (
    _build_default_health_report_service,
    _build_default_quick_check_service,
)


class _FakeDeviceService:
    def __init__(
        self,
        product_name: str | None = "ZD Ultimate Legend",
        stable_identifier: str | None = "HID\\VID_413D&PID_2104\\UNIT_A",
    ) -> None:
        self.state = SimpleNamespace(
            product_name=product_name,
            stable_identifier=stable_identifier,
        )


class _FakeProfileStore:
    def __init__(self, profiles=None) -> None:
        self._profiles = list(profiles or [])

    def list_profiles(self):
        return (list(self._profiles), None)


def _device_context_from_rate(rate: PollingRate | None) -> DeviceContext:
    settings_service = MagicMock()
    settings_service.get_polling_rate.return_value = rate

    service = _build_default_health_report_service(
        settings_service=settings_service,
        device_service=_FakeDeviceService(),
        wrapper_profile_store=_FakeProfileStore(),
    )
    return service._device_context_provider()


class HealthReportPollingRateWiringTests(unittest.TestCase):
    def test_every_polling_rate_member_lands_as_integer_hz(self) -> None:
        for rate, expected_hz in POLLING_RATE_HZ.items():
            with self.subTest(rate=rate):
                ctx = _device_context_from_rate(rate)
                self.assertEqual(ctx.configured_polling_hz, expected_hz)
                self.assertNotEqual(
                    ctx.configured_polling_hz,
                    rate.value,
                    f"selector byte {rate.value} leaked into Hz field for {rate}",
                )

    def test_8000hz_specifically_is_8000_not_6(self) -> None:
        ctx = _device_context_from_rate(PollingRate.HZ_8000)

        self.assertEqual(ctx.configured_polling_hz, 8000)

    def test_none_polling_rate_yields_none_hz(self) -> None:
        ctx = _device_context_from_rate(None)

        self.assertIsNone(ctx.configured_polling_hz)

    def test_settings_service_lookup_raises_yields_none_no_crash(self) -> None:
        settings_service = MagicMock()
        settings_service.get_polling_rate.side_effect = RuntimeError("device fault")

        service = _build_default_health_report_service(
            settings_service=settings_service,
            device_service=_FakeDeviceService(),
            wrapper_profile_store=_FakeProfileStore(),
        )
        ctx = service._device_context_provider()

        self.assertIsNone(ctx.configured_polling_hz)

    def test_settings_service_absent_yields_none_hz(self) -> None:
        service = _build_default_health_report_service(
            settings_service=None,
            device_service=_FakeDeviceService(),
            wrapper_profile_store=_FakeProfileStore(),
        )
        ctx = service._device_context_provider()

        self.assertIsNone(ctx.configured_polling_hz)


class HealthReportProfileAttributionTests(unittest.TestCase):
    """Health Report must report the last-applied profile for this controller,
    never an unapplied locally-edited draft from WrapperProfileStore.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.last_applied_store = LastAppliedStore(base_dir=Path(self._tmp.name))

    def test_unapplied_draft_in_wrapper_store_is_not_reported_active(self) -> None:
        draft_store = _FakeProfileStore(
            profiles=[SimpleNamespace(name="Locally Edited Draft")]
        )
        service = _build_default_health_report_service(
            settings_service=None,
            device_service=_FakeDeviceService(),
            wrapper_profile_store=draft_store,
            last_applied_store=self.last_applied_store,
        )

        ctx = service._device_context_provider()

        self.assertIsNone(ctx.profile_name)

    def test_profile_with_buttons_left_alone_is_not_named(self) -> None:
        self.test_profile_with_failed_writes_is_not_named(failed_fields=(), kept_bindings=("A",))

    def test_profile_with_failed_writes_is_not_named(
        self, failed_fields=("vibration",), kept_bindings=()
    ) -> None:
        stable_id = "HID\\VID_413D&PID_2104\\UNIT_A"
        self.last_applied_store.save_for_controller(
            LastAppliedRecord(
                profile_name="Never Landed",
                applied_at="2026-12-15T00:00:00Z",
                include_device=True,
                failed_fields=failed_fields,
                kept_bindings=kept_bindings,
                snapshot=empty_controller_snapshot(),
            ),
            stable_id,
        )
        service = _build_default_health_report_service(
            settings_service=None,
            device_service=_FakeDeviceService(stable_identifier=stable_id),
            wrapper_profile_store=_FakeProfileStore(profiles=[]),
            last_applied_store=self.last_applied_store,
        )
        self.assertIsNone(service._device_context_provider().profile_name)

    def test_last_applied_profile_wins_over_newer_local_draft(self) -> None:
        stable_id = "HID\\VID_413D&PID_2104\\UNIT_A"
        self.last_applied_store.save_for_controller(
            LastAppliedRecord(
                profile_name="Tournament Applied",
                applied_at="2026-12-15T00:00:00Z",
                include_device=True,
                failed_fields=(),
                snapshot=empty_controller_snapshot(),
            ),
            stable_id,
        )
        draft_store = _FakeProfileStore(
            profiles=[
                SimpleNamespace(name="Newer Unapplied Draft"),
                SimpleNamespace(name="Tournament Applied"),
            ]
        )
        service = _build_default_health_report_service(
            settings_service=None,
            device_service=_FakeDeviceService(stable_identifier=stable_id),
            wrapper_profile_store=draft_store,
            last_applied_store=self.last_applied_store,
        )

        ctx = service._device_context_provider()

        self.assertEqual(ctx.profile_name, "Tournament Applied")

    def test_different_controller_suppresses_last_applied_profile(self) -> None:
        self.last_applied_store.save_for_controller(
            LastAppliedRecord(
                profile_name="Unit A Profile",
                applied_at="2026-12-15T00:00:00Z",
                include_device=True,
                failed_fields=(),
                snapshot=empty_controller_snapshot(),
            ),
            "HID\\VID_413D&PID_2104\\UNIT_A",
        )
        service = _build_default_health_report_service(
            settings_service=None,
            device_service=_FakeDeviceService(
                stable_identifier="HID\\VID_413D&PID_2104\\UNIT_B"
            ),
            wrapper_profile_store=_FakeProfileStore(
                profiles=[SimpleNamespace(name="Unit A Profile")]
            ),
            last_applied_store=self.last_applied_store,
        )

        ctx = service._device_context_provider()

        self.assertIsNone(ctx.profile_name)

    def test_missing_last_applied_store_reports_none(self) -> None:
        service = _build_default_health_report_service(
            settings_service=None,
            device_service=_FakeDeviceService(),
            wrapper_profile_store=_FakeProfileStore(
                profiles=[SimpleNamespace(name="Only Local Draft")]
            ),
            last_applied_store=None,
        )

        ctx = service._device_context_provider()

        self.assertIsNone(ctx.profile_name)


class GuidedChecksSharedPlayerIndexTests(unittest.TestCase):
    """Health Check and Readiness Check honor the shared XInput player target."""

    @staticmethod
    def _make_stub_dll():
        polled_slots: list[int] = []

        class _FakeDLL:
            def XInputGetState(self, user_index, state_ref):
                polled_slots.append(user_index)
                state = state_ref._obj
                state.dwPacketNumber = 42 + user_index
                state.Gamepad.sThumbLX = 32767 if user_index == 1 else 0
                state.Gamepad.sThumbLY = 0
                state.Gamepad.sThumbRX = 0
                state.Gamepad.sThumbRY = 0
                state.Gamepad.bLeftTrigger = 0
                state.Gamepad.bRightTrigger = 0
                state.Gamepad.wButtons = 0
                return 0

        return _FakeDLL(), polled_slots

    def test_health_and_readiness_builders_respect_player_2_selection(self) -> None:
        dll, polled_slots = self._make_stub_dll()
        poll_service = XInputPollService(dll_loader=lambda: dll)
        poll_service.select_slot(1)  # Player 2

        with patch(
            "zd_app.services.health_report.sample_capture._load_dll",
            return_value=dll,
        ):
            health_svc = _build_default_health_report_service(
                settings_service=None,
                device_service=_FakeDeviceService(),
                wrapper_profile_store=_FakeProfileStore(),
                xinput_user_index_provider=lambda: poll_service.active_slot,
            )
            quick_svc = _build_default_quick_check_service(
                settings_service=None,
                device_service=_FakeDeviceService(),
                xinput_user_index_provider=lambda: poll_service.active_slot,
            )

        health_sample = health_svc._sample_provider()
        quick_sample = quick_svc._sample_provider()

        self.assertEqual(polled_slots, [1, 1])
        self.assertEqual(health_sample.left_stick_x, 100)
        self.assertEqual(quick_sample.left_stick_x, 100)


if __name__ == "__main__":
    unittest.main()
