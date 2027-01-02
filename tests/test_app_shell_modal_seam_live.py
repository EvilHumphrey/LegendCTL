"""Live-DPG regressions for an AppShell modal seam, plus one non-seam.

The first of this file's two subjects is the repo's recurring defect shape --
``does_item_exist`` -> ``delete_item`` -> inline ``with dpg.window(modal=True)``,
a teardown paired with a create in ONE render pass. Under the benched DPG modal
law (2026-06-11, ``tools/diag_dpg_modal_thread_visibility.py``) the fresh modal
then EXISTS but never becomes interactive: its buttons are dead, no exception,
nothing logged. One rendered frame between teardown and create cures it, which
is what ``AppShell._defer_modal_swap`` inserts.

  * ``_ask_first`` -- the question before a saved profile is replaced or
    deleted. Its titlebar X only HIDES it, so Save -> X -> Save would be
    delete+create in one pass.

Across DIFFERENT sites the seam arbitrates rather than coalesces (2026-07-27):
only one modal transition owns the create slot, so the Replace question and a
Clear Logs request inside the same pending window cannot drain their
teardowns together and then create two modals in one pass. Which request wins
depends on where in the window it arrives: before the owner's teardown the later
request supersedes (``test_cross_site_requests_land_exactly_one_modal``), after
it the later request is dropped so the owner's create can undo its own teardown
(``test_cross_site_request_between_teardown_and_create_is_dropped``). The
mechanism itself is pinned in tests/test_app_shell_ui_deferral.py.

The second subject is a deliberate NON-migration. The Diagnostics bundle
preview (``app_shell.export_rich_diagnostic_bundle``) invokes
``diagnostic_bundle_preview.open_preview_modal`` inline and was once listed as
a fourth defect; it is not one. That helper always deletes an existing preview
before construction, and its titlebar ``on_close`` always routes through
``_cancel()``, which deletes the preview. It has no predecessor modal to
transition out of, so no delete+create pair ever shares a pass. The lifecycle
test below is the regression that keeps that reasoning true.

Scope honesty, same as the precedent this file is modeled on
(``tests/test_restore_point_delete_modal_live.py``): the visibility law itself
only manifests with a real viewport + render loop, which the headless suite
cannot host. These tests drain WITHOUT rendering, so they prove the cure's
*mechanism* -- teardown and create land in different passes -- not that the
landed modal accepts a click. The inline shape would create the fresh widgets
synchronously; with the seam the stale modal is torn down on drain 1 and the
fresh button appears only on drain 2.

A real-DPG context can segfault on interpreter teardown on Windows
(exit-139 != FAIL -- re-run); each test creates/destroys its own context.
"""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

import dearpygui.dearpygui as dpg

from tests.r2_shell_test_helpers import empty_snapshot, make_shell
from zd_app import i18n
from zd_app.models import WrapperProfile
from zd_app.services.diagnostic_bundle import (
    DiagnosticBundlePreviewItem,
    DiagnosticBundlePreviewManifest,
)
from zd_app.storage.wrapper_profile_store import WrapperProfileStore
from zd_app.ui import diagnostic_bundle_preview
from zd_app.ui.app_shell import (
    CLEAR_DIAGNOSTIC_LOGS_CONFIRM_MODAL,
    REPLACE_PROFILE_MODAL,
)

_REPLACE_BUTTON = f"{REPLACE_PROFILE_MODAL}_yes"
_PREVIEW_MODAL = diagnostic_bundle_preview.PREVIEW_MODAL_TAG


