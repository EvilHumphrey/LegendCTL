"""Everything in the app that can write to the controller, and what it asks first.

What isn't listed here fails the first test, so nothing new can write unnoticed.
"""

from __future__ import annotations

import ast
import functools
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import dearpygui.dearpygui as dpg

import zd_app
from tests.r2_shell_test_helpers import assert_refused, empty_snapshot, make_shell
from zd_app import i18n
from zd_app.models import WrapperProfile
from zd_app.services.settings_apply_coordinator import ApplyFailure
from zd_app.services.settings_service import SettingsService
from zd_app.ui.safe_import_model import SELECTABLE_CATEGORIES, ImportAudit
from zd_app.ui.screens import restore_points

_APP = Path(zd_app.__file__).resolve().parent
_SERVICE = "services/settings_service.py"
_COORDINATOR = "services/settings_apply_coordinator.py"
_SHELL = "ui/app_shell.py"
_RESTORE = "ui/screens/restore_points.py"

# What the settings service offers besides writing. A new name has to go here
# or be one of the writers below.
_DOES_NOT_WRITE = {
    "admit_read_batch", "admit_write_operation", "answers_changed",
    "connection_requires_readmission", "current_session_admission", "doubt_missing_8point",
    "glance", "has_8point_sensitivity", "is_started", "last_seen_back_paddle_binding",
    "last_seen_button_binding",
    "last_setting_sent_at",
    "let_go_of_another_controller", "profile", "read_info", "run_session_operation",
    "run_write_operation", "select_profile", "session_admission_is_current",
    "session_admission_matches_cached", "setting_writes_begun", "start", "stop",
    "stopped_answering", "supports_8point_sensitivity", "target_path", "write_timed_out",
}
_WRITERS = {
    name for name in vars(SettingsService) if name.startswith("set_") or name == "use_profile"
}

# From the writers up to what's clicked: who mentions each of them.
_USED_BY = {
    "apply_snapshot": {
        f"{_SHELL}:AppShell._apply_snapshot_to_controller",
        "services/restore_point_service.py:RestorePointService._restore_in_session",
    },
    "retry_failures": {f"{_SHELL}:AppShell._retry_failed_settings"},
    "_apply_snapshot_to_controller": {
        f"{_SHELL}:AppShell._send_changes", f"{_SHELL}:AppShell.safe_import_apply",
    },
    "_send_changes": {f"{_SHELL}:AppShell.apply_changes"},
    "restore": {f"{_RESTORE}:_execute_restore"},
    "_execute_restore": {f"{_RESTORE}:_build_in_progress"},
}

_ALL_GATES = ("_hid_write_available_or_refuse",)
# What's clicked, and what it asks before it gets to a write or a job.
_ENTRY_POINTS = {
    "AppShell.apply_changes": (_ALL_GATES, {"_send_changes", "_run_hid_job"}),
    # Also runs from a question that can have been open for a while. Starting
    # its job refuses if something else is running.
    "AppShell._send_changes": (
        ("_zd_write_allowed_or_refuse", "_consent_pending_write_allowed_or_refuse"),
        {"_apply_snapshot_to_controller", "_run_hid_job"},
    ),
    "AppShell._retry_failed_settings": (_ALL_GATES, {"retry_failures", "_run_hid_job"}),
    "AppShell.use_controller_profile": (_ALL_GATES, {"use_profile", "_run_hid_job"}),
    "AppShell.safe_import_apply": (
        _ALL_GATES, {"_apply_snapshot_to_controller", "_run_hid_job"},
    ),
    "_execute_restore": (
        ("write_supported", "_consent_pending_write_allowed_or_refuse"),
        {"restore", "_run_hid_job"},
    ),
}
# Their jobs only read.
_READ_JOBS = {
    f"{_SHELL}:AppShell.manual_save_restore_point", f"{_SHELL}:AppShell.refresh_from_controller",
    "ui/page_reads.py:read_for_page", "ui/screens/stick_check.py:_read_settings",
}


