"""When the shell saves a restore point, and what it does if that fails.

Uses a stand-in for the restore point service that only notes each call. Those
made before Apply are in test_apply_changes.py.
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

import dearpygui.dearpygui as dpg

from tests.r2_shell_test_helpers import covering_snapshot, empty_snapshot, make_shell
from zd_app.services._log_entry import ComposedLogEntry, render_log_message
from zd_app.storage.restore_point_models import RestorePointTrigger
from zd_app.ui import app_shell as app_shell_module


class _RecordingService:
    """Records every :meth:`capture` call without doing any IO."""

    def __init__(self) -> None:
        self.captures: list[tuple[str, str | None, str | None]] = []
        self._counter = 0
        # Screen path may also call list_with_skipped via the shell at some
        # point — keep it accessible even though hook tests don't use it.
        self.list_with_skipped = MagicMock(return_value=([], []))

    def capture(
        self,
        trigger: RestorePointTrigger,
        *,
        title: str | None = None,
        device_identity=None,
        presence_guard=None,
        reuse_identical=False,
    ):
        self._counter += 1
        rp_id = f"rp_recorded_{self._counter}"
        self.captures.append((trigger.type, title, rp_id))
        return SimpleNamespace(
            id=rp_id,
            title=title or f"{trigger.source_label} — recorded",
            trigger=trigger,
            snapshot=covering_snapshot(),
        )

    def restore(self, *args, **kwargs):
        raise AssertionError("restore() unexpected in hook tests")


def _make_shell_with_recording_rp_service():
    """Build a shell whose ``restore_point_service`` is a recording stub."""

    rp_service = _RecordingService()
    shell = make_shell(settings_service=MagicMock(), restore_point_service=rp_service)
    return shell, rp_service


def _trigger_types(service: _RecordingService) -> list[str]:
    return [trigger for trigger, _, _ in service.captures]


# ---------------------------------------------------------------------------
# before_safe_import_apply
# ---------------------------------------------------------------------------


class SafeImportHookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.shell, self.service = _make_shell_with_recording_rp_service()

    def test_safe_import_path_fires_before_safe_import_apply(self) -> None:
        result = self.shell._create_safe_import_restore_point(empty_snapshot())
        self.assertEqual(_trigger_types(self.service), ["before_safe_import_apply"])
        self.assertIsNotNone(result)

    def test_safe_import_path_returns_none_when_service_missing(self) -> None:
        self.shell.restore_point_service = None
        result = self.shell._create_safe_import_restore_point(empty_snapshot())
        self.assertIsNone(result)

    def test_safe_import_path_no_longer_writes_to_wrapper_profile_store(self) -> None:
        # The old bridge persisted via wrapper_profile_store.save(); the new
        # path goes through RestorePointService.capture(). Verify the bridge
        # is gone — the wrapper-profile store must not receive a save call
        # from this path even when a restore point is created.
        self.shell.wrapper_profile_store.save.reset_mock()
        self.shell._create_safe_import_restore_point(empty_snapshot())
        self.shell.wrapper_profile_store.save.assert_not_called()


# ---------------------------------------------------------------------------
# Going on without one
# ---------------------------------------------------------------------------


class WithoutOneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.shell, _ = _make_shell_with_recording_rp_service()

    def test_cancel_and_close_are_logged_and_send_nothing(self) -> None:
        dpg.create_context()
        self.addCleanup(dpg.destroy_context)
        self.shell._dpg_context_ready = True
        modal = app_shell_module.APPLY_NO_RESTORE_POINT_MODAL
        for how in ("cancel", "close"):
            with self.subTest(how):
                self.shell.device_service.log_i18n_event.reset_mock()
                send = MagicMock()
                self.shell._open_no_restore_point_confirm(on_continue=send)
                if how == "cancel":
                    dpg.get_item_callback(
                        app_shell_module.APPLY_NO_RESTORE_POINT_CANCEL_BUTTON
                    )()
                else:
                    dpg.get_item_configuration(modal)["on_close"]()
                send.assert_not_called()
                self.assertFalse(dpg.does_item_exist(modal))
                self.shell.device_service.log_i18n_event.assert_called_once_with("actions.cancel")

    def test_disclosed_result_appends_note_and_emits_activity_event(self) -> None:
        self.shell._update_apply_status = MagicMock()

        self.shell._record_settings_apply_result(
            True,
            "Applied setting.",
            no_restore_point=True,
        )

        recorded = self.shell.device_service.record_apply_result.call_args.args[1]
        self.assertIsInstance(recorded, ComposedLogEntry)
        self.assertIn(
            "Note: there is no complete restore point from before this apply.",
            render_log_message(recorded),
        )
        self.shell.device_service.log_i18n_event.assert_not_called()


# ---------------------------------------------------------------------------
# first_readable_connect
# ---------------------------------------------------------------------------


class FirstReadableConnectHookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.shell, self.service = _make_shell_with_recording_rp_service()

    def test_it_is_saved_once(self) -> None:
        self.assertIsNotNone(self.shell._capture_first_readable_connect())
        # No identity means there's no card to show again.
        self.assertIsNone(self.shell._capture_first_readable_connect())
        self.assertEqual(_trigger_types(self.service), ["first_readable_connect"])

    def test_another_controller_and_another_profile_get_their_own(self) -> None:
        self.shell._capture_first_readable_connect()
        self.shell.device_service.state.product_name = "Other Controller"
        self.assertIsNotNone(self.shell._capture_first_readable_connect())
        self.shell.settings_service.profile = 1
        self.assertIsNotNone(self.shell._capture_first_readable_connect())
        self.assertEqual(_trigger_types(self.service), ["first_readable_connect"] * 3)


# ---------------------------------------------------------------------------
# Manual button (RPU5)
# ---------------------------------------------------------------------------


class ManualButtonHookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.shell, self.service = _make_shell_with_recording_rp_service()

    def test_manual_save_restore_point_fires_manual_trigger(self) -> None:
        saved = []
        self.assertTrue(self.shell.manual_save_restore_point(saved.append))
        self.assertIsNotNone(saved[0])
        self.assertEqual(_trigger_types(self.service), ["manual"])

    def test_manual_save_restore_point_forwards_title(self) -> None:
        self.shell.manual_save_restore_point(lambda _rp: None, title="My checkpoint")
        triggers_titles = [(trigger, title) for trigger, title, _ in self.service.captures]
        self.assertEqual(triggers_titles, [("manual", "My checkpoint")])

    def test_manual_save_says_so_without_service(self) -> None:
        self.shell.restore_point_service = None
        saved = []
        self.assertTrue(self.shell.manual_save_restore_point(saved.append))
        self.assertEqual(saved, [None])


# ---------------------------------------------------------------------------
# An error while saving one never stops what the user was doing
# ---------------------------------------------------------------------------


class CaptureExceptionContainmentTests(unittest.TestCase):
    def test_first_connect_helper_swallows_capture_exception(self) -> None:
        shell, _ = _make_shell_with_recording_rp_service()
        shell.restore_point_service.capture = MagicMock(side_effect=RuntimeError("hid timeout"))
        self.assertIsNone(shell._capture_first_readable_connect())
        # So the next read tries again.
        self.assertEqual(shell._first_connect_captured, set())

    def test_manual_save_swallows_capture_exception(self) -> None:
        shell, _ = _make_shell_with_recording_rp_service()
        shell.restore_point_service.capture = MagicMock(side_effect=RuntimeError("hid timeout"))
        saved = []
        self.assertTrue(shell.manual_save_restore_point(saved.append))
        self.assertEqual(saved, [None])


if __name__ == "__main__":
    unittest.main()