class ReplaceQuestionSeamLiveTests(unittest.TestCase):
    def setUp(self) -> None:
        i18n.set_locale("en")
        self.addCleanup(i18n.set_locale, "en")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = WrapperProfileStore(tmp.name)
        dpg.create_context()
        self.addCleanup(dpg.destroy_context)

    def _shell(self, *, armed: bool = True):
        """One whose page can be saved, with "FPS" already taken."""

        shell = make_shell(settings_service=mock.MagicMock())
        shell.wrapper_profile_store = self.store
        shell._dpg_context_ready = True
        # Drive the deferred-UI machinery by hand, as a render loop would.
        shell._defer_ui_armed = armed
        shell.rebuild_current_screen = mock.MagicMock()
        self._show(shell, 1)
        self.store.save(
            WrapperProfile(
                name="FPS", snapshot=shell.draft.whole(), description="for ranked"
            )
        )
        return shell

    @staticmethod
    def _show(shell, step_size: int) -> None:
        shell._take_read(replace(empty_snapshot(), step_size=step_size), "unknown")

    def _saved(self) -> dict[str, int]:
        return {p.name: p.snapshot.step_size for p in self.store.list_profiles()[0]}

    @staticmethod
    def _drain(shell) -> None:
        """One render-thread drain pass (one rendered frame)."""

        shell._drain_deferred_ui_calls()

    def _land(self, shell) -> None:
        self._drain(shell)
        self._drain(shell)

    def test_create_is_split_from_teardown(self) -> None:
        shell = self._shell()
        # The titlebar-X shape: a previous question is still present but hidden.
        with dpg.window(tag=REPLACE_PROFILE_MODAL, modal=True, show=False):
            dpg.add_text("stale question")

        shell.save_draft_as("FPS")
        self.assertFalse(
            dpg.does_item_exist(_REPLACE_BUTTON),
            "the create must be deferred, not built inline (an inline create "
            "shares the teardown pass -> dead modal)",
        )

        self._drain(shell)
        self.assertFalse(
            dpg.does_item_exist(REPLACE_PROFILE_MODAL),
            "the create must land a pass AFTER the teardown (the rendered "
            "frame between is what cures the modal law)",
        )

        self._drain(shell)
        self.assertTrue(dpg.does_item_exist(_REPLACE_BUTTON))
        # The one that landed is the real, shown one, not the stale window.
        self.assertTrue(dpg.is_item_shown(REPLACE_PROFILE_MODAL))
        self.assertTrue(dpg.get_item_configuration(REPLACE_PROFILE_MODAL)["modal"])

    def test_it_asks_before_replacing_and_never_replaces_another_name(self) -> None:
        shell = self._shell()
        self._show(shell, 2)
        shell.save_draft_as("FPS!")  # Would get the same file name.
        self.assertEqual(self._saved(), {"FPS": 1, "FPS! (2)": 2})

        # However often Save is pressed, it only asks.
        self._show(shell, 3)
        for name in ("FPS", "FPS", "fps"):
            shell.save_draft_as(name)
            self._land(shell)
            self.assertTrue(dpg.does_item_exist(_REPLACE_BUTTON))
            self.assertEqual(self._saved()["FPS"], 1)

        # No leaves everything as it was, and the next Save asks again.
        cancel = next(
            item
            for item in dpg.get_all_items()
            if dpg.get_item_label(item) == i18n.t("actions.cancel")
        )
        dpg.get_item_callback(cancel)()
        self.assertFalse(dpg.does_item_exist(REPLACE_PROFILE_MODAL))
        self.assertEqual(self._saved()["FPS"], 1)

        shell.save_draft_as("FPS")
        self._land(shell)
        dpg.get_item_callback(_REPLACE_BUTTON)()
        self.assertFalse(dpg.does_item_exist(REPLACE_PROFILE_MODAL))
        self.assertEqual(self._saved(), {"FPS": 3, "FPS! (2)": 2})
        self.assertEqual(self.store.load("FPS").description, "for ranked")

    def test_coalesced_duplicate_schedules_exactly_one_transition(self) -> None:
        # Asserts how many were scheduled, before anything drains. Afterwards it
        # would look the same: the second create fails on the tag that's taken.
        shell = self._shell()

        shell.save_draft_as("FPS")
        shell.save_draft_as("FPS")
        self.assertEqual(
            shell._deferred_ui_calls.qsize(),
            1,
            "a duplicate request must schedule NO second transition",
        )

        self._land(shell)
        landed = dpg.get_alias_id(REPLACE_PROFILE_MODAL)
        self.assertTrue(dpg.does_item_exist(_REPLACE_BUTTON))

        # Nothing is queued behind the create, so further drains cannot tear
        # the modal down and rebuild it.
        self._land(shell)
        self.assertTrue(dpg.does_item_exist(REPLACE_PROFILE_MODAL))
        self.assertEqual(dpg.get_alias_id(REPLACE_PROFILE_MODAL), landed)

    def test_cross_site_requests_land_exactly_one_modal(self) -> None:
        # Two DIFFERENT sites inside one pending window. Without the arbiter
        # both teardowns drain together and both creates run in the next pass.
        # The later request supersedes and the earlier one never creates.
        shell = self._shell()

        shell.save_draft_as("FPS")
        shell.clear_diagnostic_logs()

        # The superseded request's closures stay queued but abort on a stale
        # token, so check its modal is absent after EVERY pass.
        for _ in range(4):
            self._drain(shell)
            self.assertFalse(dpg.does_item_exist(REPLACE_PROFILE_MODAL))

        self.assertTrue(dpg.does_item_exist(CLEAR_DIAGNOSTIC_LOGS_CONFIRM_MODAL))
        self.assertTrue(shell._deferred_ui_calls.empty())
        self.assertEqual(self._saved(), {"FPS": 1})

    def test_cross_site_request_between_teardown_and_create_is_dropped(self) -> None:
        # Superseding here would abandon the closure that undoes the teardown
        # that already ran -- which strands hide-based transitions (Safe
        # Import's preview) hidden with nothing in front of them. So the
        # newcomer is dropped and the owner's create lands.
        shell = self._shell()

        shell.save_draft_as("FPS")
        self._drain(shell)  # the question's teardown
        shell.clear_diagnostic_logs()
        self._land(shell)

        self.assertTrue(dpg.does_item_exist(REPLACE_PROFILE_MODAL))
        self.assertFalse(dpg.does_item_exist(CLEAR_DIAGNOSTIC_LOGS_CONFIRM_MODAL))

        # Anti-wedge: the dropped request costs one click, not the hop.
        self.assertFalse(shell._modal_swap_pending)
        dpg.delete_item(REPLACE_PROFILE_MODAL)
        shell.clear_diagnostic_logs()
        self._land(shell)
        self.assertTrue(dpg.does_item_exist(CLEAR_DIAGNOSTIC_LOGS_CONFIRM_MODAL))

    def test_unarmed_shell_still_opens_it_synchronously(self) -> None:
        # With no live render loop the seam runs inline, so the modal is up the
        # instant the call returns.
        shell = self._shell(armed=False)
        shell.save_draft_as("FPS")
        self.assertTrue(dpg.does_item_exist(_REPLACE_BUTTON))


