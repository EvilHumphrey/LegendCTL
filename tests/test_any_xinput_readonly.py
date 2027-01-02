"""Any gamepad can be looked at, but only a ZD Ultimate Legend is changed.

The pages that only read through Windows work with any of them. Nothing is sent to
another maker's, and the app says why. Apply itself is in test_apply_changes.py and
Retry in test_right_controller.py.
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from tests.r2_shell_test_helpers import empty_snapshot, make_shell
from tests.test_controller_profiles_app import _ProfilesInTheAppTestCase
from tests.test_restore_points_screen import _acknowledge_identity, _rp as _restore_point_fixture
from zd_app import i18n
from zd_app.models import DeviceState
from zd_app.services.device_service import (
    ZD_ULTIMATE_LEGEND_DEVICE_IDS,
    DeviceService,
    instance_id_is_allowlisted_zd,
)
from zd_app.storage.restore_point_models import (
    PreparedRestore,
    RestoreFieldOutcome,
    RestorePreview,
    RestoreResult,
    RestoreResultLabel,
)
from zd_app.ui.screens import restore_points as rp_screen


_ZD_INSTANCE_ID = "USB\\VID_413D&PID_2104\\ABC123"
_XBOX_INSTANCE_ID = "USB\\VID_045E&PID_028E\\XYZ789"
_RESTORE_POINT_ID = "rp_20260524_190355_000001"


def _prepared_restore() -> PreparedRestore:
    return PreparedRestore.from_restore_point(
        _restore_point_fixture(id=_RESTORE_POINT_ID),
        preview=RestorePreview(
            fields=(),
            fields_changing=0,
            fields_unchanged=0,
            fields_unreadable=0,
        ),
    )


def _shell_with_class(device_class: str, *, settings_service=None, **kw):
    """A real AppShell whose device state carries ``device_class``.

    ``make_shell`` builds the device_service as a MagicMock with a REAL
    ``DeviceState`` — so setting ``device_class`` flips the genuine
    ``write_supported`` / ``live_verify_supported`` properties the gates read.
    """

    shell = make_shell(settings_service=settings_service, **kw)
    shell.device_service.state.device_class = device_class
    shell.refresh_shell = lambda: None
    shell.refresh_current_screen = lambda: None
    shell.rebuild_current_screen = lambda: None
    return shell


# ---------------------------------------------------------------------------
# Detection: allowlist + capability classification
# ---------------------------------------------------------------------------


class DeviceClassificationAndCapabilityTests(unittest.TestCase):
    def _refresh(self, pnp_entries, xinput_slots) -> DeviceState:
        service = DeviceService(clock=lambda: 0.0)
        with patch.object(service, "_find_zd_entries", return_value=pnp_entries), patch(
            "zd_app.services.device_service.get_connected_controllers",
            return_value=xinput_slots,
        ), patch(
            "zd_app.services.device_service.describe_battery_level",
            return_value="Unknown",
        ):
            return service.refresh_state()

    def test_allowlist_matcher_accepts_zd_rejects_others(self) -> None:
        self.assertTrue(instance_id_is_allowlisted_zd(_ZD_INSTANCE_ID))
        self.assertTrue(instance_id_is_allowlisted_zd(_ZD_INSTANCE_ID.lower()))
        self.assertFalse(instance_id_is_allowlisted_zd(_XBOX_INSTANCE_ID))
        self.assertFalse(instance_id_is_allowlisted_zd("USB\\VID_413D&PID_9999\\X"))
        self.assertIn("vid_413d&pid_2104", ZD_ULTIMATE_LEGEND_DEVICE_IDS)

    def test_capability_map_per_device_class(self) -> None:
        cases = {
            "zd_ultimate_legend": (True, True),
            "generic_xinput": (False, True),
            "none": (False, False),
        }
        for cls, (write, live) in cases.items():
            with self.subTest(device_class=cls):
                state = DeviceState(device_class=cls)
                self.assertEqual(state.write_supported, write)
                self.assertEqual(state.live_verify_supported, live)

    def test_default_state_is_write_capable(self) -> None:
        # Preserves pre-widening behaviour: a freshly-constructed state (before
        # detection runs / in tests) defaults to the write-capable ZD class.
        self.assertEqual(DeviceState().device_class, "zd_ultimate_legend")
        self.assertTrue(DeviceState().write_supported)

    def test_zd_device_classified_full(self) -> None:
        state = self._refresh([{"instance_id": _ZD_INSTANCE_ID}], [0])
        self.assertEqual(state.device_class, "zd_ultimate_legend")
        self.assertTrue(state.write_supported)
        self.assertTrue(state.live_verify_supported)
        self.assertEqual(state.product_name, "ZD Ultimate Legend")
        self.assertEqual(state.connection_state, "connected")

    def test_generic_xinput_classified_read_only(self) -> None:
        # No allowlisted ZD presence entry, but an XInput pad is present.
        state = self._refresh([], [0])
        self.assertEqual(state.device_class, "generic_xinput")
        self.assertFalse(state.write_supported)
        self.assertTrue(state.live_verify_supported)
        self.assertEqual(state.product_name, "Xbox-compatible controller")
        self.assertEqual(state.connection_state, "connected")

    def test_no_controller_classified_none(self) -> None:
        state = self._refresh([], [])
        self.assertEqual(state.device_class, "none")
        self.assertFalse(state.write_supported)
        self.assertFalse(state.live_verify_supported)
        self.assertEqual(state.connection_state, "no_device")


# ---------------------------------------------------------------------------
# No write path fires for a non-allowlisted device
# ---------------------------------------------------------------------------


class WriteGateRefusesOnNonZdTests(unittest.TestCase):
    def setUp(self) -> None:
        i18n._loaded.clear()
        i18n._reverse_en.clear()
        i18n.set_locale("en")

    def test_hid_available_or_refuse_false_on_generic_xinput(self) -> None:
        shell = _shell_with_class("generic_xinput")
        self.assertFalse(shell._hid_available_or_refuse())

    def test_hid_available_or_refuse_false_on_no_device(self) -> None:
        shell = _shell_with_class("none")
        self.assertFalse(shell._hid_available_or_refuse())

    def test_safe_import_apply_refuses_whole_action_on_generic_xinput(self) -> None:
        # Safe Import's "Save + Apply" is a named profile-write surface: it must
        # refuse as a whole on a non-ZD pad — nothing saved, nothing applied.
        service = MagicMock()
        shell = _shell_with_class("generic_xinput", settings_service=service)
        shell._apply_snapshot_to_controller = MagicMock()
        shell._safe_import_result = SimpleNamespace(
            profile=SimpleNamespace(snapshot=SimpleNamespace()),
            generated_name="Imported Profile",
            audit=SimpleNamespace(),
            categories={},
        )
        shell._safe_import_selected = set()
        with patch("zd_app.ui.app_shell.dpg.does_item_exist", return_value=False), patch(
            "zd_app.ui.app_shell.dpg.get_value"
        ) as get_value:
            shell.safe_import_apply(apply_to_controller=True)
        get_value.assert_not_called()
        shell.wrapper_profile_store.save_new.assert_not_called()
        shell._apply_snapshot_to_controller.assert_not_called()
        self.assertEqual(service.method_calls, [])

    def test_the_refusal_says_it_is_another_controller(self) -> None:
        shell = _shell_with_class("generic_xinput")
        shell._dpg_context_ready = True
        with patch("zd_app.ui.app_shell.frame.refresh_bar") as shown:
            self.assertFalse(shell._hid_available_or_refuse())
        shown.assert_called_once_with(shell)
        said = shell.note()[0]
        self.assertIn(i18n.t("apply.device_unverified"), said)
        self.assertNotIn(i18n.t("apply.busy"), said)


# ---------------------------------------------------------------------------
# A ZD device keeps full functionality
# ---------------------------------------------------------------------------


class WriteGateAllowsOnZdTests(unittest.TestCase):
    def setUp(self) -> None:
        i18n._loaded.clear()
        i18n._reverse_en.clear()
        i18n.set_locale("en")

    def test_hid_available_or_refuse_true_on_zd(self) -> None:
        shell = _shell_with_class("zd_ultimate_legend")
        self.assertTrue(shell._hid_available_or_refuse())

    def test_zd_still_busy_gates(self) -> None:
        # The device gate is additive: a ZD that is mid-job still refuses (busy),
        # so the existing busy contract is untouched.
        shell = _shell_with_class("zd_ultimate_legend")
        shell._hid_job_in_flight = True
        self.assertFalse(shell._hid_available_or_refuse())


# ---------------------------------------------------------------------------
# Restore Points: the restore (a write burst) is gated too
# ---------------------------------------------------------------------------


class RestoreExecutionGateTests(unittest.TestCase):
    def setUp(self) -> None:
        i18n._loaded.clear()
        i18n._reverse_en.clear()
        i18n.set_locale("en")

    def _shell(self, device_class: str):
        prepared = _prepared_restore()
        rp_service = MagicMock()
        rp_service.restore.return_value = RestoreResult(
            label=RestoreResultLabel.VERIFIED,
            attempted=1, wrote_succeeded=1, write_failed=0,
            verified_matched=1, could_not_verify=0, mismatched=0,
            fields=(RestoreFieldOutcome("step_size", True, None, True),),
            before_restore_point_id=None,
            completed_at="2026-10-17T00:00:00Z",
            readback_snapshot=empty_snapshot(step_size=prepared.materialize().snapshot.step_size),
        )
        shell = _shell_with_class(
            device_class,
            settings_service=MagicMock(),
            restore_point_service=rp_service,
        )
        shell.rebuild_current_screen = MagicMock()
        shell.restore_points_screen_state = rp_screen.RestorePointsScreenState(
            view=rp_screen.VIEW_IN_PROGRESS,
            selected_rp_id=prepared.restore_point_id,
            prepared_restore=prepared,
        )
        _acknowledge_identity(shell)
        return shell, rp_service, prepared

    def test_restore_refused_on_generic_xinput(self) -> None:
        shell, rp_service, prepared = self._shell("generic_xinput")
        rp_screen._execute_restore(shell)
        rp_service.restore.assert_not_called()
        state = shell.restore_points_screen_state
        self.assertEqual(state.view, rp_screen.VIEW_CONFIRM)
        self.assertEqual(state.status_text, i18n.t("apply.device_unverified"))
        self.assertEqual(state.status_kind, "warn")
        self.assertIs(state.prepared_restore, prepared)

    def test_restore_executes_on_zd(self) -> None:
        shell, rp_service, prepared = self._shell("zd_ultimate_legend")
        # The faithful readback now hydrates the shell; keep this gate-only
        # test independent of a native DPG context or real widgets.
        with patch("zd_app.ui.app_shell.dpg.does_item_exist", return_value=False):
            rp_screen._execute_restore(shell)
        rp_service.restore.assert_called_once_with(
            prepared,
            acknowledge_identity_unknown=True,
            presence_guard=unittest.mock.ANY,
        )
        self.assertEqual(shell.restore_points_screen_state.view, rp_screen.VIEW_RESULT)


class PagesWithAnotherControllerTests(_ProfilesInTheAppTestCase):
    def test_a_page_says_why_it_has_no_settings(self) -> None:
        self.shell.device_service.state.device_class = "generic_xinput"
        self.assertFalse(self.shell.has_controller)
        self.open_page("sticks")
        texts = self.texts()
        self.assertIn(i18n.t("page.state.other"), texts)
        self.assertIn(i18n.t("apply.device_unverified"), texts)
        # There's nothing to read from it either.
        self.assertFalse(self.shell.why_nothing()[2])


if __name__ == "__main__":
    unittest.main()
