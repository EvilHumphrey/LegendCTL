"""Live-DPG regression for the wrapper-profile delete-confirm modal.

Bug (2026-06-23): ``confirm_delete_named_wrapper_profile`` built the
delete-confirm popup with a plain inline ``with dpg.window(...)``, bypassing
the ``_defer_modal_swap`` seam. Under the benched DPG modal law
(2026-06-11, ``tools/diag_dpg_modal_thread_visibility.py``) a modal created in
the same render pass another modal was showing / torn down EXISTS but never
becomes interactive -- no exception, nothing logged. After a Save + Apply the
Confirm button was dead and the delete callback never ran, so a profile could
not be deleted.

The visibility law itself only manifests with a real viewport + render loop
(see the diag tool), which the headless suite cannot host. What this test CAN
do against a real DPG context is prove the *cure's mechanism*: the fix routes
the create through ``_defer_modal_swap``, which splits teardown and create
across two drain passes (the rendered frame between them is what makes the
fresh modal interactive). With deferral armed, an inline create would have the
Confirm button there the instant the call returns. With the seam it isn't: the
prior popup is torn down on the first drain pass, and the fresh Confirm button
only appears on the second.

The other tests press the real buttons and look at the saved profiles -- the
end-to-end wiring the dead button blocked.

A real-DPG context can segfault on interpreter teardown on Windows
(exit-139 != FAIL -- re-run); each test creates/destroys its own context,
mirroring tests/test_crash_review_modal.py.
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

import dearpygui.dearpygui as dpg

from tests.r2_shell_test_helpers import make_shell
from zd_app import i18n
from zd_app.i18n import t
from zd_app.storage.wrapper_profile_store import WrapperProfileError
from zd_app.ui import diagnostic_bundle_preview
from zd_app.ui.app_shell import (
    CLEAR_DIAGNOSTIC_LOGS_CONFIRM_BUTTON,
    CLEAR_DIAGNOSTIC_LOGS_CONFIRM_MODAL,
    CLEAR_DIAGNOSTIC_LOGS_MODAL_SWAP_DELETE_TAGS,
    DELETE_PROFILE_MODAL,
)

_CONFIRM_BTN = f"{DELETE_PROFILE_MODAL}_yes"


class _FakeWrapperStore:
    """Minimal stateful stand-in: delete actually removes; list reflects it."""

    def __init__(self, names):
        self._names = list(names)

    def list_profiles(self):
        return [SimpleNamespace(name=n) for n in self._names]

    def delete(self, name):
        if name in self._names:
            self._names.remove(name)
            return True
        return False


class WrapperProfileDeleteModalLiveTests(unittest.TestCase):
    def setUp(self) -> None:
        i18n.set_locale("en")
        self.addCleanup(i18n.set_locale, "en")

    def _build_shell(self, names):
        """A real-context shell wired for the delete flow.

        The store is a stateful fake; the screen-rebuild / status-record side
        paths (orthogonal to the modal bug) are stubbed so the test stays
        focused on the seam + wiring.
        """

        shell = make_shell(settings_service=mock.MagicMock())
        shell.wrapper_profile_store = _FakeWrapperStore(names)
        shell._dpg_context_ready = True
        # Drive the deferred-UI machinery by hand, as a render loop would.
        shell._defer_ui_armed = True
        # Side paths the dead button never reached; not what this guards.
        shell.rebuild_current_screen = mock.MagicMock()
        shell._record_local_result = mock.MagicMock()
        shell.refresh_shell = mock.MagicMock()
        return shell

    def _names(self, shell) -> list[str]:
        return [p.name for p in shell.wrapper_profile_store.list_profiles()]

    def _drain(self, shell) -> None:
        """One render-thread drain pass (one rendered frame)."""

        shell._drain_deferred_ui_calls()

    def test_delete_confirm_create_is_split_from_teardown(self) -> None:
        # Fail-on-base / pass-on-fix: the Confirm button must NOT be created in
        # the same pass the request is made (and the prior popup is torn down).
        dpg.create_context()
        try:
            shell = self._build_shell(["Apex", "Boreas"])

            # A prior delete popup is already up -- the "Save + Apply then open
            # delete" shape. The seam must tear it down a frame BEFORE the fresh
            # create; the inline bug would delete + recreate in one pass.
            with dpg.window(tag=DELETE_PROFILE_MODAL, modal=True):
                dpg.add_text("stale popup")

            shell.confirm_delete_named_wrapper_profile("Apex")

            # Synchronously after the call: the fresh Confirm button does not yet
            # exist (deferred). BASE creates it inline -> this assertion fails.
            self.assertFalse(
                dpg.does_item_exist(_CONFIRM_BTN),
                "delete-confirm create must be deferred, not built inline "
                "(inline create shares the teardown pass -> dead button)",
            )

            # Pass 1: the stale popup is torn down; the fresh popup/button are
            # NOT created yet -- the create is queued for the next pass.
            self._drain(shell)
            self.assertFalse(
                dpg.does_item_exist(_CONFIRM_BTN),
                "create must land a pass AFTER the teardown (the rendered frame "
                "between is what cures the modal law)",
            )

            # Pass 2: the fresh popup + Confirm button are created.
            self._drain(shell)
            self.assertTrue(dpg.does_item_exist(DELETE_PROFILE_MODAL))
            self.assertTrue(dpg.does_item_exist(_CONFIRM_BTN))
        finally:
            dpg.destroy_context()

    def _ask(self, shell, name: str) -> None:
        shell.confirm_delete_named_wrapper_profile(name)
        # Drain both passes (teardown, then create) so the real button lands.
        self._drain(shell)
        self._drain(shell)
        self.assertTrue(dpg.does_item_exist(_CONFIRM_BTN))

    def test_only_a_yes_deletes_it(self) -> None:
        dpg.create_context()
        try:
            shell = self._build_shell(["Apex", "Boreas"])

            self._ask(shell, "Apex")
            self.assertIn(t("footer.delete_confirm.body", name="Apex"), _all_text_values())
            self.assertEqual(self._names(shell), ["Apex", "Boreas"])
            cancel = next(
                item
                for item in dpg.get_all_items()
                if dpg.get_item_label(item) == t("actions.cancel")
            )
            dpg.get_item_callback(cancel)()
            self.assertFalse(dpg.does_item_exist(DELETE_PROFILE_MODAL))
            self.assertEqual(self._names(shell), ["Apex", "Boreas"])

            self._ask(shell, "Apex")
            dpg.get_item_callback(_CONFIRM_BTN)()
            self.assertFalse(dpg.does_item_exist(DELETE_PROFILE_MODAL))
            self.assertEqual(self._names(shell), ["Boreas"])
            shell._record_local_result.assert_called_once_with(
                True, t("apply.profile.deleted", name="Apex")
            )
            shell.rebuild_current_screen.assert_called_once_with()
        finally:
            dpg.destroy_context()

    def test_one_that_was_not_deleted_is_not_called_deleted(self) -> None:
        dpg.create_context()
        try:
            shell = self._build_shell(["Apex"])

            self._ask(shell, "Gone")
            dpg.get_item_callback(_CONFIRM_BTN)()
            shell._record_local_result.assert_called_once_with(
                False, t("apply.profile.delete.not_found", name="Gone")
            )

            shell._record_local_result.reset_mock()
            shell.wrapper_profile_store.delete = mock.MagicMock(
                side_effect=WrapperProfileError("file is in use")
            )
            self._ask(shell, "Apex")
            dpg.get_item_callback(_CONFIRM_BTN)()
            shell._record_local_result.assert_called_once_with(
                False, t("apply.profile.delete.failed", reason="file is in use")
            )
            self.assertEqual(self._names(shell), ["Apex"])
        finally:
            dpg.destroy_context()


class ClearDiagnosticLogsModalLiveTests(unittest.TestCase):
    def setUp(self) -> None:
        i18n.set_locale("en")
        self.addCleanup(i18n.set_locale, "en")

    def _build_shell(self):
        shell = make_shell(settings_service=mock.MagicMock())
        shell._dpg_context_ready = True
        shell._defer_ui_armed = True
        shell.refresh_shell = mock.MagicMock()
        shell.refresh_current_screen = mock.MagicMock()
        return shell

    def _drain(self, shell) -> None:
        shell._drain_deferred_ui_calls()

    def test_clear_logs_confirm_create_is_split_from_teardown(self) -> None:
        dpg.create_context()
        try:
            shell = self._build_shell()

            with dpg.window(tag=CLEAR_DIAGNOSTIC_LOGS_CONFIRM_MODAL, modal=True):
                dpg.add_text("stale clear popup")

            shell.clear_diagnostic_logs()

            self.assertFalse(dpg.does_item_exist(CLEAR_DIAGNOSTIC_LOGS_CONFIRM_BUTTON))
            shell.device_service.clear_event_log.assert_not_called()

            self._drain(shell)
            self.assertFalse(dpg.does_item_exist(CLEAR_DIAGNOSTIC_LOGS_CONFIRM_BUTTON))

            self._drain(shell)
            self.assertTrue(dpg.does_item_exist(CLEAR_DIAGNOSTIC_LOGS_CONFIRM_MODAL))
            self.assertTrue(dpg.does_item_exist(CLEAR_DIAGNOSTIC_LOGS_CONFIRM_BUTTON))
            self.assertIn(t("diagnostics.clear_logs_confirm.body"), _all_text_values())
        finally:
            dpg.destroy_context()

    def test_clear_logs_confirm_tears_down_other_modal_before_opening(self) -> None:
        dpg.create_context()
        try:
            shell = self._build_shell()

            with dpg.window(
                tag=diagnostic_bundle_preview.PREVIEW_MODAL_TAG,
                modal=True,
            ):
                dpg.add_text("stale export preview")

            shell.clear_diagnostic_logs()

            self.assertFalse(dpg.does_item_exist(CLEAR_DIAGNOSTIC_LOGS_CONFIRM_BUTTON))

            self._drain(shell)
            self.assertFalse(
                dpg.does_item_exist(diagnostic_bundle_preview.PREVIEW_MODAL_TAG)
            )
            self.assertFalse(dpg.does_item_exist(CLEAR_DIAGNOSTIC_LOGS_CONFIRM_BUTTON))

            self._drain(shell)
            self.assertTrue(dpg.does_item_exist(CLEAR_DIAGNOSTIC_LOGS_CONFIRM_MODAL))
            self.assertTrue(dpg.does_item_exist(CLEAR_DIAGNOSTIC_LOGS_CONFIRM_BUTTON))
        finally:
            dpg.destroy_context()

    def test_clear_logs_modal_swap_delete_set_covers_export_preview(self) -> None:
        self.assertIn(
            diagnostic_bundle_preview.PREVIEW_MODAL_TAG,
            CLEAR_DIAGNOSTIC_LOGS_MODAL_SWAP_DELETE_TAGS,
        )

    def test_clear_logs_only_runs_after_confirm(self) -> None:
        dpg.create_context()
        try:
            shell = self._build_shell()

            shell.clear_diagnostic_logs()
            shell.device_service.clear_event_log.assert_not_called()

            self._drain(shell)
            self._drain(shell)
            callback = dpg.get_item_configuration(CLEAR_DIAGNOSTIC_LOGS_CONFIRM_BUTTON)[
                "callback"
            ]
            callback(CLEAR_DIAGNOSTIC_LOGS_CONFIRM_BUTTON, None, None)

            shell.device_service.clear_event_log.assert_called_once_with()
            shell.device_service.log_i18n_event.assert_called_with(
                "log.diagnostics.logs_cleared"
            )
            shell.refresh_shell.assert_called_once_with()
            shell.refresh_current_screen.assert_called_once_with()
            self.assertFalse(dpg.does_item_exist(CLEAR_DIAGNOSTIC_LOGS_CONFIRM_MODAL))
        finally:
            dpg.destroy_context()


def _all_text_values() -> list[str]:
    values: list[str] = []
    for item in dpg.get_all_items():
        if dpg.get_item_type(item) == "mvAppItemType::mvText":
            value = dpg.get_value(item)
            if value is not None:
                values.append(str(value))
    return values


if __name__ == "__main__":
    unittest.main()