def _sample_manifest() -> DiagnosticBundlePreviewManifest:
    return DiagnosticBundlePreviewManifest(
        items=(
            DiagnosticBundlePreviewItem(
                key="report",
                count=1,
                member_count=1,
                member_paths=("report.md",),
            ),
        ),
        excluded_items=(
            DiagnosticBundlePreviewItem(
                key="raw_app_logs",
                count=0,
                member_count=0,
            ),
        ),
        member_paths=("report.md",),
    )


class DiagnosticBundlePreviewLifecycleTests(unittest.TestCase):
    """Why the Diagnostics preview is NOT on the seam, kept honest.

    The preview's titlebar close deletes the window on its own, in both
    invocation forms, so Diagnostics never leaves a stale item behind for a
    later open to delete+create in one pass. If that ever stops being true the
    non-migration decision has to be revisited, and these fail.
    """

    def setUp(self) -> None:
        i18n.set_locale("en")
        self.addCleanup(i18n.set_locale, "en")

    def _shell(self):
        return SimpleNamespace(
            COLORS={
                "accent": (10, 10, 10, 255),
                "muted": (20, 20, 20, 255),
                "text": (30, 30, 30, 255),
            }
        )

    def _open_and_capture_on_close(self, **kwargs):
        diagnostic_bundle_preview.open_preview_modal(
            self._shell(), _sample_manifest(), **kwargs
        )
        self.assertTrue(dpg.does_item_exist(_PREVIEW_MODAL))
        on_close = dpg.get_item_configuration(_PREVIEW_MODAL)["on_close"]
        self.assertTrue(callable(on_close))
        return on_close

    def test_titlebar_close_deletes_the_preview(self) -> None:
        # _cancel() deletes it, which is why this caller needs no seam.
        dpg.create_context()
        try:
            exported: list[str] = []
            on_close = self._open_and_capture_on_close(
                on_export=lambda: exported.append("export"),
            )

            on_close(_PREVIEW_MODAL, None, None)

            self.assertFalse(dpg.does_item_exist(_PREVIEW_MODAL))
            self.assertEqual(exported, [])
        finally:
            dpg.destroy_context()