def _mentions(node: ast.AST, owner: str = "", depth: int = 0):
    """Each name used in there, with the function or method it's in and the line.

    Names handed on or looked up by text count as well, not only calls. Plain
    lower-case ones are left out: local variables are called like methods.
    """

    for child in ast.iter_child_nodes(node):
        inside, deeper = owner, depth
        if isinstance(child, ast.ClassDef) and depth == 0:
            inside, deeper = child.name, 1
        elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and depth < 2:
            inside, deeper = f"{owner}.{child.name}".lstrip("."), 2
        name = None
        if isinstance(child, ast.Attribute):
            name = child.attr
        elif isinstance(child, ast.Name) and (child.id[0] == "_" or child.id[0].isupper()):
            name = child.id
        elif isinstance(child, ast.Constant) and isinstance(child.value, str):
            name = child.value
        if name is not None:
            yield name, inside, child.lineno
        yield from _mentions(child, inside, deeper)


@functools.cache
def found() -> dict[str, dict[str, list[int]]]:
    """Every name in the app: in which functions, and on which lines."""

    names: dict[str, dict[str, list[int]]] = {}
    for path in [*_APP.rglob("*.py"), _APP.parent / "main_zd.py"]:
        where = path.relative_to(_APP if path.is_relative_to(_APP) else _APP.parent).as_posix()
        if where == _SERVICE:
            continue
        for name, owner, line in _mentions(ast.parse(path.read_text(encoding="utf-8"))):
            names.setdefault(name, {}).setdefault(f"{where}:{owner}", []).append(line)
    return names


def used_by(name: str) -> set[str]:
    return set(found().get(name, {}))


class PendingConsentWriteRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        i18n.set_locale("en")

    def test_only_these_write(self) -> None:
        public = {name for name in vars(SettingsService) if not name.startswith("_")}
        self.assertEqual(
            {name for name in public - _WRITERS if not name.startswith("get_")}, _DOES_NOT_WRITE
        )
        # Nobody goes around the settings service.
        for name in ("WriteFile", "HidD_SetFeature", "HidD_SetOutputReport", "DeviceIoControl"):
            self.assertEqual(used_by(name), set(), name)
        setters = _WRITERS - {"use_profile"}
        self.assertEqual(
            {place.split(":")[0] for name in setters for place in used_by(name)},
            {_COORDINATOR},
        )
        self.assertEqual(
            {place for name in setters for place in used_by(name)},
            {f"{_COORDINATOR}:", f"{_COORDINATOR}:SettingsApplyCoordinator.apply_snapshot"},
        )
        self.assertIn(f"{_SHELL}:AppShell.use_controller_profile", used_by("use_profile"))
        self.assertEqual(
            {place for place in used_by("use_profile") if "app_shell" in place},
            {f"{_SHELL}:AppShell.use_controller_profile"},
        )
        for name, places in _USED_BY.items():
            with self.subTest(name):
                self.assertEqual(used_by(name), places)

    def test_every_job_is_listed(self) -> None:
        writing = {
            f"{_RESTORE if owner == '_execute_restore' else _SHELL}:{owner}"
            for owner in _ENTRY_POINTS
        }
        self.assertEqual(used_by("_run_hid_job"), writing | _READ_JOBS)
        sinks = {"apply_snapshot", "use_profile", *_WRITERS, *_USED_BY}
        for place in _READ_JOBS:
            for name in sinks:
                self.assertNotIn(place, used_by(name), name)

    def test_each_asks_before_it_gets_to_a_write(self) -> None:
        for owner, (gates, sinks) in _ENTRY_POINTS.items():
            place = f"{_RESTORE if owner == '_execute_restore' else _SHELL}:{owner}"
            first = min(line for sink in sinks for line in found()[sink][place])
            for gate in gates:
                with self.subTest(owner, gate=gate):
                    self.assertLess(max(found()[gate][place]), first)

    def test_reading_needs_no_consent(self) -> None:
        both, hid = "_hid_write_available_or_refuse", "_hid_available_or_refuse"
        consent = "_consent_pending_write_allowed_or_refuse"
        self.assertIn(f"{_SHELL}:AppShell.{both}", used_by(hid))
        self.assertIn(f"{_SHELL}:AppShell.{both}", used_by(consent))
        self.assertNotIn(f"{_SHELL}:AppShell.{hid}", used_by(consent))
        self.assertIn(f"{_SHELL}:AppShell.manual_save_restore_point", used_by(hid))

    # ------------------------------------------------------------------

    def ready_shell(self):
        """A shell in which each entry point has something to write."""

        service = MagicMock(profile=0)
        shell = make_shell(settings_service=service)
        state = shell.device_service.state
        state.connection_state, state.device_class = "connected", "zd_ultimate_legend"
        state.stable_identifier = "zd-unit-a"
        shell._observe_controller_presence()
        shell._take_read(empty_snapshot(step_size=146), "zd-unit-a")
        shell.draft.put("step_size", 90)
        shell._safe_import_result = SimpleNamespace(
            profile=WrapperProfile("Import", empty_snapshot(step_size=90)),
            generated_name="Imported", audit=ImportAudit(),
            categories={category: [] for category in SELECTABLE_CATEGORIES},
        )
        shell._safe_import_selected = set(SELECTABLE_CATEGORIES)
        shell.restore_points_screen_state = restore_points.RestorePointsScreenState(
            view=restore_points.VIEW_IN_PROGRESS, selected_rp_id="rp",
            prepared_restore=MagicMock(restore_point_id="rp"),
        )
        shell.rebuild_current_screen = MagicMock()
        shell._show_first_run_acknowledgment_modal_if_needed = MagicMock()
        shell._run_hid_job = MagicMock(return_value=True)
        shell._dpg_context_ready = True
        service.reset_mock()
        shell.restore_point_service.reset_mock()
        return shell

    def enter(self, owner: str, shell) -> None:
        presence = (shell._controller_presence_key(), shell._controller_presence_generation)
        {
            "AppShell.apply_changes": shell.apply_changes,
            "AppShell._send_changes": lambda: shell._send_changes(
                shell.draft.to_send(), *presence
            ),
            "AppShell._retry_failed_settings": lambda: shell._retry_failed_settings(
                [ApplyFailure("step_size", "no", True, retry_fn=MagicMock())]
            ),
            "AppShell.use_controller_profile": lambda: shell.use_controller_profile(2),
            "AppShell.safe_import_apply": lambda: shell.safe_import_apply(apply_to_controller=True),
            "_execute_restore": lambda: restore_points._execute_restore(shell),
        }[owner]()

    def test_a_refusal_comes_before_any_control_job_or_controller(self) -> None:
        dpg.create_context()
        self.addCleanup(dpg.destroy_context)
        for owner in _ENTRY_POINTS:
            for why in ("nothing", "consent", "another maker's"):
                shell = self.ready_shell()
                shell._consent_pending_verify = why == "consent"
                if why == "another maker's":
                    shell.device_service.state.device_class = "generic_xinput"
                with self.subTest(owner, why=why), patch.object(
                    restore_points, "_identity_acknowledgement_is_current", return_value=True
                ), patch.object(
                    restore_points, "_prepared_session_matches_cached", return_value=True
                ), patch.object(dpg, "get_value") as looked, patch.object(
                    dpg, "set_value"
                ) as put, patch.object(dpg, "configure_item") as changed:
                    self.enter(owner, shell)
                    if why == "nothing":
                        shell._run_hid_job.assert_called_once()
                        continue
                    shell._run_hid_job.assert_not_called()
                    self.assertEqual(shell.settings_service.method_calls, [])
                    self.assertEqual(shell.restore_point_service.method_calls, [])
                    self.assertEqual(shell.wrapper_profile_store.save_new.mock_calls, [])
                    for touched in (looked, put, changed):
                        touched.assert_not_called()
                    asked = shell._show_first_run_acknowledgment_modal_if_needed
                    said = i18n.t(
                        "first_run.pending_write_blocked" if why == "consent"
                        else "apply.device_unverified"
                    )
                    if why == "consent":
                        asked.assert_called_once_with()
                    else:
                        asked.assert_not_called()
                    if owner == "_execute_restore":
                        state = shell.restore_points_screen_state
                        self.assertEqual(
                            (state.view, state.status_text), (restore_points.VIEW_CONFIRM, said)
                        )
                    else:
                        self.assertIn(said, shell.note()[0])
                        if why == "consent":
                            assert_refused(self, shell, said)
                        shell.device_service.record_apply_result.assert_not_called()


if __name__ == "__main__":
    unittest.main()
