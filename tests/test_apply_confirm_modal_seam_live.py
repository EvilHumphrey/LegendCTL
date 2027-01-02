"""Live-DPG regressions for the question before Apply on the front-door rule.

``AppShell._open_no_restore_point_confirm`` (an Apply that could not take a
restore point first, or that replaces a macro) was once built inline with a
``does_item_exist`` -> ``delete_item`` -> ``with dpg.window(modal=True)``
prelude. Under the benched DPG modal law (2026-06-11,
``tools/diag_dpg_modal_thread_visibility.py``) a modal created in a pass where
another was showing exists but never becomes interactive. It could be built in
the tick a job's outcome modal held the create slot, so that create landed
beside it. Its X runs an ``on_close`` that deletes it, so the leftover-copy
tests below are defensive.

The cure (2026-10-17) is the front-door rule, ``AppShell._modal_open_needs_seam``:
a fresh open builds inline, and a stale copy, a pending same-key request or a
held create slot sends the open through ``AppShell._defer_modal_swap``.

Scope, as in the precedents (``tests/test_app_shell_modal_seam_live.py``): no
viewport and no render loop, so these tests prove the mechanism -- teardown and
create land in different passes -- not that the landed modal takes a click.
Fail-on-base works because the inline shape built the fresh buttons
synchronously; on the fix they appear only on the second drain.

A real-DPG context can segfault on interpreter teardown on Windows
(exit-139 != FAIL -- re-run); each test creates and destroys its own context.
"""

from __future__ import annotations

import unittest
from unittest import mock

import dearpygui.dearpygui as dpg

from tests.r2_shell_test_helpers import empty_snapshot, make_shell
from zd_app import i18n
from zd_app.ui.app_shell import (
    APPLY_NO_RESTORE_POINT_CONTINUE_BUTTON,
    APPLY_NO_RESTORE_POINT_MODAL,
)


class NoRestorePointConfirmFrontDoorTests(unittest.TestCase):
    def setUp(self) -> None:
        i18n.set_locale("en")
        self.addCleanup(i18n.set_locale, "en")
        dpg.create_context()
        self.addCleanup(dpg.destroy_context)

    def _shell(self, *, armed: bool = True):
        shell = make_shell(settings_service=mock.MagicMock())
        shell._dpg_context_ready = True
        shell._defer_ui_armed = armed
        shell.rebuild_current_screen = mock.MagicMock()
        return shell

    @staticmethod
    def _drain(shell) -> None:
        shell._drain_deferred_ui_calls()

    @staticmethod
    def _stale(tag: str) -> None:
        # The titlebar-X shape: the previous instance still exists, hidden.
        with dpg.window(tag=tag, modal=True, show=False):
            dpg.add_text("stale")

    def _open(self, shell, on_continue=None) -> None:
        shell._open_no_restore_point_confirm(on_continue=on_continue or (lambda: None))

    def test_fresh_open_builds_inline(self) -> None:
        shell = self._shell()
        self._open(shell)
        self.assertTrue(dpg.does_item_exist(APPLY_NO_RESTORE_POINT_CONTINUE_BUTTON))
        self.assertTrue(shell._deferred_ui_calls.empty())

    def test_a_leftover_copy_splits_teardown_from_create(self) -> None:
        # Defensive: this modal's on_close deletes it, so the X leaves nothing
        # behind; a leftover copy would come only from a future change.
        shell = self._shell()
        self._stale(APPLY_NO_RESTORE_POINT_MODAL)

        self._open(shell)
        self.assertFalse(
            dpg.does_item_exist(APPLY_NO_RESTORE_POINT_CONTINUE_BUTTON),
            "the open built its buttons in the pass that deletes the leftover modal",
        )

        self._drain(shell)
        self.assertFalse(dpg.does_item_exist(APPLY_NO_RESTORE_POINT_MODAL))
        self._drain(shell)
        self.assertTrue(dpg.does_item_exist(APPLY_NO_RESTORE_POINT_CONTINUE_BUTTON))

    def test_the_x_deletes_this_modal_so_nothing_stale_survives(self) -> None:
        # Pins the property the paragraph above leans on: the X's on_close
        # deletes the modal rather than leaving it hidden.
        shell = self._shell()
        cancelled = []
        shell._open_no_restore_point_confirm(
            on_continue=lambda: None, on_cancel=lambda: cancelled.append(True)
        )
        on_close = dpg.get_item_configuration(APPLY_NO_RESTORE_POINT_MODAL)["on_close"]
        on_close()
        self.assertFalse(dpg.does_item_exist(APPLY_NO_RESTORE_POINT_MODAL))
        self.assertEqual(cancelled, [True])

    def test_continue_still_reaches_the_write_after_a_seamed_open(self) -> None:
        # Anti-regression for the deferral itself: the on_continue the caller
        # passed must be the one the landed modal's Continue runs.
        shell = self._shell()
        self._stale(APPLY_NO_RESTORE_POINT_MODAL)
        continued = []

        self._open(shell, on_continue=lambda: continued.append(True))
        self._drain(shell)
        self._drain(shell)
        dpg.get_item_callback(APPLY_NO_RESTORE_POINT_CONTINUE_BUTTON)()

        self.assertEqual(continued, [True])
        self.assertFalse(dpg.does_item_exist(APPLY_NO_RESTORE_POINT_MODAL))

    def test_open_while_another_transition_holds_the_slot_is_arbitrated(self) -> None:
        shell = self._shell()
        other = []
        shell._defer_modal_swap(lambda: other.append("outcome"), key="outcome")

        self._open(shell)
        self.assertFalse(dpg.does_item_exist(APPLY_NO_RESTORE_POINT_CONTINUE_BUTTON))
        self._drain(shell)
        self._drain(shell)

        self.assertEqual(other, [])
        self.assertTrue(dpg.does_item_exist(APPLY_NO_RESTORE_POINT_CONTINUE_BUTTON))

    def test_it_does_not_open_for_another_controller(self) -> None:
        # The question comes two passes after the restore point failed. By then
        # a Yes would be about a controller, or profile, that's no longer shown.
        for changed in (False, True):
            with self.subTest(changed=changed):
                shell = self._shell()
                shell.restore_point_service.capture.return_value = None
                shell._take_read(empty_snapshot(step_size=30), "unknown")
                shell.draft.put("step_size", 31)
                shell.apply_changes()
                if changed:
                    shell._controller_presence_generation += 1
                self._drain(shell)
                self._drain(shell)
                self.assertIs(dpg.does_item_exist(APPLY_NO_RESTORE_POINT_MODAL), not changed)
                shell.settings_service.set_step_size.assert_not_called()
                if not changed:
                    dpg.delete_item(APPLY_NO_RESTORE_POINT_MODAL)

    def test_unarmed_open_with_a_stale_copy_still_builds_synchronously(self) -> None:
        # The synchronous contract headless paths rely on: unarmed, the seam
        # runs teardown and create inline, so the modal is there on return.
        shell = self._shell(armed=False)
        self._stale(APPLY_NO_RESTORE_POINT_MODAL)

        self._open(shell)

        self.assertTrue(dpg.does_item_exist(APPLY_NO_RESTORE_POINT_CONTINUE_BUTTON))


if __name__ == "__main__":
    unittest.main()