class QuestionWindowsInTheMiddleTests(unittest.TestCase):
    """Dear PyGui opens every window in the top left corner."""

    def setUp(self) -> None:
        dpg.create_context()
        self.addCleanup(dpg.destroy_context)
        self.shell = make_shell(settings_service=mock.MagicMock())
        self.shell._viewport_client_width = lambda: 1400
        self.shell._viewport_client_height = lambda: 1000
        self.drawn = (400, 200)
        drawn = mock.patch.object(dpg, "get_item_rect_size", lambda _window: self.drawn)
        drawn.start()
        self.addCleanup(drawn.stop)

    def _frames(self, count: int) -> None:
        for _ in range(count):
            self.shell._center_new_windows()

    def test_it_follows_the_size_it_turns_out_to_have_and_then_stays_put(self) -> None:
        with dpg.window(tag="question", modal=True, width=400, height=100):
            pass
        self._frames(1)
        self.assertEqual(dpg.get_item_pos("question"), [500, 450])
        self._frames(1)
        self.assertEqual(dpg.get_item_pos("question"), [500, 400])
        self._frames(10)
        dpg.set_item_pos("question", [30, 40])
        self._frames(1)
        self.assertEqual(dpg.get_item_pos("question"), [30, 40])

    def test_one_opened_again_or_in_a_window_of_another_size_is_placed_again(self) -> None:
        for _ in range(2):
            with dpg.window(tag="question", modal=True, width=400, height=200):
                pass
            self._frames(10)
            self.assertEqual(dpg.get_item_pos("question"), [500, 400])
            dpg.delete_item("question")
        with dpg.window(tag="question", modal=True, width=400, height=200):
            pass
        self._frames(10)
        self.shell._viewport_client_width = lambda: 1000
        self.shell._resize_shell_layout_pending = True
        self.shell._drain_resize_shell_layout()
        self._frames(1)
        self.assertEqual(dpg.get_item_pos("question"), [300, 400])

    def test_one_larger_than_the_app_keeps_its_title_bar_in_reach(self) -> None:
        self.drawn = (1600, 1200)
        with dpg.window(tag="question", modal=True, width=1600, height=1200):
            pass
        self._frames(10)
        self.assertEqual(dpg.get_item_pos("question"), [0, 0])

    def test_other_windows_and_hidden_ones_are_left_alone(self) -> None:
        with dpg.window(tag="main", pos=(7, 8)):
            pass
        with dpg.window(tag="hidden", modal=True, show=False, pos=(7, 8), width=400, height=200):
            pass
        self._frames(10)
        self.assertEqual(dpg.get_item_pos("main"), [7, 8])
        self.assertEqual(dpg.get_item_pos("hidden"), [7, 8])
        with dpg.file_dialog(modal=True, width=600, height=420):
            pass  # Moving this one raises.
        dpg.show_item("hidden")
        self._frames(1)
        self.assertEqual(dpg.get_item_pos("hidden"), [500, 400])


if __name__ == "__main__":
    unittest.main()
