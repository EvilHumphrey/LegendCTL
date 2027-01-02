"""DPG screen-build tests for the Restore Points screen.

Patches ``dearpygui.dearpygui`` symbols on the screen module so ``build``
runs without a real DPG context. Each test verifies the right container
tags appear for the corresponding view (LIST / DETAIL / CONFIRM /
IN_PROGRESS / RESULT), and that callbacks wired to buttons transition the
screen state and invoke the service correctly.

The :class:`RestorePointService` is stubbed via :class:`_FakeService` so
the tests are fully deterministic and never touch the filesystem.
"""

from __future__ import annotations

import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Optional
from unittest.mock import MagicMock, patch

from zd_app import i18n
from zd_app.services.restore_points import (
    CLAIM_BOUNDARY_PARAGRAPH,
    CLAIM_BOUNDARY_SHORT_UI,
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
from zd_app.storage.restore_point_models import (
    KIND,
    SCHEMA_VERSION,
    CaptureSource,
    CoverageCategory,
    CoverageState,
    DeviceIdentity,
    FieldCoverage,
    IdentityConfidence,
    PreparedRestore,
    RestoreFieldDelta,
    RestoreFieldOutcome,
    RestorePoint,
    RestorePointCoverage,
    RestorePointTrigger,
    RestorePreview,
    RestoreResult,
    RestoreResultLabel,
    SkippedFile,
)
from zd_app.ui.screens import restore_points as screen
from zd_app.ui.trust_labels import local_time
from zd_app.ui.verification_details import verification_field_label


# ---------------------------------------------------------------------------
# Fixtures + fakes
# ---------------------------------------------------------------------------


def _snapshot() -> ControllerSnapshot:
    return ControllerSnapshot(
        polling_rate=PollingRate.HZ_1000,
        vibration=VibrationSettings(10, 20, 30, 40, TriggerVibrationMode.NATIVE),
        deadzones=StickDeadzones(5, 6, 90, 91),
        axis_inversion_left=AxisInversion(False, False),
        axis_inversion_right=AxisInversion(False, False),
        sensitivity_left=(
            SensitivityAnchor(0, 0),
            SensitivityAnchor(50, 50),
            SensitivityAnchor(100, 100),
        ),
        sensitivity_right=(
            SensitivityAnchor(0, 0),
            SensitivityAnchor(50, 50),
            SensitivityAnchor(100, 100),
        ),
        trigger_left=TriggerSettings(0, 100, TriggerMode.LONG),
        trigger_right=TriggerSettings(0, 100, TriggerMode.LONG),
        button_bindings={
            ButtonSlot.A: ButtonMapping.controller_button(ControllerButtonTarget.B),
        },
        lighting_zones={
            LightingZone.HOME: LightingSettings(
                True, LightingMode.ALWAYS_ON, 200, RgbColor(10, 20, 30)
            ),
        },
        motion_settings=None,
        back_paddle_bindings={},
        step_size=128,
    )


def _coverage() -> RestorePointCoverage:
    return RestorePointCoverage(
        captured_supported_count=8,
        total_supported_count=13,
        capture_source=CaptureSource.FRESH_READ,
        fields={
            "polling_rate": FieldCoverage(
                state=CoverageState.CAPTURED,
                readable=True,
                writable=True,
                category=CoverageCategory.DEVICE,
            ),
            "step_size": FieldCoverage(
                state=CoverageState.CAPTURED,
                readable=True,
                writable=True,
                category=CoverageCategory.DEVICE,
            ),
            "deadzones": FieldCoverage(
                state=CoverageState.CAPTURED,
                readable=True,
                writable=True,
                category=CoverageCategory.FEEL,
            ),
            # COSMETIC because rumble strength is presentation —
            # mirrors restore_point_service._SCALAR_FIELDS.
            "vibration": FieldCoverage(
                state=CoverageState.NOT_CAPTURED,
                readable=False,
                writable=True,
                category=CoverageCategory.COSMETIC,
            ),
            "lighting_zones": FieldCoverage(
                state=CoverageState.PARTIAL,
                readable=True,
                writable=True,
                category=CoverageCategory.COSMETIC,
                note="Captured 1 of 3 supported entries.",
            ),
            "motion_settings": FieldCoverage(
                state=CoverageState.UNSUPPORTED,
                readable=False,
                writable=False,
                category=CoverageCategory.UNSUPPORTED,
                note="No supported write path in this app.",
            ),
        },
    )


def _rp(
    id: str = "rp_20260524_190355_9b42de",
    title: Optional[str] = None,
    trigger_type: str = "before_safe_import_apply",
) -> RestorePoint:
    return RestorePoint(
        schema_version=SCHEMA_VERSION,
        kind=KIND,
        id=id,
        created_at="2026-05-24T19:03:55Z",
        app_version="2.0.0",
        app_build_commit=None,
        title=title or "Before Safe Import — 2026-05-24 19:03",
        trigger=RestorePointTrigger(
            type=trigger_type,
            source_label="Safe Import",
            reason="Created before applying imported profile to controller",
        ),
        device_identity=DeviceIdentity(
            vid="413D",
            pid="2104",
            product_string="ZD Ultimate Legend",
            firmware_version="1.18",
            identity_confidence=IdentityConfidence.READABLE,
        ),
        snapshot=_snapshot(),
        coverage=_coverage(),
        last_restore_attempt=None,
    )


def _result() -> RestoreResult:
    return RestoreResult(
        label=RestoreResultLabel.VERIFIED,
        attempted=3,
        wrote_succeeded=3,
        write_failed=0,
        verified_matched=3,
        could_not_verify=0,
        mismatched=0,
        fields=(
            RestoreFieldOutcome(
                field_name="polling_rate",
                write_succeeded=True,
                write_error=None,
                verify_matched=True,
            ),
        ),
        before_restore_point_id="rp_before_test",
        completed_at="2026-05-24T19:05:30Z",
    )


class _FakeService:
    """Stand-in for RestorePointService recording capture + restore calls."""

    def __init__(
        self,
        *,
        valid: Optional[list[RestorePoint]] = None,
        skipped: Optional[list[SkippedFile]] = None,
        restore_result: Optional[RestoreResult] = None,
        restore_raises: Optional[Exception] = None,
        preview: Optional[RestorePreview] = None,
        preview_raises: Optional[Exception] = None,
        delete_returns: bool = True,
    ) -> None:
        self._valid = valid or []
        self._skipped = skipped or []
        self._restore_result = restore_result or _result()
        self._restore_raises = restore_raises
        self._preview = preview
        self._preview_raises = preview_raises
        self._delete_returns = delete_returns
        # Private-but-tested: the screen uses ``service._store.load(rp_id)``
        # for the detail view to avoid pulling the whole list on every nav.
        self._store = MagicMock()
        self._store.load.side_effect = self._fake_load
        self.calls: list[tuple[str, tuple, dict]] = []

    def _fake_load(self, rp_id: str) -> RestorePoint:
        for rp in self._valid:
            if rp.id == rp_id:
                return rp
        raise FileNotFoundError(rp_id)

    def list_with_skipped(self):
        self.calls.append(("list_with_skipped", (), {}))
        return list(self._valid), list(self._skipped)

    def restore(self, prepared: PreparedRestore, *, acknowledge_identity_unknown=False, presence_guard=None):
        self.calls.append(
            (
                "restore",
                (prepared.restore_point_id,),
                {
                    "acknowledge_identity_unknown": acknowledge_identity_unknown,
                },
            )
        )
        if self._restore_raises is not None:
            raise self._restore_raises
        return self._restore_result

    def delete(self, rp_id: str) -> bool:
        self.calls.append(("delete", (rp_id,), {}))
        return self._delete_returns

    def compute_restore_preview(self, rp_id: str) -> RestorePreview:
        self.calls.append(("compute_restore_preview", (rp_id,), {}))
        if self._preview_raises is not None:
            raise self._preview_raises
        if self._preview is None:
            # Default: no-op preview so existing tests that didn't pass one
            # in still render an empty modal without surprises. New tests
            # injecting a preview get exactly the shape they configured.
            return RestorePreview(
                fields=(),
                fields_changing=0,
                fields_unchanged=0,
                fields_unreadable=0,
            )
        return self._preview

    def prepare_restore(self, rp_id: str) -> PreparedRestore:
        self.calls.append(("prepare_restore", (rp_id,), {}))
        if self._preview_raises is not None:
            raise self._preview_raises
        rp = self._fake_load(rp_id)
        preview = self.compute_restore_preview(rp_id)
        return PreparedRestore.from_restore_point(rp, preview=preview)


def _shell_with(
    service: Optional[_FakeService],
    *,
    screen_state: Optional[screen.RestorePointsScreenState] = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        restore_point_service=service,
        restore_points_screen_state=screen_state,
        edited_profile=1,
        COLORS={
            "accent": (1, 1, 1, 1),
            "muted": (2, 2, 2, 2),
            "warn": (3, 3, 3, 3),
            "good": (4, 4, 4, 4),
            "text": (5, 5, 5, 5),
        },
        rebuild_current_screen=MagicMock(),
        _hid_available_or_refuse=lambda: True,
    )


def _acknowledge_identity(shell) -> None:
    """Fixture: explicitly check the reviewed confirmation before its deferred job."""
    state = shell.restore_points_screen_state
    previous_view = state.view
    state.view = screen.VIEW_CONFIRM
    screen._on_identity_ack_changed(
        shell, True, state.prepared_restore,
        (state.presence_key, state.presence_generation),
    )
    state.view = previous_view


class _FakeContextManager:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _FakePopupContextManager:
    def __init__(self, owner: "_PatchedScreen") -> None:
        self._owner = owner

    def __enter__(self):
        self._owner._popup_depth += 1
        return self

    def __exit__(self, *_args):
        self._owner._popup_depth -= 1
        return False


def _FakeChildWindow(*_args, **_kw):
    return _FakeContextManager()


def _FakeGroup(*_args, **_kw):
    return _FakeContextManager()


class _PatchedScreen:
    """Context manager that captures DPG calls + button callbacks."""

    def __init__(self, shell) -> None:
        self.shell = shell
        self.values: dict[str, object] = {}
        self.calls: list[tuple[str, tuple, dict]] = []
        self.buttons: list[dict] = []
        self.checkboxes: list[dict] = []
        self.child_windows: list[dict] = []
        self.tables: list[dict] = []
        self.table_columns: list[dict] = []
        self.windows: list[dict] = []
        self.popups: list[dict] = []
        self.deleted_items: list[object] = []
        self._popup_depth = 0
        self._cm = None

    def __enter__(self) -> "_PatchedScreen":
        def record(name):
            def _fn(*args, **kw):
                self.calls.append((name, args, kw))
                if name == "add_button":
                    kw["_in_popup"] = self._popup_depth > 0
                    self.buttons.append(kw)
                elif name == "add_checkbox":
                    self.checkboxes.append(kw)
                elif name == "add_table_column":
                    self.table_columns.append(kw)
                return kw.get("tag", name)
            return _fn

        def record_child_window(*args, **kw):
            self.calls.append(("child_window", args, kw))
            self.child_windows.append(kw)
            return _FakeContextManager()

        def record_table(*args, **kw):
            self.calls.append(("table", args, kw))
            self.tables.append(kw)
            return _FakeContextManager()

        def record_table_row(*args, **kw):
            self.calls.append(("table_row", args, kw))
            return _FakeContextManager()

        def record_window(*args, **kw):
            self.calls.append(("window", args, kw))
            self.windows.append(kw)
            return _FakeContextManager()

        def record_popup(*args, **kw):
            self.calls.append(("popup", args, kw))
            self.popups.append(
                {
                    "parent": args[0] if args else kw.get("parent"),
                    **kw,
                }
            )
            return _FakePopupContextManager(self)

        def record_delete_item(item, **kw):
            self.calls.append(("delete_item", (item,), kw))
            self.deleted_items.append(item)

        def set_value(tag, value):
            self.values[tag] = value

        # The list view renders a dpg.table inside a card(). The
        # screen module, components.py, and typography.py all do
        # ``import dearpygui.dearpygui as dpg`` — the SAME module object — so
        # patching its attributes here routes card()/section_title()/the table
        # family through this recorder too (no separate components/typography
        # patch needed). bind_item_theme is stubbed because card()'s theme bind
        # may fire if a prior test left components._CARD_THEME set.
        self._cm = patch.multiple(
            "zd_app.ui.screens.restore_points.dpg",
            add_text=record("add_text"),
            add_spacer=record("add_spacer"),
            add_button=record("add_button"),
            add_checkbox=record("add_checkbox"),
            add_progress_bar=record("add_progress_bar"),
            add_table_column=record("add_table_column"),
            child_window=record_child_window,
            table=record_table,
            table_row=record_table_row,
            group=_FakeGroup,
            window=record_window,
            popup=record_popup,
            delete_item=record_delete_item,
            set_value=set_value,
            bind_item_theme=lambda *_a, **_kw: None,
            does_item_exist=lambda *_a, **_kw: True,
            get_item_info=lambda *_a, **_kw: {"handlers": None},
            get_frame_count=lambda: 0,
            set_frame_callback=record("set_frame_callback"),
        )
        self._cm.__enter__()
        return self

    def __exit__(self, *exc):
        if self._cm is not None:
            self._cm.__exit__(*exc)
        return False

    def build(self) -> None:
        screen.build(self.shell, parent="content_region")

    def button_tags(self) -> list[str]:
        return [kw.get("tag") for kw in self.buttons]

    def text_strings(self) -> list[str]:
        result: list[str] = []
        for fn, args, kw in self.calls:
            if fn == "add_text":
                if args:
                    result.append(str(args[0]))
                elif "default_value" in kw:
                    result.append(str(kw["default_value"]))
        return result


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class UnavailableServiceTests(unittest.TestCase):
    def test_renders_unavailable_text_when_service_is_none(self) -> None:
        shell = _shell_with(None)
        with _PatchedScreen(shell) as ps:
            ps.build()
        all_text = " ".join(ps.text_strings())
        self.assertIn("unavailable", all_text.lower())


class ListViewTests(unittest.TestCase):
    def test_empty_state_renders_empty_copy(self) -> None:
        service = _FakeService(valid=[], skipped=[])
        shell = _shell_with(service)
        with _PatchedScreen(shell) as ps:
            ps.build()
        all_text = " ".join(ps.text_strings())
        self.assertIn("No restore points yet", all_text)
        # The empty state must NEVER claim factory backups (per the forbidden-phrase policy
        # — the deny "they are not factory backups" copy is allowed
        # precisely because it denies, but the test just checks the
        # well-formed empty-state copy is the one we render).
        self.assertIn("not factory backups", all_text)

    def test_skipped_footer_renders_when_only_skipped_files(self) -> None:
        skipped = [
            SkippedFile(path="C:/temp/rp_bad_1.json", error="corrupt"),
            SkippedFile(path="C:/temp/rp_bad_2.json", error="schema"),
        ]
        service = _FakeService(valid=[], skipped=skipped)
        shell = _shell_with(service)
        with _PatchedScreen(shell) as ps:
            ps.build()
        button_tags = ps.button_tags()
        all_text = " ".join(ps.text_strings())
        self.assertIn(screen.TAG_LIST_SKIPPED_TOGGLE, button_tags)
        self.assertIn("2 restore point(s) could not be read", all_text)

    def test_list_row_renders_rp_metadata(self) -> None:
        rp = _rp()
        service = _FakeService(valid=[rp])
        shell = _shell_with(service)
        with _PatchedScreen(shell) as ps:
            ps.build()
        all_text = " ".join(ps.text_strings())
        self.assertIn(rp.title, all_text)
        self.assertIn(local_time(rp.created_at), all_text)
        self.assertIn("Profile 1  Before Safe Import", all_text)
        self.assertIn("8 / 13 fields", all_text)
        self.assertIn("Never restored", all_text)

    def test_list_row_coverage_chip_preserves_counts_and_color_cues(self) -> None:
        partial = _rp(id="rp_partial", title="Partial coverage")
        full = replace(
            _rp(id="rp_full", title="Full coverage"),
            coverage=replace(
                _coverage(),
                captured_supported_count=13,
                total_supported_count=13,
            ),
        )
        service = _FakeService(valid=[partial, full])
        shell = _shell_with(service)
        with _PatchedScreen(shell) as ps:
            ps.build()
        coverage_calls = {}
        for fn, args, kw in ps.calls:
            if fn == "add_text" and args and " / " in str(args[0]):
                coverage_calls[str(args[0])] = kw
        self.assertEqual(
            coverage_calls["8 / 13 fields"].get("color"),
            shell.COLORS["warn"],
        )
        self.assertEqual(
            coverage_calls["13 / 13 fields"].get("color"),
            shell.COLORS["good"],
        )

    def test_list_hides_routine_auto_captures_by_default_and_shows_count(self) -> None:
        routine_1 = _rp(
            id="rp_routine_1",
            title="Routine connect 1",
            trigger_type="first_readable_connect",
        )
        manual = _rp(
            id="rp_manual",
            title="Manual checkpoint",
            trigger_type="manual",
        )
        routine_2 = _rp(
            id="rp_routine_2",
            title="Routine connect 2",
            trigger_type="first_readable_connect",
        )
        service = _FakeService(valid=[routine_1, manual, routine_2])
        shell = _shell_with(service)
        with _PatchedScreen(shell) as ps:
            ps.build()
        all_text = " ".join(ps.text_strings())
        self.assertIn("Manual checkpoint", all_text)
        self.assertNotIn("Routine connect 1", all_text)
        self.assertNotIn("Routine connect 2", all_text)
        self.assertIn("2 routine auto-captures hidden", all_text)
        self.assertIn(screen.TAG_LIST_ROUTINE_TOGGLE, ps.button_tags())
        self.assertIn("Show all", [kw.get("label") for kw in ps.buttons])
        self.assertEqual(
            len([call for call in ps.calls if call[0] == "table_row"]),
            1,
        )

    def test_list_keeps_meaningful_restore_points_visible_when_routine_hidden(self) -> None:
        meaningful = [
            _rp(id="rp_manual", title="Manual RP", trigger_type="manual"),
            _rp(
                id="rp_before_restore",
                title="Before restore RP",
                trigger_type="before_restore",
            ),
            _rp(
                id="rp_safe_import",
                title="Before Safe Import RP",
                trigger_type="before_safe_import_apply",
            ),
            _rp(
                id="rp_profile_apply",
                title="Before profile apply RP",
                trigger_type="before_profile_apply_with_device_settings",
            ),
            _rp(
                id="rp_manual_write",
                title="Before manual write RP",
                trigger_type="before_manual_device_setting_write",
            ),
        ]
        routine = _rp(
            id="rp_routine",
            title="Routine connect",
            trigger_type="first_readable_connect",
        )
        service = _FakeService(valid=[routine, *meaningful])
        shell = _shell_with(service)
        with _PatchedScreen(shell) as ps:
            ps.build()
        all_text = " ".join(ps.text_strings())
        for rp in meaningful:
            self.assertIn(rp.title, all_text)
        self.assertNotIn("Routine connect", all_text)
        self.assertEqual(
            len([call for call in ps.calls if call[0] == "table_row"]),
            len(meaningful),
        )

    def test_routine_toggle_reveals_all_restore_points(self) -> None:
        routine_1 = _rp(
            id="rp_routine_1",
            title="Routine connect 1",
            trigger_type="first_readable_connect",
        )
        manual = _rp(
            id="rp_manual",
            title="Manual checkpoint",
            trigger_type="manual",
        )
        routine_2 = _rp(
            id="rp_routine_2",
            title="Routine connect 2",
            trigger_type="first_readable_connect",
        )
        service = _FakeService(valid=[routine_1, manual, routine_2])
        shell = _shell_with(service)
        with _PatchedScreen(shell) as ps:
            ps.build()
            toggle = next(
                kw for kw in ps.buttons
                if kw.get("tag") == screen.TAG_LIST_ROUTINE_TOGGLE
            )
            toggle["callback"](42, None, None)
        state = shell.restore_points_screen_state
        self.assertFalse(state.hide_routine_captures)
        shell.rebuild_current_screen.assert_called_once()

        with _PatchedScreen(shell) as ps:
            ps.build()
        all_text = " ".join(ps.text_strings())
        self.assertIn("Routine connect 1", all_text)
        self.assertIn("Routine connect 2", all_text)
        self.assertIn("Manual checkpoint", all_text)
        self.assertIn("Hide routine", [kw.get("label") for kw in ps.buttons])
        self.assertEqual(
            len([call for call in ps.calls if call[0] == "table_row"]),
            3,
        )

    def test_all_routine_restore_points_show_count_not_empty_state(self) -> None:
        service = _FakeService(
            valid=[
                _rp(
                    id=f"rp_routine_{i}",
                    title=f"Routine connect {i}",
                    trigger_type="first_readable_connect",
                )
                for i in range(3)
            ]
        )
        shell = _shell_with(service)
        with _PatchedScreen(shell) as ps:
            ps.build()
        all_text = " ".join(ps.text_strings())
        self.assertIn("3 routine auto-captures hidden", all_text)
        self.assertNotIn("No restore points yet", all_text)
        self.assertEqual(len(ps.tables), 0)

    def test_refresh_button_rebuilds_screen(self) -> None:
        service = _FakeService(valid=[])
        shell = _shell_with(service)
        with _PatchedScreen(shell) as ps:
            ps.build()
            for kw in ps.buttons:
                if kw.get("tag") == screen.TAG_LIST_REFRESH_BUTTON:
                    kw["callback"]()
                    break
        shell.rebuild_current_screen.assert_called_once()

    def test_list_footer_contains_short_claim_boundary(self) -> None:
        service = _FakeService(valid=[_rp()])
        shell = _shell_with(service)
        with _PatchedScreen(shell) as ps:
            ps.build()
        all_text = " ".join(ps.text_strings())
        self.assertIn(CLAIM_BOUNDARY_SHORT_UI, all_text)


class ManualSaveButtonTests(unittest.TestCase):
    """The manual "Save Restore Point" capture button.

    Relocated here from Diagnostics (operator decision 2026-06-21): this is
    the app's ONLY manual-capture entry point, and the list empty-state copy
    already tells users they "can save one manually after reading the
    controller." It delegates to ``AppShell.manual_save_restore_point`` (which
    returns the new RP, or ``None`` when it fails / is refused while a HID job
    is in flight) and surfaces the outcome in the screen's status line.
    """

    def setUp(self) -> None:
        from zd_app import i18n

        i18n._loaded.clear()
        i18n._reverse_en.clear()
        i18n.set_locale("en")

    def _shell(self, service, *, capture_return):
        shell = _shell_with(service)
        shell.current_screen = "restore_points"

        def save(on_done):
            on_done(capture_return)
            return True

        shell.manual_save_restore_point = MagicMock(side_effect=save)
        return shell

    def test_manual_save_button_renders_in_list_view(self) -> None:
        service = _FakeService(valid=[_rp()])
        shell = self._shell(service, capture_return=_rp())
        with _PatchedScreen(shell) as ps:
            ps.build()
        self.assertIn(screen.TAG_LIST_MANUAL_SAVE_BUTTON, ps.button_tags())

    def test_manual_save_success_captures_rebuilds_and_reports(self) -> None:
        from zd_app import i18n

        service = _FakeService(valid=[])
        shell = self._shell(service, capture_return=_rp(id="rp_manual_new"))
        with _PatchedScreen(shell) as ps:
            ps.build()
            for kw in ps.buttons:
                if kw.get("tag") == screen.TAG_LIST_MANUAL_SAVE_BUTTON:
                    kw["callback"]()
                    break
        shell.manual_save_restore_point.assert_called_once()
        shell.rebuild_current_screen.assert_called_once()
        state = shell.restore_points_screen_state
        self.assertEqual(state.status_kind, "info")
        self.assertEqual(state.status_text, i18n.t("restore_points.manual.success"))

    def test_manual_save_while_busy_leaves_the_reason_to_the_footer(self) -> None:
        shell = self._shell(_FakeService(valid=[]), capture_return=None)
        shell.manual_save_restore_point = lambda _on_done: False
        screen._ensure_state(shell).status_text = "Saved"
        screen._on_manual_save(shell)
        self.assertEqual(shell.restore_points_screen_state.status_text, "")
        shell.rebuild_current_screen.assert_called_once()

    def test_manual_save_failure_sets_warn_status(self) -> None:
        service = _FakeService(valid=[])
        shell = self._shell(service, capture_return=None)
        with _PatchedScreen(shell) as ps:
            ps.build()
            for kw in ps.buttons:
                if kw.get("tag") == screen.TAG_LIST_MANUAL_SAVE_BUTTON:
                    kw["callback"]()
                    break
        shell.manual_save_restore_point.assert_called_once()
        shell.rebuild_current_screen.assert_called_once()
        state = shell.restore_points_screen_state
        self.assertEqual(state.status_kind, "warn")
        self.assertIn("Could not save", state.status_text)


class DetailViewTests(unittest.TestCase):
    def _open_detail(self, service: _FakeService, rp_id: str) -> _PatchedScreen:
        state = screen.RestorePointsScreenState(
            view=screen.VIEW_DETAIL, selected_rp_id=rp_id
        )
        shell = _shell_with(service, screen_state=state)
        ps = _PatchedScreen(shell).__enter__()
        ps.build()
        return ps

    def test_detail_view_renders_verbatim_claim_boundary(self) -> None:
        rp = _rp()
        service = _FakeService(valid=[rp])
        ps = self._open_detail(service, rp.id)
        try:
            all_text = " ".join(ps.text_strings())
        finally:
            ps.__exit__(None, None, None)
        self.assertIn(CLAIM_BOUNDARY_PARAGRAPH, all_text)

    def test_detail_view_renders_restore_button(self) -> None:
        rp = _rp()
        service = _FakeService(valid=[rp])
        ps = self._open_detail(service, rp.id)
        try:
            tags = ps.button_tags()
        finally:
            ps.__exit__(None, None, None)
        self.assertIn(screen.TAG_DETAIL_RESTORE_BUTTON, tags)
        self.assertIn(screen.TAG_DETAIL_EXPORT_BUTTON, tags)
        self.assertIn(screen.TAG_DETAIL_BACK_BUTTON, tags)


class ConfirmViewTests(unittest.TestCase):
    def _open_confirm(self, service: _FakeService, rp_id: str) -> _PatchedScreen:
        state = screen.RestorePointsScreenState(
            view=screen.VIEW_CONFIRM, selected_rp_id=rp_id
        )
        shell = _shell_with(service, screen_state=state)
        ps = _PatchedScreen(shell).__enter__()
        ps.build()
        return ps

    def test_confirm_view_renders_3_way_buttons(self) -> None:
        rp = _rp()
        service = _FakeService(valid=[rp])
        ps = self._open_confirm(service, rp.id)
        try:
            tags = ps.button_tags()
        finally:
            ps.__exit__(None, None, None)
        self.assertIn(screen.TAG_CONFIRM_RESTORE_BUTTON, tags)
        self.assertIn(screen.TAG_CONFIRM_VIEW_BUTTON, tags)
        self.assertIn(screen.TAG_CONFIRM_CANCEL_BUTTON, tags)

    def test_identity_warning_is_unchecked_and_blocks_callback_and_direct_execution(self):
        for invalid in (False, None, "true", "false", 1, 0, object()):
            with self.subTest(ack=repr(invalid)):
                rp = _rp()
                service = _FakeService(valid=[rp])
                ps = self._open_confirm(service, rp.id)
                try:
                    state = ps.shell.restore_points_screen_state
                    checkbox = next(x for x in ps.checkboxes if x.get("tag") == screen.TAG_CONFIRM_IDENTITY_ACK)
                    button = next(x for x in ps.buttons if x.get("tag") == screen.TAG_CONFIRM_RESTORE_BUTTON)
                    self.assertFalse(checkbox["default_value"])
                    self.assertFalse(button["enabled"])
                    self.assertIn("cannot confirm", " ".join(ps.text_strings()))
                    self.assertIn("connected compatible controller", checkbox["label"])
                    checkbox["callback"](screen.TAG_CONFIRM_IDENTITY_ACK, invalid, None)
                    screen._on_confirm_restore(ps.shell)
                    self.assertEqual(state.view, screen.VIEW_CONFIRM)
                    self.assertEqual(state.status_text, i18n.t("restore_points.confirm.identity_unknown_ack_required"))
                    state.view = screen.VIEW_IN_PROGRESS
                    screen._execute_restore(ps.shell)
                    self.assertEqual(state.view, screen.VIEW_CONFIRM)
                    self.assertEqual([c for c in service.calls if c[0] == "restore"], [])
                finally:
                    ps.__exit__(None, None, None)

    def test_acknowledgement_survives_only_same_confirmation_redraw(self):
        service = _FakeService(valid=[_rp()])
        ps = self._open_confirm(service, _rp().id)
        try:
            _acknowledge_identity(ps.shell)
            state = ps.shell.restore_points_screen_state
            prepared = state.prepared_restore
            ps.build()
            self.assertIs(state.prepared_restore, prepared)
            self.assertTrue(state.identity_unknown_acknowledged)
            self.assertTrue(next(x for x in reversed(ps.buttons) if x.get("tag") == screen.TAG_CONFIRM_RESTORE_BUTTON)["enabled"])
            state.prepared_restore = replace(prepared)
            ps.build()
            self.assertFalse(state.identity_unknown_acknowledged)
            self.assertFalse(next(x for x in reversed(ps.buttons) if x.get("tag") == screen.TAG_CONFIRM_RESTORE_BUTTON)["enabled"])
        finally:
            ps.__exit__(None, None, None)

    def test_unchecking_disables_restore(self):
        rp = _rp()
        ps = self._open_confirm(_FakeService(valid=[rp]), rp.id)
        try:
            state = ps.shell.restore_points_screen_state
            [identity] = ps.checkboxes
            for ticked in (True, False):
                identity["callback"]("unused", ticked, None)
                ps.build()
                self.assertIs(state.identity_unknown_acknowledged, ticked)
                self.assertIs(next(x for x in reversed(ps.buttons) if x.get("tag") == screen.TAG_CONFIRM_RESTORE_BUTTON)["enabled"], ticked)
        finally:
            ps.__exit__(None, None, None)

    def test_an_old_checkbox_callback_cannot_acknowledge_replacement_payload(self):
        rp = _rp()
        service = _FakeService(valid=[rp])
        ps = self._open_confirm(service, rp.id)
        try:
            state = ps.shell.restore_points_screen_state
            [old] = ps.checkboxes
            state.prepared_restore = replace(state.prepared_restore)
            old["callback"]("unused", True, None)
            self.assertFalse(state.identity_unknown_acknowledged)
        finally:
            ps.__exit__(None, None, None)

    def test_presence_generation_change_clears_identity_acknowledgement(self):
        service = _FakeService(valid=[_rp()])
        ps = self._open_confirm(service, _rp().id)
        try:
            _acknowledge_identity(ps.shell)
            state = ps.shell.restore_points_screen_state
            state.presence_generation = 1
            screen._on_confirm_restore(ps.shell)
            self.assertFalse(state.identity_unknown_acknowledged)
            self.assertEqual(state.view, screen.VIEW_CONFIRM)
            self.assertEqual([c for c in service.calls if c[0] == "restore"], [])
        finally:
            ps.__exit__(None, None, None)

    def test_cancel_clears_acknowledgement_and_deferred_callback_cannot_restore(self):
        service = _FakeService(valid=[_rp()])
        ps = self._open_confirm(service, _rp().id)
        try:
            _acknowledge_identity(ps.shell)
            screen._on_confirm_restore(ps.shell)
            state = ps.shell.restore_points_screen_state
            self.assertEqual(state.view, screen.VIEW_IN_PROGRESS)
            screen._on_back_to_detail(ps.shell)
            screen._execute_restore(ps.shell)
            self.assertFalse(state.identity_unknown_acknowledged)
            self.assertIsNone(state.prepared_restore)
            self.assertEqual(state.view, screen.VIEW_DETAIL)
            self.assertEqual([c for c in service.calls if c[0] == "restore"], [])
        finally:
            ps.__exit__(None, None, None)

    def test_stale_session_withdraws_the_acknowledgement_without_repreparing(self):
        class SessionService(_FakeService):
            current = True

            def prepared_session_matches_cached(self, prepared):
                return self.current

        rp = _rp()
        service = SessionService(valid=[rp])
        ps = self._open_confirm(service, rp.id)
        try:
            _acknowledge_identity(ps.shell)
            state = ps.shell.restore_points_screen_state
            before = len([c for c in service.calls if c[0] == "prepare_restore"])
            service.current = False
            self.assertTrue(screen.invalidate_if_session_changed(ps.shell))
            self.assertFalse(screen.invalidate_if_session_changed(ps.shell))
            self.assertIsNone(state.prepared_restore)
            self.assertFalse(state.identity_unknown_acknowledged)
            self.assertEqual(state.view, screen.VIEW_DETAIL)
            self.assertEqual(state.status_text, i18n.t("restore_points.confirm.connection_expired"))
            ps.build()
            self.assertIn(i18n.t("restore_points.confirm.connection_expired"), ps.text_strings())
            self.assertEqual(len([c for c in service.calls if c[0] == "prepare_restore"]), before)
        finally:
            ps.__exit__(None, None, None)

    def test_a_preview_is_read_again_once_something_was_sent(self):
        self._is_read_again(SimpleNamespace(last_setting_sent_at=12.5))

    def test_a_preview_is_read_again_once_something_else_was_read(self):
        self._is_read_again(SimpleNamespace(answers_changed=1))

    def _is_read_again(self, after):
        service = _FakeService(valid=[_rp()])
        ps = self._open_confirm(service, _rp().id)
        try:
            shell, state = ps.shell, ps.shell.restore_points_screen_state
            _acknowledge_identity(shell)
            first = state.prepared_restore
            self.assertFalse(screen.invalidate_if_session_changed(shell))
            shell.settings_service = after
            shell.hid_busy = True  # It's still being sent.
            self.assertFalse(screen.invalidate_if_session_changed(shell))
            shell.hid_busy = False
            self.assertTrue(screen.invalidate_if_session_changed(shell))
            self.assertEqual(state.view, screen.VIEW_CONFIRM)
            ps.build()
            self.assertIsNotNone(state.prepared_restore)
            self.assertIsNot(state.prepared_restore, first)
            self.assertFalse(state.identity_unknown_acknowledged)
            self.assertFalse(screen.invalidate_if_session_changed(shell))
        finally:
            ps.__exit__(None, None, None)

    def test_session_expiry_while_preparing_returns_to_detail_with_read_recovery(self):
        from zd_app.services.restore_point_service import ControllerPresenceChangedError

        rp = _rp()
        service = _FakeService(
            valid=[rp],
            preview_raises=ControllerPresenceChangedError(writes_may_have_occurred=False),
        )
        ps = self._open_confirm(service, rp.id)
        try:
            state = ps.shell.restore_points_screen_state
            self.assertEqual(state.view, screen.VIEW_DETAIL)
            self.assertIsNone(state.prepared_restore)
            self.assertFalse(state.identity_unknown_acknowledged)
            self.assertIn(i18n.t("restore_points.confirm.connection_expired"), ps.text_strings())
            self.assertNotIn(screen.TAG_CONFIRM_RESTORE_BUTTON, ps.button_tags())
        finally:
            ps.__exit__(None, None, None)

    def _timed_out_shell_state(self, shell, *, swapped=False):
        shell.write_timeout_message = lambda key, generation, **_kwargs: (
            None if swapped else "timed out"
        )
        state = shell.restore_points_screen_state
        state.presence_key = ("connected", "zd_ultimate_legend", "controller-a")
        state.presence_generation = 1
        return state

    def test_write_timeout_while_preparing_does_not_claim_a_controller_swap(self):
        from zd_app.services.restore_point_service import ControllerPresenceChangedError

        rp = _rp()
        for swapped, key in (
            (False, "apply.read.not_responding"),
            (True, "restore_points.confirm.connection_expired"),
        ):
            with self.subTest(swapped=swapped):
                shell = _shell_with(
                    _FakeService(
                        valid=[rp],
                        preview_raises=ControllerPresenceChangedError(
                            writes_may_have_occurred=False
                        ),
                    ),
                    screen_state=screen.RestorePointsScreenState(
                        view=screen.VIEW_CONFIRM, selected_rp_id=rp.id
                    ),
                )
                state = self._timed_out_shell_state(shell, swapped=swapped)
                with _PatchedScreen(shell) as ps:
                    ps.build()
                    self.assertIn(i18n.t(key), ps.text_strings())
                self.assertEqual(state.status_text, i18n.t(key))
                self.assertEqual(state.view, screen.VIEW_DETAIL)

    def test_write_timeout_behind_an_open_preview_does_not_claim_a_swap(self):
        class SessionService(_FakeService):
            current = True

            def prepared_session_matches_cached(self, prepared):
                return self.current

        rp = _rp()
        for execute in (False, True):
            with self.subTest(execute=execute):
                service = SessionService(valid=[rp])
                ps = self._open_confirm(service, rp.id)
                try:
                    state = self._timed_out_shell_state(ps.shell)
                    _acknowledge_identity(ps.shell)
                    service.current = False
                    if execute:
                        state.view = screen.VIEW_IN_PROGRESS
                        screen._execute_restore(ps.shell)
                    else:
                        self.assertTrue(screen.invalidate_if_session_changed(ps.shell))
                    self.assertEqual(
                        state.status_text, i18n.t("apply.read.not_responding")
                    )
                    self.assertEqual([c for c in service.calls if c[0] == "restore"], [])
                finally:
                    ps.__exit__(None, None, None)

    def test_confirm_restore_button_transitions_to_in_progress(self) -> None:
        rp = _rp()
        service = _FakeService(valid=[rp])
        ps = self._open_confirm(service, rp.id)
        try:
            _acknowledge_identity(ps.shell)
            for kw in ps.buttons:
                if kw.get("tag") == screen.TAG_CONFIRM_RESTORE_BUTTON:
                    kw["callback"]()
                    break
        finally:
            ps.__exit__(None, None, None)
        state = ps.shell.restore_points_screen_state
        self.assertEqual(state.view, screen.VIEW_IN_PROGRESS)
        ps.shell.rebuild_current_screen.assert_called()

    def test_selection_change_invalidates_prepared_restore_before_write(self) -> None:
        first = _rp(id="rp_20260524_190355_000001")
        second = _rp(id="rp_20260524_190355_000002")
        service = _FakeService(valid=[first, second])
        ps = self._open_confirm(service, first.id)
        try:
            _acknowledge_identity(ps.shell)
            screen._on_confirm_restore(ps.shell)
            state = ps.shell.restore_points_screen_state
            self.assertEqual(state.view, screen.VIEW_IN_PROGRESS)
            state.selected_rp_id = second.id
            screen._execute_restore(ps.shell)
        finally:
            ps.__exit__(None, None, None)

        self.assertEqual(state.view, screen.VIEW_CONFIRM)
        self.assertIsNone(state.prepared_restore)
        self.assertEqual(
            [call for call in service.calls if call[0] == "restore"],
            [],
        )

    def test_confirm_cancel_returns_to_detail(self) -> None:
        rp = _rp()
        service = _FakeService(valid=[rp])
        ps = self._open_confirm(service, rp.id)
        try:
            for kw in ps.buttons:
                if kw.get("tag") == screen.TAG_CONFIRM_CANCEL_BUTTON:
                    kw["callback"]()
                    break
        finally:
            ps.__exit__(None, None, None)
        state = ps.shell.restore_points_screen_state
        self.assertEqual(state.view, screen.VIEW_DETAIL)

    def test_confirm_preview_renders_heading_and_changing_fields(self) -> None:
        """Pre-restore preview: the CONFIRM modal now renders a
        "What this restore will change:" section showing every field
        where the captured snapshot differs from the live device. Fixes
        the asymmetry with the restore-result-enrichment result-page render —
        BEFORE the restore, the user can now see what's about to change.
        """
        rp = _rp()
        preview = RestorePreview(
            fields=(
                RestoreFieldDelta(
                    field_name="step_size",
                    will_change=True,
                    current_value="75",
                    target_value="128",
                ),
                RestoreFieldDelta(
                    field_name="polling_rate",
                    will_change=True,
                    current_value="8000 Hz",
                    target_value="1000 Hz",
                ),
            ),
            fields_changing=2,
            fields_unchanged=0,
            fields_unreadable=0,
        )
        service = _FakeService(valid=[rp], preview=preview)
        ps = self._open_confirm(service, rp.id)
        try:
            all_text = " ".join(ps.text_strings())
        finally:
            ps.__exit__(None, None, None)
        self.assertIn("What this restore will change", all_text)
        self.assertIn("step_size: 75 → 128", all_text)
        self.assertIn("polling_rate: 8000 Hz → 1000 Hz", all_text)

    def test_confirm_preview_omits_unchanged_fields(self) -> None:
        """The preview lists only changing fields — unchanged ones are
        suppressed to keep the modal short. The user can still trust the
        absence of a row to mean "unchanged" (vs. the result page, which
        shows every attempted field including the matches).
        """
        rp = _rp()
        preview = RestorePreview(
            fields=(
                RestoreFieldDelta(
                    field_name="step_size",
                    will_change=True,
                    current_value="75",
                    target_value="128",
                ),
                RestoreFieldDelta(
                    field_name="polling_rate",
                    will_change=False,
                    current_value="1000 Hz",
                    target_value="1000 Hz",
                ),
            ),
            fields_changing=1,
            fields_unchanged=1,
            fields_unreadable=0,
        )
        service = _FakeService(valid=[rp], preview=preview)
        ps = self._open_confirm(service, rp.id)
        try:
            all_text = " ".join(ps.text_strings())
        finally:
            ps.__exit__(None, None, None)
        self.assertIn("step_size: 75 → 128", all_text)
        # polling_rate is unchanged — must NOT render as a delta line.
        # (It may incidentally appear elsewhere in the modal copy, so the
        # specific check is that the "→" arrow isn't beside it.)
        self.assertNotIn("polling_rate: ", all_text)

    def test_confirm_preview_renders_unreadable_note_when_present(self) -> None:
        """When ``fields_unreadable > 0``, the modal appends a small note
        explaining the device couldn't be read for that many fields —
        they'll still be restored, but the user won't see the diff.
        """
        rp = _rp()
        preview = RestorePreview(
            fields=(
                RestoreFieldDelta(
                    field_name="polling_rate",
                    will_change=False,
                    current_value=None,
                    target_value="1000 Hz",
                    note=(
                        "device read failed: TimeoutError: "
                        "HID read timed out after 967ms"
                    ),
                ),
                RestoreFieldDelta(
                    field_name="step_size",
                    will_change=True,
                    current_value="75",
                    target_value="128",
                ),
            ),
            fields_changing=1,
            fields_unchanged=0,
            fields_unreadable=1,
        )
        service = _FakeService(valid=[rp], preview=preview)
        ps = self._open_confirm(service, rp.id)
        try:
            all_text = " ".join(ps.text_strings())
        finally:
            ps.__exit__(None, None, None)
        self.assertIn("1 fields couldn't be read", all_text)
        # The unreadable field itself is NOT rendered as a delta line —
        # it has will_change=False and no current_value to compare against.
        self.assertNotIn("polling_rate: ", all_text)

    def test_confirm_preview_renders_no_op_when_nothing_differs(self) -> None:
        """When the live device matches the captured RP exactly, the
        modal renders the no-op copy so the user knows the restore won't
        actually change anything (can still proceed or cancel).
        """
        rp = _rp()
        preview = RestorePreview(
            fields=(
                RestoreFieldDelta(
                    field_name="polling_rate",
                    will_change=False,
                    current_value="1000 Hz",
                    target_value="1000 Hz",
                ),
            ),
            fields_changing=0,
            fields_unchanged=1,
            fields_unreadable=0,
        )
        service = _FakeService(valid=[rp], preview=preview)
        ps = self._open_confirm(service, rp.id)
        try:
            all_text = " ".join(ps.text_strings())
        finally:
            ps.__exit__(None, None, None)
        self.assertIn("No changes detected", all_text)
        # No-op state must still render the heading so the user knows
        # the preview ran (vs. believing the preview was just missing).
        self.assertIn("What this restore will change", all_text)

    def test_confirm_preview_swallows_unexpected_service_failure(self) -> None:
        """Defensive: if ``compute_restore_preview`` raises (e.g. store
        load failure mid-build), the CONFIRM modal still renders the
        action buttons so the user can Cancel out. The preview section
        is simply omitted.
        """
        rp = _rp()
        service = _FakeService(
            valid=[rp], preview_raises=RuntimeError("HID brain freeze")
        )
        ps = self._open_confirm(service, rp.id)
        try:
            tags = ps.button_tags()
            all_text = " ".join(ps.text_strings())
        finally:
            ps.__exit__(None, None, None)
        self.assertIn(screen.TAG_CONFIRM_RESTORE_BUTTON, tags)
        self.assertIn(screen.TAG_CONFIRM_CANCEL_BUTTON, tags)
        self.assertNotIn("What this restore will change", all_text)


class WorkerPreviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.first, self.second = _rp(), _rp(id="rp_20260524_190355_9b42df")
        self.service = _FakeService(valid=[self.first, self.second])
        self.state = screen.RestorePointsScreenState(
            view=screen.VIEW_CONFIRM, selected_rp_id=self.first.id
        )
        self.shell = _shell_with(self.service, screen_state=self.state)
        self.shell.current_screen = "restore_points"
        self.shell.hid_busy = False
        self.jobs = []
        self.shell._run_hid_job = self._start

    def _start(self, read, done) -> None:
        self.shell.hid_busy = True
        self.jobs.append((read, done))

    def _answer(self) -> None:
        read, done = self.jobs.pop(0)
        try:
            outcome = read()
        except Exception as exc:  # noqa: BLE001
            outcome = exc
        self.shell.hid_busy = False
        done(outcome)

    def _build(self) -> tuple[list[str], str]:
        with _PatchedScreen(self.shell) as ps:
            ps.build()
        return ps.button_tags(), " ".join(ps.text_strings())

    def test_it_reads_once_the_controller_is_free(self) -> None:
        self.shell.hid_busy = True
        self._build()
        self.assertEqual(self.jobs, [])
        self.assertFalse(screen.can_prepare_now(self.shell))
        self.shell.hid_busy = False
        self.assertTrue(screen.can_prepare_now(self.shell))
        self._build()
        self.assertEqual(len(self.jobs), 1)
        self._answer()
        self._build()
        self.shell.hid_busy = True
        self._build()
        self.shell.hid_busy = False
        self.assertFalse(screen.can_prepare_now(self.shell))

    def test_it_says_that_it_is_reading(self) -> None:
        for _ in range(2):
            tags, text = self._build()
            self.assertEqual(tags, [screen.TAG_CONFIRM_CANCEL_BUTTON])
            self.assertIn(i18n.t("controller.loading"), text)
            self.assertEqual(len(self.jobs), 1)
        self._answer()
        self.shell.rebuild_current_screen.assert_called_once_with()
        self.assertIn(screen.TAG_CONFIRM_RESTORE_BUTTON, self._build()[0])
        self.assertEqual(self.state.prepared_restore.restore_point_id, self.first.id)
        self.assertEqual(self.jobs, [])

    def test_a_failed_one_is_tried_again_only_when_asked(self) -> None:
        self.service._preview_raises = RuntimeError("no answer")
        self._build()
        with self.assertLogs(screen.logger, level="ERROR"):
            self._answer()
        for _ in range(2):
            tags, text = self._build()
            self.assertIn(screen.TAG_CONFIRM_CANCEL_BUTTON, tags)
            self.assertIn(i18n.t("restore_points.confirm.prepare_failed"), text)
            self.assertEqual(self.jobs, [])
        screen._on_back_to_detail(self.shell)
        self.state.view = screen.VIEW_CONFIRM
        self._build()
        self.assertEqual(len(self.jobs), 1)

    def test_one_for_another_restore_point_is_not_used(self) -> None:
        self._build()
        screen._on_back_to_detail(self.shell)
        self.state.view = screen.VIEW_CONFIRM
        self.state.selected_rp_id = self.second.id
        self.assertEqual(self._build()[0], [screen.TAG_CONFIRM_CANCEL_BUTTON])
        self._answer()
        self.assertIsNone(self.state.prepared_restore)
        self._build()
        self._answer()
        self.assertEqual(self.state.prepared_restore.restore_point_id, self.second.id)

    def test_leaving_meanwhile_keeps_the_page_left_for(self) -> None:
        self._build()
        screen._on_back_to_detail(self.shell)
        self._answer()
        self.assertEqual(self.state.view, screen.VIEW_DETAIL)
        self.assertIsNone(self.state.prepared_restore)
        self.assertEqual(self.state.status_text, "")


class InProgressViewTests(unittest.TestCase):
    def test_in_progress_view_renders_spinner_text(self) -> None:
        rp_id = "rp_20260524_190355_000999"
        state = screen.RestorePointsScreenState(
            view=screen.VIEW_IN_PROGRESS, selected_rp_id=rp_id
        )
        service = _FakeService(valid=[_rp(id=rp_id)])
        state.prepared_restore = service.prepare_restore(rp_id)
        shell = _shell_with(service, screen_state=state)
        with _PatchedScreen(shell) as ps:
            ps.build()
        all_text = " ".join(ps.text_strings())
        self.assertIn("Restoring", all_text)

    def test_execute_restore_transitions_to_result_on_success(self) -> None:
        rp_id = "rp_20260524_190355_000999"
        state = screen.RestorePointsScreenState(
            view=screen.VIEW_IN_PROGRESS, selected_rp_id=rp_id
        )
        service = _FakeService(valid=[_rp(id=rp_id)])
        state.prepared_restore = service.prepare_restore(rp_id)
        shell = _shell_with(service, screen_state=state)
        _acknowledge_identity(shell)
        screen._execute_restore(shell)
        self.assertEqual(shell.restore_points_screen_state.view, screen.VIEW_RESULT)
        self.assertIsNotNone(shell.restore_points_screen_state.result)
        self.assertEqual(
            shell.restore_points_screen_state.result.label,
            RestoreResultLabel.VERIFIED,
        )

    def test_execute_restore_pending_consent_refuses_without_calling_service(self) -> None:
        rp_id = "rp_20260524_190355_000999"
        state = screen.RestorePointsScreenState(
            view=screen.VIEW_IN_PROGRESS, selected_rp_id=rp_id
        )
        service = _FakeService(valid=[_rp(id=rp_id)])
        state.prepared_restore = service.prepare_restore(rp_id)
        shell = _shell_with(service, screen_state=state)
        shell._consent_pending_write_allowed_or_refuse = MagicMock(return_value=False)
        _acknowledge_identity(shell)

        screen._execute_restore(shell)

        shell._consent_pending_write_allowed_or_refuse.assert_called_once_with()
        self.assertEqual(shell.restore_points_screen_state.view, screen.VIEW_CONFIRM)
        self.assertEqual(
            shell.restore_points_screen_state.status_text,
            i18n.t("first_run.pending_write_blocked"),
        )
        self.assertEqual(shell.restore_points_screen_state.status_kind, "warn")
        self.assertEqual(
            [call for call in service.calls if call[0] == "restore"],
            [],
        )

    def test_execute_restore_transitions_to_list_on_exception(self) -> None:
        rp_id = "rp_20260524_190355_000999"
        state = screen.RestorePointsScreenState(
            view=screen.VIEW_IN_PROGRESS, selected_rp_id=rp_id
        )
        service = _FakeService(
            valid=[_rp(id=rp_id)],
            restore_raises=RuntimeError("HID timeout"),
        )
        state.prepared_restore = service.prepare_restore(rp_id)
        shell = _shell_with(service, screen_state=state)
        _acknowledge_identity(shell)
        screen._execute_restore(shell)
        self.assertEqual(shell.restore_points_screen_state.view, screen.VIEW_LIST)
        self.assertIn("HID timeout", shell.restore_points_screen_state.status_text)


class ResultViewTests(unittest.TestCase):
    def setUp(self) -> None:
        i18n.set_locale("en")

    def test_result_view_renders_counts_first(self) -> None:
        state = screen.RestorePointsScreenState(
            view=screen.VIEW_RESULT,
            selected_rp_id="rp_test",
            result=_result(),
        )
        service = _FakeService(valid=[_rp(id="rp_test")])
        shell = _shell_with(service, screen_state=state)
        with _PatchedScreen(shell) as ps:
            ps.build()
        all_text = " ".join(ps.text_strings())
        # Per the "Post-restore verification" rule — counts first.
        self.assertIn("Attempted: 3", all_text)
        self.assertIn("Wrote successfully: 3", all_text)
        self.assertIn("Verified matched: 3", all_text)
        self.assertIn("Verified", all_text)  # result header
        self.assertNotIn(i18n.t("restore_points.result.from_before"), all_text)

    def test_a_result_from_before_the_controller_changed_says_so(self) -> None:
        state = screen.RestorePointsScreenState(
            view=screen.VIEW_RESULT, result=_result(), result_is_from_before=True,
        )
        with _PatchedScreen(_shell_with(_FakeService(), screen_state=state)) as ps:
            ps.build()
        self.assertIn(i18n.t("restore_points.result.from_before"), ps.text_strings())

    def test_a_result_says_which_of_the_controllers_profiles_it_was_for(self) -> None:
        state = screen.RestorePointsScreenState(
            view=screen.VIEW_RESULT, result=replace(_result(), controller_profile=3)
        )
        with _PatchedScreen(_shell_with(_FakeService(), screen_state=state)) as ps:
            ps.build()
        self.assertIn("Profile 3", ps.text_strings())

    def test_result_view_renders_sensitivity_downgrade_disclosure(self) -> None:
        from zd_app.i18n import t

        state = screen.RestorePointsScreenState(
            view=screen.VIEW_RESULT,
            selected_rp_id="rp_test",
            result=replace(
                _result(), sensitivity_downgrades=("sens_left",)
            ),
        )
        service = _FakeService(valid=[_rp(id="rp_test")])
        shell = _shell_with(service, screen_state=state)
        with _PatchedScreen(shell) as ps:
            ps.build()
        self.assertIn(t("apply.result.sens_8point_downgraded"), " ".join(ps.text_strings()))

    def test_result_view_names_the_buttons_left_alone(self) -> None:
        state = screen.RestorePointsScreenState(
            view=screen.VIEW_RESULT,
            selected_rp_id="rp_test",
            result=replace(_result(), kept_bindings=("LT", "BACK")),
        )
        shell = _shell_with(_FakeService(valid=[_rp(id="rp_test")]), screen_state=state)
        with _PatchedScreen(shell) as ps:
            ps.build()
        self.assertIn("Left as they are: LT, Back.", " ".join(ps.text_strings()))

    def test_a_restore_that_wrote_nothing_does_not_say_it_failed(self) -> None:
        result = replace(
            _result(),
            label=RestoreResultLabel.RESTORE_FAILED,
            attempted=0,
            fields=(),
            kept_bindings=("A",),
        )
        self.assertEqual(
            screen._result_header_key(result), "restore_points.result.header.nothing_written"
        )
        self.assertEqual(
            screen._result_header_key(replace(result, kept_bindings=())),
            "restore_points.result.header.restore_failed",
        )
        self.assertTrue(replace(result, kept_bindings=(), left_out_curves=("sens_left",)).nothing_written)
        # Nor is there a write to call a success or a failure.
        shell = MagicMock()
        for shown, success in ((result, None), (replace(result, kept_bindings=()), False)):
            screen._record_restore_footer_result(shell, shown)
            self.assertIs(shell._record_settings_apply_result.call_args.args[0], success)

    def test_a_restore_refused_before_sending_says_nothing_was_written(self) -> None:
        refused = replace(
            _result(), label=RestoreResultLabel.RESTORE_FAILED, nothing_sent=True,
        )
        for result in (refused, replace(refused, nothing_sent=False)):
            state = screen.RestorePointsScreenState(
                view=screen.VIEW_RESULT, selected_rp_id="rp_test", result=result
            )
            shell = _shell_with(_FakeService(valid=[_rp(id="rp_test")]), screen_state=state)
            with _PatchedScreen(shell) as ps:
                ps.build()
            shown = " ".join(ps.text_strings())
            self.assertEqual(i18n.t("apply.result.nothing_written") in shown, result.nothing_sent)
            self.assertEqual("Write failed: " in shown, not result.nothing_sent)
            record = MagicMock()
            screen._record_restore_footer_result(record, result)
            self.assertIs(
                record._record_settings_apply_result.call_args.args[0],
                None if result.nothing_sent else False,
            )

    def test_a_curve_is_listed_once(self) -> None:
        rp = _rp(id="rp_test")
        captured = next(field for field in rp.coverage.fields.values() if field.writable)
        coverage = {**rp.coverage.fields, "sensitivity_left": captured}
        rp = replace(
            rp,
            snapshot=replace(rp.snapshot, sensitivity_left_8point=((0, 0),) * 8),
            coverage=replace(rp.coverage, fields=coverage),
        )
        with patch.object(screen, "card"), patch.object(screen, "dpg") as gui:
            screen._build_will_restore_lists(MagicMock(), rp)
        listed = [call.args[0].strip() for call in gui.add_text.call_args_list]
        self.assertIn("sensitivity_left_8point", listed)
        self.assertNotIn("sensitivity_left", listed)

    def test_result_view_renders_both_apply_disclosures(self) -> None:
        state = screen.RestorePointsScreenState(
            view=screen.VIEW_RESULT,
            selected_rp_id="rp_test",
            result=replace(
                _result(),
                sensitivity_downgrades=("sens_left",),
                unverified_writes=("step_size",),
                left_out_curves=("sens_right",),
                missing_before=("button_bindings[A]",),
            ),
        )
        service = _FakeService(valid=[_rp(id="rp_test")])
        shell = _shell_with(service, screen_state=state)
        with _PatchedScreen(shell) as ps:
            ps.build()

        rendered = " ".join(ps.text_strings())
        self.assertIn(i18n.t("apply.result.sens_8point_downgraded"), rendered)
        self.assertIn(i18n.t("apply.result.write_unverified"), rendered)
        self.assertIn(i18n.t("apply.result.sens_curve_left_out"), rendered)
        self.assertIn(
            i18n.t(
                "restore_points.result.before_restore_missing",
                names=verification_field_label("button_bindings[A]"),
            ),
            rendered,
        )

    def test_result_view_renders_each_label_correctly(self) -> None:
        for label, expected_header in (
            (RestoreResultLabel.VERIFIED, "Verified"),
            (RestoreResultLabel.RESTORED_WITH_WARNINGS, "warnings"),
            (RestoreResultLabel.PARTIALLY_RESTORED, "Partially"),
            (RestoreResultLabel.MISMATCH_AFTER_RESTORE, "Mismatch"),
            (RestoreResultLabel.RESTORE_FAILED, "failed"),
        ):
            with self.subTest(label=label):
                result = RestoreResult(
                    label=label,
                    attempted=1,
                    wrote_succeeded=1 if label != RestoreResultLabel.RESTORE_FAILED else 0,
                    write_failed=1 if label == RestoreResultLabel.RESTORE_FAILED else 0,
                    verified_matched=0,
                    could_not_verify=0,
                    mismatched=0,
                    fields=(),
                    before_restore_point_id=None,
                    completed_at="2026-05-24T19:05:30Z",
                )
                state = screen.RestorePointsScreenState(
                    view=screen.VIEW_RESULT,
                    selected_rp_id="rp_test",
                    result=result,
                )
                service = _FakeService(valid=[_rp(id="rp_test")])
                shell = _shell_with(service, screen_state=state)
                with _PatchedScreen(shell) as ps:
                    ps.build()
                all_text = " ".join(ps.text_strings())
                self.assertIn(expected_header, all_text)

    def test_result_close_button_returns_to_list(self) -> None:
        state = screen.RestorePointsScreenState(
            view=screen.VIEW_RESULT,
            selected_rp_id="rp_test",
            result=_result(),
        )
        service = _FakeService(valid=[_rp(id="rp_test")])
        shell = _shell_with(service, screen_state=state)
        with _PatchedScreen(shell) as ps:
            ps.build()
            for kw in ps.buttons:
                if kw.get("tag") == screen.TAG_RESULT_CLOSE_BUTTON:
                    kw["callback"]()
                    break
        self.assertEqual(shell.restore_points_screen_state.view, screen.VIEW_LIST)
        self.assertIsNone(shell.restore_points_screen_state.result)

    def test_result_view_renders_expected_observed_on_mismatch(self) -> None:
        """Restore-result enrichment: when a per-field outcome is a
        mismatch and carries expected/observed values, the result page
        renders an indented "expected: X, observed: Y" line under that
        field. Avoids the problem local testing surfaced, where the user had to leave
        the result page and click Read to learn what value the device
        actually had.
        """
        result = RestoreResult(
            label=RestoreResultLabel.MISMATCH_AFTER_RESTORE,
            attempted=1,
            wrote_succeeded=1,
            write_failed=0,
            verified_matched=0,
            could_not_verify=0,
            mismatched=1,
            fields=(
                RestoreFieldOutcome(
                    field_name="step_size",
                    write_succeeded=True,
                    write_error=None,
                    verify_matched=False,
                    verify_note="read-back value differs from expected",
                    expected_value="131",
                    observed_value="146",
                ),
            ),
            before_restore_point_id=None,
            completed_at="2026-05-25T22:28:17Z",
        )
        state = screen.RestorePointsScreenState(
            view=screen.VIEW_RESULT,
            selected_rp_id="rp_test",
            result=result,
        )
        service = _FakeService(valid=[_rp(id="rp_test")])
        shell = _shell_with(service, screen_state=state)
        with _PatchedScreen(shell) as ps:
            ps.build()
        all_text = " ".join(ps.text_strings())
        self.assertIn("Step size", all_text)
        self.assertIn("expected: 131", all_text)
        self.assertIn("observed: 146", all_text)

    def test_result_view_renders_compact_collection_values_on_mismatch(self) -> None:
        """Compact-preview rendering: when a per-field outcome's
        expected/observed values are for a collection-type field
        (vibration, deadzones, ...), :class:`RestoreFieldOutcome` stores
        the compact rendering produced by
        :mod:`zd_app.services.restore_field_formatting` rather than the
        noisy ``str(dataclass)`` form. The screen surfaces those strings
        verbatim, so the user reads "Grips 10/20; Triggers 30/40; Native"
        instead of "VibrationSettings(left_grip_strength=10, ...)".

        Pins the contract by passing the compact strings through
        :class:`RestoreFieldOutcome` directly and asserting the screen
        renders them without ever leaking the class-name prefix.
        """
        result = RestoreResult(
            label=RestoreResultLabel.MISMATCH_AFTER_RESTORE,
            attempted=1,
            wrote_succeeded=1,
            write_failed=0,
            verified_matched=0,
            could_not_verify=0,
            mismatched=1,
            fields=(
                RestoreFieldOutcome(
                    field_name="vibration",
                    write_succeeded=True,
                    write_error=None,
                    verify_matched=False,
                    verify_note="read-back value differs from expected",
                    expected_value="Grips 10/20; Triggers 30/40; Native",
                    observed_value="Grips 99/99; Triggers 99/99; Stereo resonance",
                ),
            ),
            before_restore_point_id=None,
            completed_at="2026-05-26T03:00:00Z",
        )
        state = screen.RestorePointsScreenState(
            view=screen.VIEW_RESULT,
            selected_rp_id="rp_test",
            result=result,
        )
        service = _FakeService(valid=[_rp(id="rp_test")])
        shell = _shell_with(service, screen_state=state)
        with _PatchedScreen(shell) as ps:
            ps.build()
        all_text = " ".join(ps.text_strings())
        self.assertIn("Vibration", all_text)
        self.assertIn("Grips 10/20; Triggers 30/40; Native", all_text)
        self.assertIn("Grips 99/99; Triggers 99/99; Stereo resonance", all_text)
        # Critical: the class-name prefix must NOT appear anywhere on the
        # result page — that's the whole motivation for the compact helper.
        self.assertNotIn("VibrationSettings(", all_text)

    def test_result_view_omits_expected_observed_when_values_missing(self) -> None:
        """Mismatched fields without expected_value/observed_value (e.g.
        legacy result records or any future code path that doesn't populate
        the new fields) must NOT crash and must NOT render the
        "expected:/observed:" extra line.
        """
        result = RestoreResult(
            label=RestoreResultLabel.MISMATCH_AFTER_RESTORE,
            attempted=1,
            wrote_succeeded=1,
            write_failed=0,
            verified_matched=0,
            could_not_verify=0,
            mismatched=1,
            fields=(
                RestoreFieldOutcome(
                    field_name="step_size",
                    write_succeeded=True,
                    write_error=None,
                    verify_matched=False,
                    verify_note="read-back value differs from expected",
                    # expected_value/observed_value default-None
                ),
            ),
            before_restore_point_id=None,
            completed_at="2026-05-25T22:28:17Z",
        )
        state = screen.RestorePointsScreenState(
            view=screen.VIEW_RESULT,
            selected_rp_id="rp_test",
            result=result,
        )
        service = _FakeService(valid=[_rp(id="rp_test")])
        shell = _shell_with(service, screen_state=state)
        with _PatchedScreen(shell) as ps:
            ps.build()
        all_text = " ".join(ps.text_strings())
        self.assertIn("Step size", all_text)
        self.assertNotIn("expected:", all_text)
        self.assertNotIn("observed:", all_text)

    def test_result_view_renders_verify_note_inline_on_unverified(self) -> None:
        """Restore-result enrichment: when a per-field outcome is
        verify=unverified (verify_matched is None) and carries a verify_note
        (e.g. "verify-read failed: TimeoutError: HID read timed out after
        967ms"), the result page appends the reason inline so the user
        doesn't have to grep zd_wrapper.log.
        """
        result = RestoreResult(
            label=RestoreResultLabel.RESTORED_WITH_WARNINGS,
            attempted=1,
            wrote_succeeded=1,
            write_failed=0,
            verified_matched=0,
            could_not_verify=1,
            mismatched=0,
            fields=(
                RestoreFieldOutcome(
                    field_name="polling_rate",
                    write_succeeded=True,
                    write_error=None,
                    verify_matched=None,
                    verify_note=(
                        "verify-read failed: TimeoutError: "
                        "HID read timed out after 967ms"
                    ),
                ),
            ),
            before_restore_point_id=None,
            completed_at="2026-05-25T22:28:17Z",
        )
        state = screen.RestorePointsScreenState(
            view=screen.VIEW_RESULT,
            selected_rp_id="rp_test",
            result=result,
        )
        service = _FakeService(valid=[_rp(id="rp_test")])
        shell = _shell_with(service, screen_state=state)
        with _PatchedScreen(shell) as ps:
            ps.build()
        all_text = " ".join(ps.text_strings())
        self.assertIn("Polling rate", all_text)
        self.assertIn("unverified", all_text)
        self.assertIn("HID read timed out after 967ms", all_text)
        self.assertIn("TimeoutError", all_text)

    def test_result_view_localizes_shared_detail_state_in_zh_and_ko(self) -> None:
        result = RestoreResult(
            label=RestoreResultLabel.MISMATCH_AFTER_RESTORE,
            attempted=3,
            wrote_succeeded=3,
            write_failed=0,
            verified_matched=1,
            could_not_verify=1,
            mismatched=1,
            fields=(
                RestoreFieldOutcome(
                    field_name="button_bindings[A]",
                    write_succeeded=True,
                    write_error=None,
                    verify_matched=True,
                ),
                RestoreFieldOutcome(
                    field_name="lighting_zones[LEFT]",
                    write_succeeded=True,
                    write_error=None,
                    verify_matched=False,
                    verify_note="read-back value differs from expected",
                    expected_value="RAW_TARGET",
                    observed_value="RAW_DEVICE",
                ),
                RestoreFieldOutcome(
                    field_name="step_size",
                    write_succeeded=True,
                    write_error=None,
                    verify_matched=None,
                    verify_note="verify-read failed: OS_TIMEOUT_121",
                ),
            ),
            before_restore_point_id=None,
            completed_at="2026-08-06T12:00:00Z",
        )
        state = screen.RestorePointsScreenState(
            view=screen.VIEW_RESULT,
            selected_rp_id="rp_test",
            result=result,
        )
        expected_by_locale = {
            "zh-CN": (
                "按键绑定 A：写入=成功 验证=匹配",
                "灯光区域 左侧灯：写入=成功 验证=不匹配",
                "预期：RAW_TARGET，实际：RAW_DEVICE",
                "摇杆步进：写入=成功 验证=未验证",
                "验证回读失败：OS_TIMEOUT_121",
            ),
            "ko": (
                "버튼 바인딩 A: 쓰기=성공 검증=일치",
                "조명 영역 왼쪽: 쓰기=성공 검증=불일치",
                "예상: RAW_TARGET, 관찰값: RAW_DEVICE",
                "스텝 크기: 쓰기=성공 검증=검증되지 않음",
                "검증 읽기 실패: OS_TIMEOUT_121",
            ),
        }

        for locale, expected_fragments in expected_by_locale.items():
            with self.subTest(locale=locale):
                i18n.set_locale(locale)
                shell = _shell_with(
                    _FakeService(valid=[_rp(id="rp_test")]),
                    screen_state=state,
                )
                with _PatchedScreen(shell) as ps:
                    ps.build()
                all_text = " ".join(ps.text_strings())
                for fragment in expected_fragments:
                    self.assertIn(fragment, all_text)
                self.assertNotIn("button_bindings[A]", all_text)
                self.assertNotIn("lighting_zones[LEFT]", all_text)
                self.assertNotIn("write=ok", all_text)


class ScreenStateTests(unittest.TestCase):
    def test_ensure_state_lazily_initialises_default(self) -> None:
        shell = SimpleNamespace(restore_points_screen_state=None)
        state = screen._ensure_state(shell)
        self.assertIs(state, shell.restore_points_screen_state)
        self.assertEqual(state.view, screen.VIEW_LIST)
        self.assertIsNone(state.selected_rp_id)


# ---------------------------------------------------------------------------
# Restore-point load-by-id-bug regression — real-store integration
# ---------------------------------------------------------------------------


class SafeLoadRealStoreIntegrationTests(unittest.TestCase):
    """End-to-end ``_safe_load`` against a real ``RestorePointStore``.

    The existing screen tests above use ``_FakeService`` which short-circuits
    the load path with an in-memory id->rp dict. That covers the screen's
    state-machine wiring but never exercises the actual JSON-on-disk path
    that broke against the actual on-disk data: list rendered the
    3 on-disk RPs but every View / Restore / Export-JSON button reported the
    target id as missing.

    These tests bind the screen helper to the real production classes
    (:class:`RestorePointStore` + :class:`RestorePointService`) so any future
    regression of the "list works but load-by-id doesn't" symptom would be
    caught at pytest time instead of needing a hardware smoke.
    """

    def _make_real_service(self, tmpdir: str):
        import tempfile  # noqa: F401  (kept for clarity that callers own tmpdir)

        from zd_app.services.restore_point_service import RestorePointService
        from zd_app.storage.restore_point_store import RestorePointStore

        store = RestorePointStore(tmpdir)
        service = RestorePointService(
            store=store,
            settings_service=MagicMock(),
            apply_coordinator=MagicMock(),
            app_version="2.0.0-test",
            app_build_commit="abc1234",
        )
        return service, store

    def test_safe_load_finds_rp_via_real_store_primary_path(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            service, store = self._make_real_service(tmpdir)
            rp = _rp(id="rp_20260524_190355_aaaaaa")
            store.save(rp)
            loaded = screen._safe_load(service, rp.id)
            self.assertIsNotNone(loaded, "_safe_load returned None for a saved RP")
            self.assertEqual(loaded.id, rp.id)
            self.assertEqual(loaded.schema_version, rp.schema_version)

    def test_safe_load_returns_none_for_unknown_id(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            service, store = self._make_real_service(tmpdir)
            rp = _rp(id="rp_20260524_190355_bbbbbb")
            store.save(rp)
            self.assertIsNone(screen._safe_load(service, "rp_does_not_exist"))

    def test_view_button_click_flow_loads_rp_against_real_store(self) -> None:
        """Exercise the LIST -> button-click -> DETAIL flow on a real store.

        Mirrors what the user does in the wrapper: render LIST, click View
        on one of the rendered rows, expect the DETAIL view to load the
        target RP instead of bouncing back to LIST with the "unavailable"
        warning.
        """

        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            service, store = self._make_real_service(tmpdir)
            rp = _rp(id="rp_20260524_190355_cccccc")
            store.save(rp)

            # Render the LIST view to capture button callbacks (matches the
            # wrapper boot path: navigate to Restore Points -> list renders).
            shell = _shell_with(service)
            with _PatchedScreen(shell) as ps:
                ps.build()
                view_callback = None
                for kw in ps.buttons:
                    # The View buttons in _build_list_row don't carry a tag,
                    # so locate them by label.
                    if kw.get("label", "").lower().startswith("view"):
                        view_callback = kw["callback"]
                        break
            self.assertIsNotNone(view_callback, "View button not rendered for saved RP")

            # Click View — should transition to VIEW_DETAIL and not be
            # bounced back to LIST by _build_detail's load-miss guard.
            view_callback()
            state = shell.restore_points_screen_state
            self.assertEqual(state.selected_rp_id, rp.id)

            # Now rebuild as if rebuild_current_screen ran (the actual shell
            # does this in production; the patched mock just records the
            # call). Re-render with the DETAIL view active and confirm it
            # renders the detail page rather than bouncing back to LIST.
            with _PatchedScreen(shell) as ps2:
                ps2.build()
                tags = ps2.button_tags()
            # If _safe_load returned None, _build_detail would call
            # _back_to_list and state.view would flip back to VIEW_LIST.
            self.assertEqual(state.view, screen.VIEW_DETAIL)
            self.assertIn(screen.TAG_DETAIL_RESTORE_BUTTON, tags)
            self.assertIn(screen.TAG_DETAIL_EXPORT_BUTTON, tags)


class ListRowButtonDpgSignatureTests(unittest.TestCase):
    """Regression for the restore-point load-by-id bug (2026-05-24).

    DPG inspects a button callback's signature and invokes it with three
    positional args — ``(sender, app_data, user_data)`` — even when the
    callable's params have default values. The pre-fix lambdas in
    ``_build_list_row`` used the bare default-arg idiom
    (``lambda rp_id=rp_id: _on_view(shell, rp_id)``) which let the integer
    widget tag for ``sender`` override the closure-captured string
    ``rp_id``. The result: ``_on_view(shell, <int>)`` ran, the screen
    stashed the int as ``state.selected_rp_id``, and every downstream
    ``_safe_load`` lookup raised ``FileNotFoundError`` because no JSON file
    on disk has an integer id.

    These tests pin the contract by invoking the lambdas the way DPG does
    (with a fake sender int) and asserting the string ``rp.id`` survives.
    """

    def _capture_row_callbacks(self, service, rp) -> dict[str, object]:
        """Render a LIST row for ``rp`` and return the button callbacks."""

        shell = _shell_with(service)
        with _PatchedScreen(shell) as ps:
            ps.build()
            captured: dict[str, object] = {}
            for kw in ps.buttons:
                label = kw.get("label", "")
                if label.lower().startswith("view"):
                    captured["view"] = kw["callback"]
                elif label.lower().startswith("restore"):
                    captured["restore"] = kw["callback"]
                elif label.lower().startswith("export"):
                    captured["export"] = kw["callback"]
        return captured, shell

    def test_view_button_lambda_survives_dpg_positional_sender(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            from zd_app.services.restore_point_service import RestorePointService
            from zd_app.storage.restore_point_store import RestorePointStore

            store = RestorePointStore(tmpdir)
            service = RestorePointService(
                store=store,
                settings_service=MagicMock(),
                apply_coordinator=MagicMock(),
                app_version="2.0.0-test",
                app_build_commit=None,
            )
            rp = _rp(id="rp_20260524_190355_dddddd")
            store.save(rp)

            callbacks, shell = self._capture_row_callbacks(service, rp)
            self.assertIn("view", callbacks)

            # DPG-style invocation: sender is the integer widget tag, app_data
            # is None for buttons, user_data is None. Three positional args.
            # (The pre-fix bare ``rp_id=rp_id`` lambda failed here because the
            # first positional sender_int overrode rp_id.)
            fake_sender = 194  # the actual integer that appeared in the 2026-05-24 repro log
            callbacks["view"](fake_sender, None, None)

            state = shell.restore_points_screen_state
            self.assertEqual(state.selected_rp_id, rp.id)
            self.assertNotEqual(state.selected_rp_id, fake_sender)
            self.assertEqual(state.view, screen.VIEW_DETAIL)

    def test_view_button_lambda_survives_four_positional_args(self) -> None:
        """DPG's actual production click dispatcher passes one positional arg
        per POSITIONAL_OR_KEYWORD param in the callable's signature — NOT a
        fixed three. The original load-by-id bug fix used a 4-param lambda
        (``_s=None, _a=None, _u=None, rp_id=rp_id``) which broke in production
        because DPG passed a 4th None that overrode rp_id with None. The
        correct fix uses ``*args, rp_id=rp_id`` so DPG sees VAR_POSITIONAL and
        passes zero positional args. This test pins the 4+ args contract.
        """

        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            from zd_app.services.restore_point_service import RestorePointService
            from zd_app.storage.restore_point_store import RestorePointStore

            store = RestorePointStore(tmpdir)
            service = RestorePointService(
                store=store,
                settings_service=MagicMock(),
                apply_coordinator=MagicMock(),
                app_version="2.0.0-test",
                app_build_commit=None,
            )
            rp = _rp(id="rp_20260525_215526_ab12c7")
            store.save(rp)

            callbacks, shell = self._capture_row_callbacks(service, rp)

            # Invoke with FOUR args — what the hardware repro showed
            # DPG actually passes when the callable signature has four
            # POSITIONAL_OR_KEYWORD params. Reverting the fix to the 4-param
            # idiom causes this assertion to fail (rp_id becomes None).
            callbacks["view"](42, None, None, None)
            state = shell.restore_points_screen_state
            self.assertEqual(state.selected_rp_id, rp.id)
            self.assertIsNotNone(state.selected_rp_id)

            # And zero args (covers the path where DPG sees VAR_POSITIONAL):
            shell.restore_points_screen_state.selected_rp_id = None
            callbacks["view"]()
            self.assertEqual(shell.restore_points_screen_state.selected_rp_id, rp.id)

    def test_restore_button_lambda_survives_dpg_positional_sender(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            from zd_app.services.restore_point_service import RestorePointService
            from zd_app.storage.restore_point_store import RestorePointStore

            store = RestorePointStore(tmpdir)
            service = RestorePointService(
                store=store,
                settings_service=MagicMock(),
                apply_coordinator=MagicMock(),
                app_version="2.0.0-test",
                app_build_commit=None,
            )
            rp = _rp(id="rp_20260524_190355_eeeeee")
            store.save(rp)

            callbacks, shell = self._capture_row_callbacks(service, rp)
            self.assertIn("restore", callbacks)

            fake_sender = 273
            callbacks["restore"](fake_sender, None, None)

            state = shell.restore_points_screen_state
            self.assertEqual(state.selected_rp_id, rp.id)
            self.assertNotEqual(state.selected_rp_id, fake_sender)
            self.assertEqual(state.view, screen.VIEW_CONFIRM)

    def test_export_button_lambda_survives_dpg_positional_sender(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            from zd_app.services.restore_point_service import RestorePointService
            from zd_app.storage.restore_point_store import RestorePointStore

            store = RestorePointStore(tmpdir)
            service = RestorePointService(
                store=store,
                settings_service=MagicMock(),
                apply_coordinator=MagicMock(),
                app_version="2.0.0-test",
                app_build_commit=None,
            )
            rp = _rp(id="rp_20260524_190355_ffffff")
            store.save(rp)

            # _restore_points_export_dir(shell) honors
            # ``shell.restore_points_export_dir_override`` first, then falls
            # back to ``_default_user_data_dir() / "restore_points_exports"``.
            # Setting the override redirects the write under tmpdir so the
            # test doesn't pollute the cwd's ``zd_data/`` tree.
            export_dir = Path(tmpdir) / "exports"
            export_dir.mkdir(parents=True, exist_ok=True)

            shell = _shell_with(service)
            shell.restore_points_export_dir_override = str(export_dir)
            with _PatchedScreen(shell) as ps:
                ps.build()
                export_callback = None
                for kw in ps.buttons:
                    if kw.get("label", "").lower().startswith("export"):
                        export_callback = kw["callback"]
                        break
            self.assertIsNotNone(export_callback, "Export button not rendered")

            fake_sender = 389  # the actual integer that appeared in the 2026-05-24 repro log
            export_callback(fake_sender, None, None)

            state = shell.restore_points_screen_state
            # Export does NOT navigate; it writes a file and refreshes the
            # current screen. The success path leaves status_kind = "info"
            # and writes a JSON file under export_dir; failure (load-by-id
            # broken) leaves status_kind = "warn" with "not found" reason.
            self.assertEqual(
                state.status_kind, "info",
                f"Export reported failure: status_text={state.status_text!r}",
            )
            exported_files = list(export_dir.glob("*.json"))
            self.assertEqual(
                len(exported_files), 1,
                f"Expected one exported JSON; got {exported_files!r}",
            )
            self.assertEqual(exported_files[0].name, f"{rp.id}.json")

    def test_export_refuses_traversal_id_containment(self) -> None:
        # Defense-in-depth: the load-boundary id check normally guarantees a safe
        # stem, but if an rp_id ever carried a traversal path the export writer
        # must refuse rather than write outside the export dir.
        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            export_dir = Path(tmpdir) / "exports"
            export_dir.mkdir(parents=True, exist_ok=True)
            traversal_id = "../escape"  # resolves to <tmpdir>/escape.json
            service = _FakeService(valid=[_rp(id=traversal_id)])
            shell = _shell_with(service)
            shell.restore_points_export_dir_override = str(export_dir)

            screen._on_export_rp(shell, traversal_id)

            state = shell.restore_points_screen_state
            self.assertEqual(state.status_kind, "warn")
            # Nothing was written: not the escaped path, not inside the export dir.
            self.assertFalse((Path(tmpdir) / "escape.json").exists())
            self.assertEqual(list(export_dir.glob("*.json")), [])


class OtherCardHeightClippingTests(unittest.TestCase):
    """Regressions for the DPG card-height review follow-up.

    The list-row clipping bug (now obsolete — the list is now a
    ``dpg.table``, see ``ListTableStructureTests``) was the surface
    observed on real hardware; this audit covered every OTHER
    fixed-height ``dpg.child_window`` rendered by the Restore Points
    screen. Findings, all driven by the same theme math
    (``ItemSpacing=8`` + ``WindowPadding=16``, text rows ~13px, button
    rows ~25px):

    - **Skipped footer (LIST view)** — the hand-computed
      height was replaced entirely with a ``card()`` that autosizes to content
      (no fixed height), so the collapsed toggle and expanded rows can no
      longer be clipped. The two skipped-footer tests below now pin that
      autosize contract instead of a pixel floor.
    - **Detail identity card** — pre-fix ``height=160`` still clipped the
      lower rows by 38px once a multi-line ``reason`` wrapped (real-viewport
      probe, tools/diag_dpg_card_clip.py). Now fits via DPG-2.x
      ``auto_resize_y`` (legacy fill flag suppressed) — no magic number.
    - **Result counts card** — pre-fix ``height=160`` clipped the lower
      counts by 72px at the shipped fonts; now fits via ``auto_resize_y`` too.
    - **Category / will / wont / result-fields cards** — these shared the
      same hand-computed ``45 + 21*N`` height (itself a fix for an earlier
      ``30 + 18*N`` under-count that clipped the last row). They now use
      autosizing :func:`~zd_app.ui.components.card` panels, so they fit their
      content at any N / locale and can no longer clip a trailing row. The two
      tests below pin that autosize contract — DETAIL view now carries no
      fixed-height child window at all.
    """

    def test_skipped_footer_collapsed_is_autosizing_card_with_toggle(self) -> None:
        # The skipped-files disclosure is a card() that
        # autosizes (height=None) — no magic number to clip the toggle.
        skipped = [
            SkippedFile(path="C:/temp/rp_bad_1.json", error="corrupt"),
        ]
        service = _FakeService(valid=[], skipped=skipped)
        # Default state: skipped_expanded = False
        shell = _shell_with(service)
        with _PatchedScreen(shell) as ps:
            ps.build()
        sized = [kw.get("height") for kw in ps.child_windows if kw.get("height") is not None]
        self.assertEqual(
            sized, [],
            f"LIST view must not pin a fixed child_window height anymore "
            f"(card() autosizes to content); got heights {sized}.",
        )
        self.assertIn(screen.TAG_LIST_SKIPPED_TOGGLE, ps.button_tags())
        all_text = " ".join(ps.text_strings())
        self.assertIn("could not be read", all_text)

    def test_skipped_footer_expanded_lists_every_skipped_entry(self) -> None:
        skipped = [
            SkippedFile(path=f"C:/temp/rp_bad_{i}.json", error="corrupt")
            for i in range(5)
        ]
        service = _FakeService(valid=[], skipped=skipped)
        state = screen.RestorePointsScreenState(
            view=screen.VIEW_LIST,
            skipped_expanded=True,
        )
        shell = _shell_with(service, screen_state=state)
        with _PatchedScreen(shell) as ps:
            ps.build()
        # Still no fixed height: the card grows with content, so every skipped
        # entry stays visible without an inner scrollbar at any N.
        sized = [kw.get("height") for kw in ps.child_windows if kw.get("height") is not None]
        self.assertEqual(
            sized, [],
            f"Expanded skipped card must autosize (no fixed height); got "
            f"heights {sized}.",
        )
        all_text = " ".join(ps.text_strings())
        for i in range(5):
            self.assertIn(
                f"rp_bad_{i}.json", all_text,
                f"Expanded skipped card dropped entry rp_bad_{i}.json",
            )

    def test_detail_identity_card_fits_content_no_fixed_height(self) -> None:
        rp = _rp()
        service = _FakeService(valid=[rp])
        state = screen.RestorePointsScreenState(
            view=screen.VIEW_DETAIL, selected_rp_id=rp.id
        )
        shell = _shell_with(service, screen_state=state)
        with _PatchedScreen(shell) as ps:
            ps.build()
        # The identity card now FITS its content (auto_resize_y) instead of
        # pinning the old 160: a real-viewport probe found that 160 still clipped
        # the lower rows by 38px once a multi-line reason wrapped
        # (tools/diag_dpg_card_clip.py). It is the only auto_resize_y child here.
        fit_cards = [
            kw for kw in ps.child_windows if kw.get("auto_resize_y") is True
        ]
        self.assertEqual(
            len(fit_cards), 1,
            f"Expected exactly one content-fit (auto_resize_y) identity card; "
            f"got {fit_cards!r}",
        )
        self.assertIsNone(
            fit_cards[0].get("height"),
            "Identity card should fit content, not pin a fixed height.",
        )
        self.assertFalse(
            fit_cards[0].get("autosize_y", False),
            "Identity card must suppress the legacy fill flag.",
        )

    def test_detail_category_and_will_wont_cards_autosize(self) -> None:
        rp = _rp()
        service = _FakeService(valid=[rp])
        state = screen.RestorePointsScreenState(
            view=screen.VIEW_DETAIL, selected_rp_id=rp.id
        )
        shell = _shell_with(service, screen_state=state)
        with _PatchedScreen(shell) as ps:
            ps.build()
        # ``_coverage()`` returns 6 fields across 4 categories: DEVICE (2),
        # FEEL (1: deadzones), COSMETIC (2: vibration + lighting, per the
        # 2026-06-10 category decision), UNSUPPORTED (1) → 4 category cards. Plus a
        # will-restore card and a wont-restore card = 6 content cards, all
        # autosizing card() panels. The identity card now fits via auto_resize_y
        # too, so DETAIL view pins NO fixed card height anymore.
        sized = [kw.get("height") for kw in ps.child_windows if kw.get("height") is not None]
        self.assertEqual(
            sized, [],
            f"DETAIL view should pin no fixed card heights now — the identity "
            f"card fits via auto_resize_y and the category / will / wont cards "
            f"autosize via card(). Got {sized}.",
        )
        # card() emits border=True + autosize_y child windows; the screen's
        # root container is border=False so it is not counted here.
        autosize_cards = [
            kw
            for kw in ps.child_windows
            if kw.get("height") is None
            and kw.get("autosize_y")
            and kw.get("border")
        ]
        self.assertEqual(
            len(autosize_cards), 6,
            f"Expected 4 category cards + will + wont = 6 autosizing card() "
            f"panels; got {len(autosize_cards)}: {autosize_cards!r}",
        )
        # will/wont keep their intentional fixed width (two side-by-side
        # columns); the category cards fill the parent (width=-1).
        fixed_width = sorted(
            kw.get("width") for kw in autosize_cards if kw.get("width") == 440
        )
        self.assertEqual(
            fixed_width, [440, 440],
            f"will + wont cards should keep width=440 (real two-column "
            f"layout); got widths "
            f"{[kw.get('width') for kw in autosize_cards]!r}",
        )

    def test_result_field_details_card_autosizes(self) -> None:
        rp = _rp()
        # Multi-field result triggers the field-details card.
        result = RestoreResult(
            label=RestoreResultLabel.VERIFIED,
            attempted=3,
            wrote_succeeded=3,
            write_failed=0,
            verified_matched=3,
            could_not_verify=0,
            mismatched=0,
            fields=(
                RestoreFieldOutcome(
                    field_name="polling_rate",
                    write_succeeded=True,
                    write_error=None,
                    verify_matched=True,
                ),
                RestoreFieldOutcome(
                    field_name="step_size",
                    write_succeeded=True,
                    write_error=None,
                    verify_matched=True,
                ),
                RestoreFieldOutcome(
                    field_name="vibration",
                    write_succeeded=True,
                    write_error=None,
                    verify_matched=True,
                ),
            ),
            before_restore_point_id=None,
            completed_at="2026-05-24T19:05:30Z",
        )
        service = _FakeService(valid=[rp], restore_result=result)
        state = screen.RestorePointsScreenState(
            view=screen.VIEW_RESULT,
            selected_rp_id=rp.id,
            result=result,
        )
        shell = _shell_with(service, screen_state=state)
        with _PatchedScreen(shell) as ps:
            ps.build()
        # RESULT view pins NO fixed card height anymore: the 6-row counts card
        # and the per-field details card both fit their content via the DPG-2.x
        # auto_resize_y flag. A real-viewport probe found the prior fixed 160
        # counts card clipped by 72px and the bare card() details panel (legacy
        # autosize_y FILLS on DPG 2.x) scrolled the lower fields out of view by
        # 85px (tools/diag_dpg_card_clip.py).
        sized = [kw.get("height") for kw in ps.child_windows if kw.get("height") is not None]
        self.assertEqual(
            sized, [],
            f"RESULT view should pin no fixed card heights now (counts +"
            f" field-details both fit via auto_resize_y). Got {sized}.",
        )
        # Both result cards render as content-fit (auto_resize_y) bordered
        # panels with the legacy fill flag suppressed.
        fit_cards = [
            kw
            for kw in ps.child_windows
            if kw.get("auto_resize_y") is True and kw.get("border")
        ]
        self.assertGreaterEqual(
            len(fit_cards), 2,
            f"Expected the counts + field-details cards to fit via "
            f"auto_resize_y; got {fit_cards!r}",
        )
        for kw in fit_cards:
            self.assertFalse(
                kw.get("autosize_y", False),
                f"Result card must suppress the legacy fill flag: {kw}",
            )


class ListTableStructureTests(unittest.TestCase):
    """The saved-restore-point list renders as one native
    ``dpg.table`` inside a ``card()``, replacing the prior
    one-``child_window``-per-RP stack.

    The old stack's recurring failure was the View/Restore/Export button row
    being clipped by a guessed fixed card height (``92`` @ 2026-05-26, ``150``
    @ 2026-05-29 — Restore became reachable only by scrolling inside a card
    that didn't look scrollable). A table sidesteps that whole class of bug:
    rows auto-fit their content and the actions live in a fixed-width Actions
    column so the buttons can never be horizontally clipped. These tests pin
    the table contract — any revert to per-row fixed-height child_windows, a
    dropped column, or a dropped action button fails here.
    """

    def test_list_renders_as_a_table(self) -> None:
        rp = _rp()
        service = _FakeService(valid=[rp])
        shell = _shell_with(service)
        with _PatchedScreen(shell) as ps:
            ps.build()
        self.assertEqual(
            len(ps.tables), 1,
            f"Expected exactly one dpg.table in LIST view; got {len(ps.tables)}.",
        )
        table_kw = ps.tables[0]
        self.assertEqual(table_kw.get("tag"), screen.TAG_LIST_TABLE)
        self.assertTrue(table_kw.get("header_row"), "table needs a header row")
        self.assertTrue(
            table_kw.get("row_background"),
            "table should use alternating row backgrounds (roadmap consensus #5)",
        )

    def test_list_has_no_positive_fixed_height_card(self) -> None:
        # The whole point of table-ifying: no widget pins a POSITIVE fixed pixel
        # height, so the View/Restore/Export buttons can't be clipped below the
        # fold like the pre-table cards were (92 @ 2026-05-26, 150 @ 2026-05-29).
        rp = _rp()
        service = _FakeService(valid=[rp])
        shell = _shell_with(service)
        with _PatchedScreen(shell) as ps:
            ps.build()
        positive = [
            kw.get("height")
            for kw in ps.child_windows
            if isinstance(kw.get("height"), int) and kw.get("height") > 0
        ]
        self.assertEqual(
            positive, [],
            f"LIST view must not pin a POSITIVE fixed child_window height (table "
            f"rows auto-fit; a clip would hide the action buttons); got {positive}.",
        )

    def test_list_has_one_scrollbar_and_says_what_it_keeps_on_top(self) -> None:
        # The table card fills the rest of the page and scrolls inside, so
        # nothing may come after it.
        shell = _shell_with(_FakeService(valid=[_rp()]))
        with _PatchedScreen(shell) as ps:
            ps.build()
        card = ps.child_windows[-1]
        self.assertTrue(card.get("autosize_y"))
        self.assertFalse(card.get("auto_resize_y"))
        texts = [kw.get("tag") for fn, _a, kw in ps.calls if fn == "add_text"]
        self.assertEqual(texts.count(screen.TAG_LIST_CAVEAT), 1)

    def test_list_with_skipped_files_fits_its_rows(self) -> None:
        # A card for the unreadable files comes below, so the page scrolls and
        # the table doesn't.
        skipped = [SkippedFile(path="C:/temp/rp_bad_1.json", error="corrupt")]
        shell = _shell_with(_FakeService(valid=[_rp()], skipped=skipped))
        with _PatchedScreen(shell) as ps:
            ps.build()
        fit_cards = [kw for kw in ps.child_windows if kw.get("auto_resize_y") is True]
        self.assertGreaterEqual(len(fit_cards), 2)
        texts = [kw.get("tag") for fn, _a, kw in ps.calls if fn == "add_text"]
        self.assertEqual(texts.count(screen.TAG_LIST_CAVEAT), 1)

    def test_list_table_columns_cover_metadata_and_actions(self) -> None:
        rp = _rp()
        service = _FakeService(valid=[rp])
        shell = _shell_with(service)
        with _PatchedScreen(shell) as ps:
            ps.build()
        labels = [kw.get("label") for kw in ps.table_columns]
        # English literals (the suite runs in the default en locale, like the
        # "8 / 13 fields" assertion above) — pins the column set + order.
        self.assertEqual(
            labels,
            ["Restore point", "Created", "Coverage", "Last restored", "Actions"],
        )
        # The Actions column is fixed-width so the three buttons never clip —
        # the sizing failure that hid Restore on hardware can't recur here.
        actions_col = ps.table_columns[-1]
        self.assertTrue(
            actions_col.get("width_fixed"),
            "Actions column must be fixed-width to guarantee button reachability.",
        )

    def test_list_row_demotes_delete_into_overflow_actions(self) -> None:
        # View / Restore / Export stay primary; Delete is still present, but one
        # level down inside the row overflow menu.
        rp = _rp()
        service = _FakeService(valid=[rp])
        shell = _shell_with(service)
        with _PatchedScreen(shell) as ps:
            ps.build()
        primary_labels = [
            kw.get("label", "") for kw in ps.buttons if not kw.get("_in_popup")
        ]
        overflow_labels = [
            kw.get("label", "") for kw in ps.buttons if kw.get("_in_popup")
        ]
        for label in ("View", "Restore", "Export JSON"):
            self.assertIn(label, primary_labels)
        self.assertIn("More", primary_labels)
        self.assertNotIn("Delete", primary_labels)
        self.assertIn("Delete", overflow_labels)
        self.assertEqual(
            len(ps.popups),
            1,
            f"Delete should live in one row overflow popup; got {ps.popups!r}",
        )


class ListRowDeleteFlowTests(unittest.TestCase):
    """Per-row Delete with a confirm modal (previously there was no
    way to remove an individual restore point from the UI even though
    ``RestorePointStore.delete`` existed).

    The overflow Delete button opens a localized confirm modal; Confirm calls
    ``service.delete(rp_id)`` and refreshes the list with a success / warn
    status, Cancel just closes the modal. The row + modal confirm callbacks
    use the same load-bearing ``lambda *args, ...=...`` idiom as the other
    row buttons (see :class:`ListRowButtonDpgSignatureTests`), so the tests
    invoke them DPG-style with positional sender args.
    """

    def _open_list(self, service) -> _PatchedScreen:
        shell = _shell_with(service)
        ps = _PatchedScreen(shell).__enter__()
        ps.build()
        return ps

    def _click_delete_overflow_button(self, ps: _PatchedScreen) -> None:
        delete_cb = None
        for kw in ps.buttons:
            if kw.get("_in_popup") and kw.get("label", "").lower().startswith(
                "delete"
            ):
                delete_cb = kw["callback"]
                break
        self.assertIsNotNone(
            delete_cb,
            "Overflow Delete button not rendered for saved RP",
        )
        # DPG-style invocation with four positional args — the *args idiom
        # must let the closure-captured rp_id/title survive (cf. the
        # signature-regression tests above).
        delete_cb(194, None, None, None)

    def _modal_button(self, ps: _PatchedScreen, tag: str) -> dict:
        for kw in ps.buttons:
            if kw.get("tag") == tag:
                return kw
        self.fail(f"modal button {tag!r} not rendered; buttons: {ps.buttons!r}")

    def test_delete_button_opens_confirm_modal_with_title(self) -> None:
        rp = _rp()
        service = _FakeService(valid=[rp])
        ps = self._open_list(service)
        try:
            self._click_delete_overflow_button(ps)
            all_text = " ".join(ps.text_strings())
        finally:
            ps.__exit__(None, None, None)
        self.assertEqual(
            len(ps.windows), 1,
            f"Expected the confirm modal window; got {ps.windows!r}",
        )
        modal_kw = ps.windows[0]
        self.assertEqual(modal_kw.get("tag"), screen.TAG_DELETE_CONFIRM_MODAL)
        self.assertTrue(modal_kw.get("modal"), "confirm dialog must be modal")
        self.assertEqual(modal_kw.get("label"), "Delete restore point?")
        # Body names the restore point and warns about irreversibility.
        self.assertIn(rp.title, all_text)
        self.assertIn("cannot be undone", all_text)
        # Opening the modal must not touch the service yet.
        self.assertNotIn(
            "delete", [name for name, _args, _kw in service.calls],
        )

    def test_confirm_calls_service_delete_and_refreshes_with_status(self) -> None:
        rp = _rp()
        service = _FakeService(valid=[rp])
        ps = self._open_list(service)
        try:
            self._click_delete_overflow_button(ps)
            deletes_before_confirm = len(ps.deleted_items)
            confirm_kw = self._modal_button(
                ps, screen.TAG_DELETE_CONFIRM_CONFIRM_BUTTON
            )
            confirm_kw["callback"](273, None, None)
        finally:
            ps.__exit__(None, None, None)
        self.assertIn(("delete", (rp.id,), {}), service.calls)
        state = ps.shell.restore_points_screen_state
        self.assertEqual(state.status_kind, "info")
        self.assertIn(rp.title, state.status_text)
        ps.shell.rebuild_current_screen.assert_called_once()
        # Confirm closes the modal (exactly one new delete_item, targeting it).
        self.assertEqual(
            ps.deleted_items[deletes_before_confirm:],
            [screen.TAG_DELETE_CONFIRM_MODAL],
        )

    def test_cancel_closes_modal_and_deletes_nothing(self) -> None:
        rp = _rp()
        service = _FakeService(valid=[rp])
        ps = self._open_list(service)
        try:
            self._click_delete_overflow_button(ps)
            deletes_before_cancel = len(ps.deleted_items)
            cancel_kw = self._modal_button(
                ps, screen.TAG_DELETE_CONFIRM_CANCEL_BUTTON
            )
            cancel_kw["callback"](42, None, None)
        finally:
            ps.__exit__(None, None, None)
        self.assertNotIn(
            "delete", [name for name, _args, _kw in service.calls],
        )
        self.assertEqual(
            ps.deleted_items[deletes_before_cancel:],
            [screen.TAG_DELETE_CONFIRM_MODAL],
        )
        # No vault change — no rebuild, no status line.
        ps.shell.rebuild_current_screen.assert_not_called()
        self.assertEqual(ps.shell.restore_points_screen_state.status_text, "")

    def test_delete_failure_sets_warn_status(self) -> None:
        rp = _rp()
        service = _FakeService(valid=[rp], delete_returns=False)
        ps = self._open_list(service)
        try:
            self._click_delete_overflow_button(ps)
            confirm_kw = self._modal_button(
                ps, screen.TAG_DELETE_CONFIRM_CONFIRM_BUTTON
            )
            confirm_kw["callback"](273, None, None)
        finally:
            ps.__exit__(None, None, None)
        self.assertIn(("delete", (rp.id,), {}), service.calls)
        state = ps.shell.restore_points_screen_state
        self.assertEqual(state.status_kind, "warn")
        self.assertIn(rp.title, state.status_text)
        ps.shell.rebuild_current_screen.assert_called_once()

    def test_confirmed_delete_without_service_warns_unavailable(self) -> None:
        # Defensive path: the service vanished between modal-open and confirm
        # (mirrors _on_export_rp's guard). Direct call — no DPG needed beyond
        # the patched delete_item/does_item_exist.
        shell = _shell_with(None)
        with _PatchedScreen(shell):
            screen._on_delete_confirmed(shell, "rp_x", "Title X")
        state = shell.restore_points_screen_state
        self.assertEqual(state.status_kind, "warn")
        self.assertNotEqual(state.status_text, "")
        shell.rebuild_current_screen.assert_called_once()


if __name__ == "__main__":
    unittest.main()
