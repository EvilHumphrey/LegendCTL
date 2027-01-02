"""Tests for the Diagnostics screen."""

from __future__ import annotations

import re
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import dearpygui.dearpygui as dpg

from tests.r2_shell_test_helpers import empty_snapshot, make_shell
from zd_app import i18n
from zd_app.models import AppSettings, DeviceState
from zd_app.services.model_fingerprint import InterfaceInventory, ModelFingerprint
from zd_app.ui import app_shell, components, trust_front_door, typography
from zd_app.ui.pages import frame
from zd_app.ui.screens import diagnostics


def _build_in_fresh_context(shell) -> None:
    shell._dpg_context_ready = True
    with dpg.window():
        with dpg.child_window(tag="content_region"):
            pass
    diagnostics.build(shell, "content_region")


def _connection_details(state: DeviceState, source: str = "Not verified") -> str:
    return diagnostics.connection_details_text(
        SimpleNamespace(state=state, summary_source_summary=lambda: source)
    )


class _DiagnosticsChildWindowRecorder:
    """Patches ``diagnostics.dpg.child_window`` to record kwargs without
    requiring a real DPG context. Used by ``DiagnosticsCardHeightTests``
    to check fixed heights against the audit floor without rendering."""

    class _CM:
        def __enter__(self):
            return self
        def __exit__(self, *_a):
            return False

    def __init__(self) -> None:
        self.child_windows: list[dict] = []
        self.text_items: list[dict] = []
        self.input_text_items: list[dict] = []
        self._patches: list = []

    def __enter__(self) -> "_DiagnosticsChildWindowRecorder":
        def record_child_window(*_args, **kw):
            self.child_windows.append(kw)
            return self._CM()

        def record_add_text(*args, **kw):
            self.text_items.append({"args": args, **kw})
            return kw.get("tag", "t")

        def record_add_input_text(*args, **kw):
            self.input_text_items.append({"args": args, **kw})
            return kw.get("tag", "input")

        def passthrough(*_args, **_kw):
            return self._CM()

        # The diagnostics module reaches for many DPG symbols; replacing
        # them all individually is brittle. Patch the whole module-level
        # ``dpg`` proxy so calls succeed without a real context.
        fake_dpg = MagicMock()
        fake_dpg.child_window = record_child_window
        fake_dpg.group = passthrough
        fake_dpg.tree_node = passthrough
        fake_dpg.drawlist = passthrough
        # Items that return tags must echo something usable.
        fake_dpg.add_text = record_add_text
        fake_dpg.add_input_text = record_add_input_text
        fake_dpg.add_button = MagicMock(return_value="b")
        fake_dpg.add_spacer = MagicMock(return_value="s")
        fake_dpg.add_separator = MagicMock(return_value="sep")
        fake_dpg.add_checkbox = MagicMock(return_value="cb")
        fake_dpg.add_progress_bar = MagicMock(return_value="pb")
        fake_dpg.draw_rectangle = MagicMock()
        fake_dpg.draw_circle = MagicMock()
        fake_dpg.does_item_exist = MagicMock(return_value=False)
        fake_dpg.get_frame_count = MagicMock(return_value=0)
        fake_dpg.set_frame_callback = MagicMock()
        fake_dpg.set_clipboard_text = MagicMock()
        fake_dpg.set_value = MagicMock()
        fake_dpg.bind_item_theme = MagicMock()
        cm = patch.object(diagnostics, "dpg", fake_dpg)
        cm.__enter__()
        self._patches.append(cm)
        cm_card = patch.object(components, "dpg", fake_dpg)
        cm_card.__enter__()
        self._patches.append(cm_card)
        cm_trust = patch.object(trust_front_door, "dpg", fake_dpg)
        cm_trust.__enter__()
        self._patches.append(cm_trust)
        # The typography helpers (screen_title/section_title/helper_text)
        # use their own module-level ``dpg``; patch it too so title rendering
        # routes through the fake instead of hitting a real (absent) context.
        cm_typo = patch.object(typography, "dpg", fake_dpg)
        cm_typo.__enter__()
        self._patches.append(cm_typo)
        return self

    def __exit__(self, *exc) -> None:
        for cm in reversed(self._patches):
            cm.__exit__(*exc)


class DiagnosticsCardHeightTests(unittest.TestCase):
    """The cards fit what's in them, so nothing is cut off (2026-05-26 audit)."""

    def setUp(self) -> None:
        i18n._loaded.clear()
        i18n._reverse_en.clear()
        i18n.set_locale("en")

    def test_health_and_connection_details_wrap_in_cards_that_grow(self) -> None:
        shell = make_shell(settings_service=MagicMock(), settings=AppSettings())
        with _DiagnosticsChildWindowRecorder() as rec:
            diagnostics._build_health_card(shell, shell.device_service.state)
            diagnostics._build_connection_card(shell)

        self.assertEqual([kw["auto_resize_y"] for kw in rec.child_windows], [True, True])
        wraps = {kw["tag"]: kw["wrap"] for kw in rec.text_items if "tag" in kw}
        self.assertEqual(wraps, {"diag_health_summary": 0, "diag_connection_details": 0})

    def test_compat_report_preview_height_is_reduced_to_avoid_scroll_trap(self) -> None:
        settings = AppSettings()
        shell = make_shell(settings_service=MagicMock(), settings=settings)
        with _DiagnosticsChildWindowRecorder() as rec:
            diagnostics.build(shell, "content_region")

        previews = [
            kw for kw in rec.input_text_items
            if kw.get("tag") == diagnostics.COMPAT_REPORT_PREVIEW_TAG
        ]
        self.assertEqual(len(previews), 1)
        self.assertTrue(previews[0]["readonly"])
        self.assertTrue(previews[0]["multiline"])
        self.assertEqual(
            previews[0]["height"],
            diagnostics._COMPAT_REPORT_PREVIEW_HEIGHT,
        )


class DiagnosticsTrustCardTests(unittest.TestCase):
    """"What To Trust" has a row of its own and grows with its text.

    As a third column it got so narrow that its text was cut off.
    """

    def setUp(self) -> None:
        i18n._loaded.clear()
        i18n._reverse_en.clear()
        i18n.set_locale("en")

    def test_trust_card_is_full_width_content_fit_not_a_fixed_column(self) -> None:
        settings = AppSettings()
        shell = make_shell(settings_service=MagicMock(), settings=settings)
        with _DiagnosticsChildWindowRecorder() as rec:
            diagnostics.build(shell, "content_region")
        trust = [
            kw for kw in rec.child_windows
            if kw.get("tag") == diagnostics.TRUST_CARD_TAG
        ]
        self.assertEqual(
            len(trust), 1,
            f"Expected exactly one What-To-Trust card; got {trust!r}",
        )
        kw = trust[0]
        # Full-width row (not a cramped fixed-width 3rd column).
        self.assertEqual(
            kw.get("width"), -1,
            "Trust card must span the full content width.",
        )
        # Content-fit, not a hand-measured fixed height that could clip.
        self.assertIsNone(
            kw.get("height"),
            f"Trust card must fit content, not pin a fixed height: {kw}",
        )
        self.assertTrue(
            kw.get("auto_resize_y"),
            "Trust card must use auto_resize_y (content-fit).",
        )
        self.assertFalse(
            kw.get("autosize_y", False),
            "Trust card must suppress the legacy fill flag.",
        )


class DiagnosticsTabStructureTests(unittest.TestCase):
    """Phase-2 tab restructure (2026-06-21): the cards are distributed across a
    Status / Actions / Guidance tab bar so each view fits the window instead of one long page scroll."""

    def setUp(self) -> None:
        i18n._loaded.clear()
        i18n._reverse_en.clear()
        i18n.set_locale("en")

    def _shell(self, **settings_kw):
        settings = AppSettings(**settings_kw)
        return make_shell(settings_service=MagicMock(), settings=settings)

    def test_tab_bar_and_shipping_tabs_mount(self) -> None:
        shell = self._shell()
        dpg.create_context()
        try:
            _build_in_fresh_context(shell)
            self.assertTrue(dpg.does_item_exist("diagnostics_tab_bar"))
            for tag in ("diag_tab_status", "diag_tab_actions", "diag_tab_guidance"):
                self.assertTrue(dpg.does_item_exist(tag), f"missing tab {tag}")
        finally:
            dpg.destroy_context()

    def test_shipping_tab_content_tags_present(self) -> None:
        # Status (health + connection), Guidance (event log) tags render
        # regardless of which tab is active (all tab children exist in the
        # registry — the tick path addresses them by tag).
        shell = self._shell()
        dpg.create_context()
        try:
            _build_in_fresh_context(shell)
            self.assertTrue(dpg.does_item_exist("diag_health_summary"))
            self.assertTrue(dpg.does_item_exist("diag_connection_details"))
            self.assertTrue(dpg.does_item_exist(diagnostics.TRUST_CARD_TAG))
            self.assertTrue(dpg.does_item_exist(diagnostics.TRUST_SELF_CHECK_CARD_TAG))
            self.assertTrue(dpg.does_item_exist(diagnostics.TRUST_SELF_CHECK_COPY_TAG))
            self.assertTrue(dpg.does_item_exist(diagnostics.COMPAT_REPORT_CARD_TAG))
            self.assertTrue(dpg.does_item_exist(diagnostics.COMPAT_REPORT_COPY_TAG))
            self.assertTrue(dpg.does_item_exist(diagnostics.SHARE_CARD_TAG))
            self.assertTrue(dpg.does_item_exist(diagnostics.SHARE_CARD_SAVE_TAG))
            self.assertTrue(dpg.does_item_exist(diagnostics.SHARE_CARD_COPY_TAG))
            self.assertTrue(dpg.does_item_exist("diag_event_log"))
            for link in trust_front_door.TRUST_FRONT_DOOR_LINKS:
                self.assertTrue(
                    dpg.does_item_exist(
                        trust_front_door.button_tag(
                            "diagnostics_status_trust_front_door",
                            link.target,
                        )
                    )
                )
        finally:
            dpg.destroy_context()

    def test_open_page_keeps_up_with_reads_and_the_log(self) -> None:
        shell = self._shell()
        shell.current_screen = "diagnostics"
        shell.device_service.state.connection_state = "connected"
        dpg.create_context()
        try:
            _build_in_fresh_context(shell)
            self.assertIn("Last Read: No read recorded", dpg.get_value("diag_connection_details"))
            self.assertIn("Never Read", dpg.get_value("diag_health_summary"))
            shell.device_service.state.last_read_time = "2026-06-01T14:30:00"
            shell.device_service.recent_events.return_value = ["from the controller"]
            shell.refresh_current_screen()
            self.assertIn("Last Read: 2026-06-01 14:30", dpg.get_value("diag_connection_details"))
            self.assertIn("Settings Read", dpg.get_value("diag_health_summary"))
            self.assertEqual(dpg.get_value("diag_event_log"), "from the controller")

            def warned() -> bool:
                shell.refresh_shell()
                return dpg.get_item_configuration(diagnostics.STALE_WARNING_TAG)["show"]

            self.assertFalse(warned())
            shell.device_service.state.data_freshness = "stale"
            self.assertTrue(warned())
            shell.device_service.state.data_freshness = "fresh"
            self.assertFalse(warned())
        finally:
            dpg.destroy_context()

    def test_read_now_reads_the_settings(self) -> None:
        shell = self._shell()
        shell.read_current_connection = MagicMock()
        dpg.create_context()
        try:
            _build_in_fresh_context(shell)
            button = next(
                item for item in dpg.get_all_items()
                if dpg.get_item_label(item) == i18n.t("ui.read_now_1d9d0f1e")
            )
            dpg.get_item_callback(button)()
            shell.read_current_connection.assert_called_once_with()
        finally:
            dpg.destroy_context()

    def test_status_trust_front_door_links_route_to_guidance(self) -> None:
        shell = self._shell()
        shell.switch_screen = MagicMock()
        dpg.create_context()
        try:
            _build_in_fresh_context(shell)
            target = "self_check"
            callback = dpg.get_item_callback(
                trust_front_door.button_tag(
                    "diagnostics_status_trust_front_door",
                    target,
                )
            )
            callback("sender", None, None)
        finally:
            dpg.destroy_context()

        self.assertEqual(shell.diagnostics_active_tab, "guidance")
        self.assertEqual(
            getattr(shell, trust_front_door.TRUST_FRONT_DOOR_FOCUS_ATTR),
            target,
        )
        shell.switch_screen.assert_called_once_with("diagnostics")

    def test_status_trust_front_door_links_are_in_one_row(self) -> None:
        shell = self._shell()
        links_tag = "diagnostics_status_trust_front_door_links"
        dpg.create_context()
        try:
            _build_in_fresh_context(shell)
            self.assertTrue(dpg.get_item_configuration(links_tag)["horizontal"])
            self.assertEqual(
                [dpg.get_item_alias(child) for child in dpg.get_item_children(links_tag, 1)],
                [
                    trust_front_door.button_tag("diagnostics_status_trust_front_door", link.target)
                    for link in trust_front_door.TRUST_FRONT_DOOR_LINKS
                ],
            )
        finally:
            dpg.destroy_context()

    def test_trust_self_check_display_caveat_is_consolidated(self) -> None:
        shell = self._shell()
        dpg.create_context()
        try:
            _build_in_fresh_context(shell)

            self.assertEqual(
                dpg.get_value(diagnostics.TRUST_SELF_CHECK_INTRO_TAG),
                i18n.t("trust_self_check.display_caveat"),
            )
            self.assertTrue(
                dpg.does_item_exist(diagnostics.TRUST_SELF_CHECK_SCOPE_DETAILS_TAG)
            )
            for index in range(5):
                self.assertFalse(
                    dpg.does_item_exist(
                        f"diagnostics_trust_self_check_boundary_{index}"
                    )
                )
                self.assertTrue(
                    dpg.does_item_exist(
                        f"diagnostics_trust_self_check_claim_{index}"
                    )
                )
                self.assertTrue(
                    dpg.does_item_exist(
                        f"diagnostics_trust_self_check_evidence_{index}"
                    )
                )
            extra_tag = "diagnostics_trust_self_check_boundary_extra_1"
            self.assertTrue(dpg.does_item_exist(extra_tag))
            self.assertIn(
                "app-footprint check, not a whole-PC or game-compatibility clearance",
                dpg.get_value(extra_tag),
            )
        finally:
            dpg.destroy_context()

    def test_trust_self_check_mounts_model_fingerprint_block_when_collected(self) -> None:
        shell = self._shell()
        shell.device_service.state.model_fingerprint = ModelFingerprint(
            vid=0x413D,
            pid=0x2104,
            version_number=0x0124,
            product_string="ZD Ultimate Legend",
            manufacturer_string="ZD",
            usage_page=0xFF00,
            usage=0x0001,
            input_report_len=64,
            output_report_len=65,
            feature_report_len=17,
            button_caps_count=10,
            value_caps_count=6,
            interface_inventory=InterfaceInventory(count=3, mi_indices=(0, 1, 2)),
        )
        dpg.create_context()
        try:
            _build_in_fresh_context(shell)

            self.assertTrue(
                dpg.does_item_exist(diagnostics.TRUST_SELF_CHECK_MODEL_FINGERPRINT_TAG)
            )
            self.assertIn(
                "Fingerprint digest",
                dpg.get_value("diagnostics_model_fingerprint_row_0"),
            )
            self.assertEqual(
                dpg.get_value("diagnostics_model_fingerprint_basis"),
                "Write validation basis: ZD Ultimate Legend (wired USB)",
            )
        finally:
            dpg.destroy_context()

    def test_trust_self_check_model_fingerprint_block_tracks_late_arrival(self) -> None:
        # G3: the fingerprint is collected asynchronously (~2.5s after connect),
        # so the Diagnostics trust card is first built with model_fingerprint=None
        # (block absent). A later rebuild that sees it must mount the block, and a
        # rebuild after it clears must drop it (symmetric).
        shell = self._shell()
        fingerprint = ModelFingerprint(
            vid=0x413D,
            pid=0x2104,
            interface_inventory=InterfaceInventory(count=1, mi_indices=(2,)),
        )
        tag = diagnostics.TRUST_SELF_CHECK_MODEL_FINGERPRINT_TAG

        # Built before the fingerprint arrives: block absent.
        shell.device_service.state.model_fingerprint = None
        dpg.create_context()
        try:
            _build_in_fresh_context(shell)
            self.assertFalse(dpg.does_item_exist(tag))
        finally:
            dpg.destroy_context()

        # Fingerprint arrives; the rebuild mounts the block.
        shell.device_service.state.model_fingerprint = fingerprint
        dpg.create_context()
        try:
            _build_in_fresh_context(shell)
            self.assertTrue(dpg.does_item_exist(tag))
        finally:
            dpg.destroy_context()

        # Symmetric: the fingerprint clears; the rebuild drops the block.
        shell.device_service.state.model_fingerprint = None
        dpg.create_context()
        try:
            _build_in_fresh_context(shell)
            self.assertFalse(dpg.does_item_exist(tag))
        finally:
            dpg.destroy_context()

    def test_drivers_extra_boundary_is_visible_not_inside_scope_details(self) -> None:
        shell = self._shell()
        dpg.create_context()
        try:
            _build_in_fresh_context(shell)
            extra_tag = "diagnostics_trust_self_check_boundary_extra_1"

            self.assertTrue(dpg.does_item_exist(extra_tag))
            self.assertIn(
                "app-footprint check, not a whole-PC or game-compatibility clearance",
                dpg.get_value(extra_tag),
            )
            parent = dpg.get_item_info(extra_tag)["parent"]
            self.assertNotEqual(
                dpg.get_item_alias(parent),
                diagnostics.TRUST_SELF_CHECK_SCOPE_DETAILS_TAG,
                "Drivers-specific qualifier must render inline with the row, "
                "not inside the default-collapsed Scope details node.",
            )
        finally:
            dpg.destroy_context()

    def test_front_door_focus_is_one_shot_and_targets_real_guidance_tags(self) -> None:
        # REVISION 5: card targets are child windows and must NOT receive
        # keyboard focus (focus_item's own ensure-visible scroll caused the
        # windowed overscroll); only the evidence_card BUTTON keeps it. The
        # consume stays one-shot for every target.
        card_type = "mvAppItemType::mvChildWindow"
        for target, expected_tag, focusable in (
            ("self_check", diagnostics.TRUST_SELF_CHECK_CARD_TAG, False),
            ("compat_report", diagnostics.COMPAT_REPORT_CARD_TAG, False),
            ("evidence_card", diagnostics.SHARE_CARD_COPY_TAG, True),
        ):
            with self.subTest(target=target):
                shell = self._shell()
                setattr(shell, trust_front_door.TRUST_FRONT_DOOR_FOCUS_ATTR, target)
                fake_dpg = MagicMock()
                fake_dpg.does_item_exist.return_value = True
                fake_dpg.focus_item = MagicMock()
                fake_dpg.get_item_type.side_effect = lambda item, _f=focusable: (
                    "mvAppItemType::mvButton"
                    if (_f and item == diagnostics.SHARE_CARD_COPY_TAG)
                    else card_type
                    if item
                    in (
                        diagnostics.TRUST_SELF_CHECK_CARD_TAG,
                        diagnostics.COMPAT_REPORT_CARD_TAG,
                    )
                    else "mvAppItemType::mvGroup"
                )

                with patch.object(diagnostics, "dpg", fake_dpg):
                    diagnostics._consume_trust_front_door_focus(shell)

                self.assertIsNone(
                    getattr(shell, trust_front_door.TRUST_FRONT_DOOR_FOCUS_ATTR)
                )
                if focusable:
                    fake_dpg.focus_item.assert_called_once_with(expected_tag)
                else:
                    fake_dpg.focus_item.assert_not_called()

    def test_stale_warning_pinned_above_tab_bar(self) -> None:
        shell = self._shell()
        shell.device_service.state.data_freshness = "stale"
        dpg.create_context()
        try:
            _build_in_fresh_context(shell)
            root = (dpg.get_item_children("content_region", 1) or [None])[0]
            kids = dpg.get_item_children(root, 1) or []
            tab_bar_idx = next(
                i for i, k in enumerate(kids)
                if dpg.get_item_alias(k) == "diagnostics_tab_bar"
            )
            warning_idx = next(
                i for i, k in enumerate(kids)
                if dpg.get_item_alias(k) == diagnostics.STALE_WARNING_TAG
            )
            self.assertTrue(dpg.get_item_configuration(kids[warning_idx])["show"])
            self.assertLess(
                warning_idx,
                tab_bar_idx,
                "Stale warning must render as a direct sibling ABOVE the tab bar, "
                "never tucked behind a tab.",
            )
        finally:
            dpg.destroy_context()

    def test_no_card_directly_above_tab_bar_when_fresh(self) -> None:
        shell = self._shell()
        shell.device_service.state.data_freshness = "fresh"
        dpg.create_context()
        try:
            _build_in_fresh_context(shell)
            root = (dpg.get_item_children("content_region", 1) or [None])[0]
            kids = dpg.get_item_children(root, 1) or []
            child_window_idxs = [
                i for i, k in enumerate(kids)
                if dpg.get_item_type(k).endswith("mvChildWindow")
            ]
            self.assertFalse(
                dpg.get_item_configuration(diagnostics.STALE_WARNING_TAG)["show"]
            )
            # Tab content cards are nested inside the tabs, not direct children
            # of the screen root; the hidden stale card is in its own group.
            self.assertEqual(
                child_window_idxs, [],
                "No card should render directly under the screen root when fresh.",
            )
        finally:
            dpg.destroy_context()

    def test_active_tab_persists_across_rebuild(self) -> None:
        shell = self._shell()
        shell.diagnostics_active_tab = "guidance"
        dpg.create_context()
        try:
            _build_in_fresh_context(shell)
            selected = dpg.get_value("diagnostics_tab_bar")
            if isinstance(selected, int):
                selected = dpg.get_item_alias(selected)
            self.assertEqual(selected, "diag_tab_guidance")
        finally:
            dpg.destroy_context()

    def test_a_tab_that_is_gone_leaves_the_default_one(self) -> None:
        # Versions before this one had a Developer tab.
        shell = self._shell()
        shell.diagnostics_active_tab = "developer"
        dpg.create_context()
        try:
            _build_in_fresh_context(shell)  # must not raise
        finally:
            dpg.destroy_context()


class DiagnosticsTabPersistenceHelpersTests(unittest.TestCase):
    """Pure-function + callback coverage for the active-tab persistence."""

    def test_tab_id_tag_roundtrip(self) -> None:
        for tab_id in diagnostics.DIAGNOSTICS_TAB_IDS:
            tag = diagnostics._diag_tab_id_to_tag(tab_id)
            self.assertEqual(tag, f"diag_tab_{tab_id}")
            self.assertEqual(diagnostics._diag_tab_tag_to_id(tag), tab_id)

    def test_unknown_id_and_tag_default_to_status(self) -> None:
        self.assertEqual(diagnostics._diag_tab_id_to_tag("bogus"), "diag_tab_status")
        self.assertEqual(diagnostics._diag_tab_tag_to_id("diag_tab_bogus"), "status")
        self.assertEqual(diagnostics._diag_tab_tag_to_id("not_a_tab_tag"), "status")

    def test_remember_active_tab_stores_id_on_shell(self) -> None:
        shell = MagicMock()
        diagnostics._remember_active_tab(shell, "diag_tab_actions")
        self.assertEqual(shell.diagnostics_active_tab, "actions")

    def test_tab_bar_callback_updates_active_tab(self) -> None:
        i18n.set_locale("en")
        settings = AppSettings()
        shell = make_shell(settings_service=MagicMock(), settings=settings)
        dpg.create_context()
        try:
            _build_in_fresh_context(shell)
            callback = dpg.get_item_callback("diagnostics_tab_bar")
            self.assertIsNotNone(callback)
            callback("diagnostics_tab_bar", "diag_tab_guidance", None)
            self.assertEqual(shell.diagnostics_active_tab, "guidance")
        finally:
            dpg.destroy_context()

    def test_tag_to_id_resolves_real_integer_item_id(self) -> None:
        # Real Dear PyGui hands the tab_bar callback the selected tab's INTEGER
        # item id as app_data, not the "diag_tab_*" alias string the tests
        # above inject. Before the fix, str(<int id>) never matched the
        # "diag_tab_" prefix and every real selection fell through to the
        # "status" default, silently resetting the persisted tab (the v2.6.1
        # consent-gate "How to verify this" lands on Status bug). Resolve a
        # REAL int id from a REAL built tab to guard the integer-app_data path
        # a mocked string invocation cannot exercise.
        i18n.set_locale("en")
        settings = AppSettings()
        shell = make_shell(settings_service=MagicMock(), settings=settings)
        dpg.create_context()
        try:
            _build_in_fresh_context(shell)
            for tab_id in ("guidance", "actions", "status"):
                int_id = dpg.get_alias_id(f"diag_tab_{tab_id}")
                self.assertIsInstance(int_id, int)
                self.assertNotEqual(int_id, 0)
                self.assertEqual(
                    diagnostics._diag_tab_tag_to_id(int_id),
                    tab_id,
                    f"integer item id for diag_tab_{tab_id} misresolved",
                )
            # And through the persistence callback itself.
            guidance_id = dpg.get_alias_id("diag_tab_guidance")
            diagnostics._remember_active_tab(shell, guidance_id)
            self.assertEqual(shell.diagnostics_active_tab, "guidance")
        finally:
            dpg.destroy_context()


class DiagnosticsTrustMatrixTests(unittest.TestCase):
    """Provenance ("What we know right now") matrix: placement, the live
    build-then-arrive refresh through the real refresh_shell hook (both
    directions), the never-upgrade guard, and the 4th front-door link."""

    _UNIT_A = "unit-a-identity"

    def setUp(self) -> None:
        i18n._loaded.clear()
        i18n._reverse_en.clear()
        i18n.set_locale("en")

    def _shell(self):
        settings = AppSettings()
        shell = make_shell(settings_service=MagicMock(), settings=settings)
        return shell

    def _mark_connected_and_read(self, shell) -> None:
        state = shell.device_service.state
        state.connection_state = "connected"
        state.stable_identifier = self._UNIT_A
        state.data_freshness = "fresh"
        state.firmware_version = "1.18"
        # Firmware's only real source is the official ZD app UI scrape (not a
        # device read); active profile here comes from a verified protocol
        # switch. The chips must differ: firmware -> "From the official app",
        # profile -> "Verified from device".
        state.summary_sources["firmware"] = "official_app_ui"
        state.summary_sources["active_profile"] = "protocol"
        # A genuine protocol switch verified for THIS connection — the flag the
        # matrix's "Verified from device" profile chip now requires (a sticky
        # "protocol" source alone no longer earns it; see the disconnect
        # downgrade in device_service.refresh_state).
        state.active_profile_protocol_verified_this_connection = True
        state.model_fingerprint = ModelFingerprint(
            vid=0x413D,
            pid=0x2104,
            interface_inventory=InterfaceInventory(count=1, mi_indices=(2,)),
        )
        shell.last_controller_snapshot = empty_snapshot()
        shell.last_snapshot_ts = 1.0
        shell.last_snapshot_identity = self._UNIT_A

    def _label(self, index: int) -> str:
        return dpg.get_value(diagnostics._trust_matrix_label_tag(index))

    def test_card_and_row_tags_mount_below_self_check(self) -> None:
        shell = self._shell()
        dpg.create_context()
        try:
            _build_in_fresh_context(shell)
            self.assertTrue(dpg.does_item_exist(diagnostics.TRUST_MATRIX_CARD_TAG))
            for index in range(6):
                self.assertTrue(
                    dpg.does_item_exist(diagnostics._trust_matrix_claim_tag(index))
                )
                self.assertTrue(
                    dpg.does_item_exist(diagnostics._trust_matrix_label_tag(index))
                )
                self.assertTrue(
                    dpg.does_item_exist(diagnostics._trust_matrix_why_tag(index))
                )
        finally:
            dpg.destroy_context()

    def test_unknown_at_build_before_any_device(self) -> None:
        shell = self._shell()
        dpg.create_context()
        try:
            _build_in_fresh_context(shell)
            # Rows 0-4 (identity/firmware/profile/settings/fingerprint) unknown.
            for index in range(5):
                self.assertEqual(
                    self._label(index),
                    i18n.t("trust_matrix.label.unknown"),
                    f"row {index} should be unknown before any device",
                )
            # Row 5 (applied) is a POLICY row, not an evidence row: it derives
            # from no signal, so at REAL render time — with no device ever
            # connected — its chip must read "Verification policy" and must not
            # be ANY evidence chip. It used to render "Verified by read-back" in
            # the good/green color right here, in a matrix whose other five rows
            # correctly said they knew nothing.
            self.assertEqual(self._label(5), i18n.t("trust_matrix.label.policy"))
            for evidence in ("verified", "inferred", "unknown"):
                self.assertNotEqual(
                    self._label(5),
                    i18n.t(f"trust_matrix.label.{evidence}"),
                    f"policy row must not wear the {evidence} chip",
                )
        finally:
            dpg.destroy_context()

    def test_read_arrival_flips_rows_to_verified_through_refresh_shell(self) -> None:
        # Build FIRST (nothing read), THEN the read/fingerprint arrive and the
        # real refresh_shell hook must flip the labels live — no rebuild. The
        # chips are SOURCE-AWARE: identity/settings/fingerprint verify from the
        # live device, active profile verifies from a protocol switch, but
        # firmware's only source is the official-app scrape — so it must show
        # the "From the official app" chip, NOT "Verified from device".
        shell = self._shell()
        dpg.create_context()
        try:
            _build_in_fresh_context(shell)
            self.assertEqual(self._label(0), i18n.t("trust_matrix.label.unknown"))

            self._mark_connected_and_read(shell)
            shell.refresh_shell()

            for index in (0, 2, 3, 4):
                self.assertEqual(
                    self._label(index),
                    i18n.t("trust_matrix.label.verified"),
                    f"row {index} should be verified after read arrival",
                )
            # Firmware (row 1): official-app source, never "Verified from device".
            self.assertEqual(
                self._label(1), i18n.t("trust_matrix.label.official_app")
            )
            self.assertNotEqual(
                self._label(1), i18n.t("trust_matrix.label.verified")
            )
        finally:
            dpg.destroy_context()

    def test_firmware_source_flip_after_build_updates_chip_live(self) -> None:
        # Ordering guard: the in-place refresh re-derives rows each tick, so a
        # summary_source that changes AFTER the card is built must move the chip.
        # Start with an official-app firmware value, then simulate a (future)
        # protocol firmware read landing and confirm the chip upgrades live.
        shell = self._shell()
        dpg.create_context()
        try:
            _build_in_fresh_context(shell)
            self._mark_connected_and_read(shell)
            shell.refresh_shell()
            self.assertEqual(
                self._label(1), i18n.t("trust_matrix.label.official_app")
            )

            shell.device_service.state.summary_sources["firmware"] = "protocol"
            shell.refresh_shell()
            self.assertEqual(self._label(1), i18n.t("trust_matrix.label.verified"))
        finally:
            dpg.destroy_context()

    def test_disconnect_downgrades_verified_rows_bidirectionally(self) -> None:
        # Built verified, then a disconnect must demote rows back down — the
        # honest direction.
        shell = self._shell()
        self._mark_connected_and_read(shell)
        dpg.create_context()
        try:
            _build_in_fresh_context(shell)
            self.assertEqual(self._label(0), i18n.t("trust_matrix.label.verified"))

            # Disconnect: identity/values retained, live unit gone, fingerprint
            # cleared (device_service clears it off the ZD).
            state = shell.device_service.state
            state.connection_state = "no_device"
            state.data_freshness = "stale"
            state.stable_identifier = "unknown"
            state.model_fingerprint = None
            shell.refresh_shell()

            self.assertEqual(self._label(0), i18n.t("trust_matrix.label.inferred"))
            self.assertEqual(self._label(1), i18n.t("trust_matrix.label.inferred"))
            self.assertEqual(self._label(2), i18n.t("trust_matrix.label.inferred"))
            self.assertEqual(self._label(3), i18n.t("trust_matrix.label.inferred"))
            self.assertEqual(self._label(4), i18n.t("trust_matrix.label.unknown"))
        finally:
            dpg.destroy_context()

    def test_retained_settings_never_shown_as_verified(self) -> None:
        # Never-upgrade guard at the UI seam: a retained snapshot with no live
        # unit must render inferred, never "Verified from device".
        shell = self._shell()
        shell.device_service.state.connection_state = "no_device"
        shell.device_service.state.data_freshness = "stale"
        shell.last_controller_snapshot = empty_snapshot()
        shell.last_snapshot_ts = 1.0
        shell.last_snapshot_identity = self._UNIT_A
        dpg.create_context()
        try:
            _build_in_fresh_context(shell)
            self.assertEqual(self._label(3), i18n.t("trust_matrix.label.inferred"))
            self.assertNotEqual(self._label(3), i18n.t("trust_matrix.label.verified"))
        finally:
            dpg.destroy_context()

    def test_partial_read_shows_count_qualifier_live(self) -> None:
        shell = self._shell()
        dpg.create_context()
        try:
            _build_in_fresh_context(shell)
            self._mark_connected_and_read(shell)
            shell.last_snapshot_skipped_fields = 4
            # A later read for something else isn't the one on screen.
            shell.settings_service.last_read_skipped_fields = 9
            shell.refresh_shell()

            qualifier_tag = diagnostics._trust_matrix_qualifier_tag(3)
            self.assertEqual(self._label(3), i18n.t("trust_matrix.label.verified"))
            self.assertTrue(dpg.is_item_shown(qualifier_tag))
            self.assertIn("4", dpg.get_value(qualifier_tag))
        finally:
            dpg.destroy_context()

    def test_front_door_fourth_link_targets_matrix_card(self) -> None:
        # The appended link reaches the matrix card, and the focus map resolves.
        targets = {link.target for link in trust_front_door.TRUST_FRONT_DOOR_LINKS}
        self.assertIn("trust_matrix", targets)
        self.assertEqual(
            diagnostics._TRUST_FRONT_DOOR_FOCUS_TARGETS["trust_matrix"],
            diagnostics.TRUST_MATRIX_CARD_TAG,
        )

    def test_front_door_matrix_consume_is_one_shot_and_skips_card_focus(self) -> None:
        # REVISION 5: the matrix card is a child_window, so the consume must
        # NOT keyboard-focus it (focus_item's own ensure-visible scroll caused
        # the windowed overscroll); the anchor scroll is the whole mechanism.
        # The focus attr is still consumed exactly once.
        shell = self._shell()
        setattr(shell, trust_front_door.TRUST_FRONT_DOOR_FOCUS_ATTR, "trust_matrix")
        fake_dpg = MagicMock()
        fake_dpg.does_item_exist.return_value = True
        fake_dpg.focus_item = MagicMock()
        fake_dpg.get_item_type.side_effect = lambda item: (
            "mvAppItemType::mvChildWindow"
            if item == diagnostics.TRUST_MATRIX_CARD_TAG
            else "mvAppItemType::mvGroup"
        )
        with patch.object(diagnostics, "dpg", fake_dpg):
            diagnostics._consume_trust_front_door_focus(shell)
        self.assertIsNone(
            getattr(shell, trust_front_door.TRUST_FRONT_DOOR_FOCUS_ATTR)
        )
        fake_dpg.focus_item.assert_not_called()


class DiagnosticsFrontDoorScrollTests(unittest.TestCase):
    """The front-door consume must SCROLL the target card into view.

    REVISION 5 lessons enforced by these fakes (mock-validated geometry was
    hardware-falsified TWICE — container identity, then coordinate frames):

    - what scrolls is the page's own root, and the windows around it have no
      scroll range;
    - ``get_item_rect_min`` RAISES KeyError for every item, because real
      child_window items expose no rect_min (the REVISION-4 math silently
      never ran) — any future rect-based math fails these tests loudly;
    - offsets come from ``get_item_pos`` (window-relative layout positions,
      probe-verified), re-based across intervening child windows;
    - card targets are typed as child windows, so focus_item must NOT fire
      for them (its own ensure-visible scroll caused the windowed
      overscroll); the evidence_card BUTTON keeps focus.

    The shell is a real AppShell whose unarmed _defer_ui_call seam runs
    attempts inline."""

    _ROOT = "diagnostics_root"
    _AROUND = frame.BODY_TAG
    _SHARE = diagnostics.SHARE_CARD_TAG
    _CHILD_WINDOW = "mvAppItemType::mvChildWindow"

    def setUp(self) -> None:
        i18n._loaded.clear()
        i18n._reverse_en.clear()
        i18n.set_locale("en")

    def _shell(self, target: str):
        settings = AppSettings()
        shell = make_shell(settings_service=MagicMock(), settings=settings)
        setattr(shell, trust_front_door.TRUST_FRONT_DOOR_FOCUS_ATTR, target)
        return shell

    def _fake_dpg(
        self,
        *,
        target_tag: str,
        target_is_button: bool = False,
        target_pos_y: float = 995.0,
        scroll: float = 0.0,
        scroll_max: float = 1600.0,
        share_card_pos_y: float = 1650.0,
    ) -> MagicMock:
        fake = MagicMock()
        fake.does_item_exist.return_value = True
        # card -> guidance tab -> tab bar -> root (child_window) -> page body
        # (child_window) -> content_region (child_window) -> window. A BUTTON
        # target additionally nests inside the share card
        # (child_window) via a horizontal group, exercising the pos re-basing
        # across an intermediate window.
        if target_is_button:
            parents = {
                target_tag: "share_card_button_row",
                "share_card_button_row": self._SHARE,
                self._SHARE: "diag_tab_guidance",
            }
        else:
            parents = {target_tag: "diag_tab_guidance"}
        parents.update(
            {
                "diag_tab_guidance": "diagnostics_tab_bar",
                "diagnostics_tab_bar": self._ROOT,
                self._ROOT: self._AROUND,
                self._AROUND: "content_region",
                "content_region": "primary_window",
                "primary_window": 0,
            }
        )
        types = {
            target_tag: (
                "mvAppItemType::mvButton" if target_is_button else self._CHILD_WINDOW
            ),
            "share_card_button_row": "mvAppItemType::mvGroup",
            self._SHARE: self._CHILD_WINDOW,
            "diag_tab_guidance": "mvAppItemType::mvTab",
            "diagnostics_tab_bar": "mvAppItemType::mvTabBar",
            self._ROOT: self._CHILD_WINDOW,
            self._AROUND: self._CHILD_WINDOW,
            "content_region": self._CHILD_WINDOW,
            "primary_window": "mvAppItemType::mvWindowAppItem",
        }
        ranges = {
            self._ROOT: scroll_max,
            self._AROUND: 0.0,
            "content_region": 0.0,
            self._SHARE: 0.0,
        }
        # Window-relative layout positions (get_item_pos): a button's pos is
        # relative to the SHARE CARD (its containing window); a card's pos and
        # the share card's pos are relative to the ROOT.
        pos = {
            target_tag: target_pos_y,
            self._SHARE: share_card_pos_y,
            self._ROOT: 66.0,
            self._AROUND: 0.0,
        }
        fake.get_item_parent.side_effect = lambda item: parents.get(item, 0)
        fake.get_item_type.side_effect = lambda item: types.get(
            item, "mvAppItemType::mvGroup"
        )
        fake.get_y_scroll_max.side_effect = lambda item: ranges.get(item, 0.0)
        fake.get_y_scroll.side_effect = (
            lambda item: scroll if item == self._ROOT else 0.0
        )
        fake.get_item_pos.side_effect = lambda item: (0.0, pos.get(item, 0.0))

        def raise_rect_min(item):
            # Real child_window state has NO rect_min; the REVISION-4 rect
            # math died on this silently. Raise for EVERY item so any future
            # rect-based anchor math fails these tests loudly.
            raise KeyError("rect_min")

        fake.get_item_rect_min.side_effect = raise_rect_min
        return fake

    def test_the_page_scrolls_and_not_what_is_around_it(self) -> None:
        # It goes by the card's window-relative pos, and does NOT focus the card
        # (child_window focus issues its own overscrolling ensure-visible).
        shell = self._shell("trust_matrix")
        fake = self._fake_dpg(
            target_tag=diagnostics.TRUST_MATRIX_CARD_TAG,
            target_pos_y=995.0,
        )
        with patch.object(diagnostics, "dpg", fake):
            diagnostics._consume_trust_front_door_focus(shell)

        expected = 995.0 - diagnostics._TRUST_FRONT_DOOR_SCROLL_MARGIN
        self.assertGreater(expected, 0.0)
        fake.set_y_scroll.assert_called_once_with(self._ROOT, expected)
        fake.focus_item.assert_not_called()

    def test_generic_path_offset_is_absolute_regardless_of_current_scroll(self) -> None:
        # compat_report proves the walk is generic, and the pos-derived offset
        # is ABSOLUTE content space — a pre-existing scroll must not shift it
        # (the rect math folded current scroll in; pos math must not).
        shell = self._shell("compat_report")
        fake = self._fake_dpg(
            target_tag=diagnostics.COMPAT_REPORT_CARD_TAG,
            target_pos_y=700.0,
            scroll=250.0,
        )
        with patch.object(diagnostics, "dpg", fake):
            diagnostics._consume_trust_front_door_focus(shell)

        expected = 700.0 - diagnostics._TRUST_FRONT_DOOR_SCROLL_MARGIN
        fake.set_y_scroll.assert_called_once_with(self._ROOT, expected)
        fake.focus_item.assert_not_called()

    def test_button_target_rebases_across_share_card_and_keeps_focus(self) -> None:
        # evidence_card points at a BUTTON nested inside the share card: its
        # pos is share-card-relative, so the walk must add the share card's
        # own root-relative pos (window re-basing), and the button —
        # an actionable control, not a card — KEEPS keyboard focus.
        shell = self._shell("evidence_card")
        fake = self._fake_dpg(
            target_tag=diagnostics.SHARE_CARD_COPY_TAG,
            target_is_button=True,
            target_pos_y=90.0,
            share_card_pos_y=1650.0,
            scroll_max=2000.0,
        )
        with patch.object(diagnostics, "dpg", fake):
            diagnostics._consume_trust_front_door_focus(shell)

        expected = (90.0 + 1650.0) - diagnostics._TRUST_FRONT_DOOR_SCROLL_MARGIN
        fake.set_y_scroll.assert_called_once_with(self._ROOT, expected)
        fake.focus_item.assert_called_once_with(diagnostics.SHARE_CARD_COPY_TAG)

    def test_unmeasured_pos_retries_then_falls_back_on_final_attempt(self) -> None:
        # A scrollable ancestor exists but layout positions are zeroed:
        # non-final attempts fail (re-queued inline through the unarmed seam)
        # and the FINAL attempt applies the proportional last resort to the
        # found container — never a zero-pos "measurement". No focus: card.
        shell = self._shell("trust_matrix")
        fake = self._fake_dpg(
            target_tag=diagnostics.TRUST_MATRIX_CARD_TAG,
            target_pos_y=0.0,
        )
        with patch.object(diagnostics, "dpg", fake):
            diagnostics._consume_trust_front_door_focus(shell)

        expected = 1600.0 * diagnostics._TRUST_FRONT_DOOR_FALLBACK_SCROLL_FRACTIONS[
            "trust_matrix"
        ]
        self.assertGreater(expected, 0.0)
        fake.set_y_scroll.assert_called_once_with(self._ROOT, expected)
        fake.focus_item.assert_not_called()

    def test_nothing_scrollable_requeues_bounded_through_defer_seam(self) -> None:
        # No ancestor advertises a scroll range: the anchor re-queues itself
        # through shell._defer_ui_call (a later drain pass when armed),
        # executes on subsequent drains, and stops at the attempt cap —
        # never scrolling, never raising, never focusing a card target.
        shell = self._shell("trust_matrix")
        queued: list = []
        shell._defer_ui_call = queued.append
        fake = self._fake_dpg(
            target_tag=diagnostics.TRUST_MATRIX_CARD_TAG,
            scroll_max=0.0,
        )
        with patch.object(diagnostics, "dpg", fake):
            diagnostics._consume_trust_front_door_focus(shell)
            # The consume queues attempt 1; nothing ran inline.
            self.assertEqual(len(queued), 1)
            executed = 0
            drain_cap = diagnostics._TRUST_FRONT_DOOR_ANCHOR_MAX_ATTEMPTS + 5
            while queued and executed < drain_cap:
                queued.pop(0)()
                executed += 1

        self.assertEqual(
            executed, diagnostics._TRUST_FRONT_DOOR_ANCHOR_MAX_ATTEMPTS
        )
        fake.set_y_scroll.assert_not_called()
        fake.focus_item.assert_not_called()

    def test_no_scroll_when_content_fits(self) -> None:
        # All ranges zero and inline execution: the bounded attempts exhaust
        # synchronously and the last-resort proportional scroll no-ops on a
        # zero-range container. Card target -> no focus either.
        shell = self._shell("trust_matrix")
        fake = self._fake_dpg(
            target_tag=diagnostics.TRUST_MATRIX_CARD_TAG,
            scroll_max=0.0,
        )
        with patch.object(diagnostics, "dpg", fake):
            diagnostics._consume_trust_front_door_focus(shell)

        fake.set_y_scroll.assert_not_called()
        fake.focus_item.assert_not_called()

    def test_missing_items_never_raise_or_scroll(self) -> None:
        shell = self._shell("trust_matrix")
        fake = MagicMock()
        fake.does_item_exist.return_value = False
        with patch.object(diagnostics, "dpg", fake):
            diagnostics._consume_trust_front_door_focus(shell)  # must not raise

        fake.set_y_scroll.assert_not_called()
        fake.focus_item.assert_not_called()


class DiagnosticsTextWidthTests(unittest.TestCase):
    """Text isn't wider than a card is in the smallest window."""

    def test_all_text_wraps_inside_the_narrowest_card(self) -> None:
        shell = make_shell(settings_service=MagicMock(), settings=AppSettings())
        with _DiagnosticsChildWindowRecorder() as rec:
            diagnostics.build(shell, "content_region")

        in_a_card = (
            frame.column_width(app_shell._WINDOWED_VIEWPORT_MIN_WIDTH - frame.MENU_WIDTH)
            - 2 * components._CARD_PADDING
        )
        wraps = [item["wrap"] for item in rec.text_items if item.get("wrap")]
        self.assertTrue(wraps)
        self.assertLessEqual(max(wraps), in_a_card)


class DiagnosticsFrontDoorScrollIsolatedTests(unittest.TestCase):
    """Real-render gate for the anchor geometry AND timing (REVISION 5 + 6):
    mock-validated behavior was hardware-falsified three times, so the
    isolated child builds the REAL Diagnostics screen in a REAL viewport per
    shape — including the operator's actual maximized geometry (2576x1408) —
    and gates the landing position ([0, 40]px of the discovered container's
    visible top) plus the drain-from-frame-0 timing that exposed the attempt
    budget. One subprocess per method — a second DPG context in one process
    hits the known teardown segfault."""

    _METHODS = (
        "test_anchor_lands_matrix_card_at_container_top",
        "test_maximized_anchor_lands_matrix_card_at_container_top",
        "test_real_timing_anchor_scrolls",
        "test_maximized_real_timing_anchor_scrolls",
    )

    def test_isolated_real_render_anchor_geometry(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        for method in self._METHODS:
            with self.subTest(method=method):
                test_id = (
                    "tests.isolated_diagnostics_frontdoor_scroll."
                    f"IsolatedDiagnosticsFrontDoorScrollTest.{method}"
                )
                try:
                    result = subprocess.run(
                        [sys.executable, "-m", "unittest", test_id],
                        cwd=repo_root,
                        capture_output=True,
                        text=True,
                        timeout=120,
                    )
                except subprocess.TimeoutExpired as exc:
                    output_parts: list[str] = []
                    for part in (exc.stdout, exc.stderr):
                        if isinstance(part, bytes):
                            output_parts.append(part.decode(errors="replace"))
                        elif part:
                            output_parts.append(part)
                    self.fail(
                        "Isolated front-door scroll child hung (native render "
                        "hang class).\n\nChild output before timeout:\n"
                        + "\n".join(output_parts)
                    )

                output = "\n".join(
                    part for part in (result.stdout, result.stderr) if part
                )
                if any(line.strip() == "OK" for line in output.splitlines()):
                    continue
                self.fail(
                    "Isolated front-door scroll test did not report unittest OK.\n"
                    f"Return code: {result.returncode}\n"
                    f"Command: {sys.executable} -m unittest {test_id}\n\n"
                    f"Child output:\n{output}"
                )


class DiagnosticsFrontDoorLandingIsolatedTests(unittest.TestCase):
    """Real-render gate for the trust front door's first shown tab.

    Diagnostics creates Status first and selects the persisted Guidance tab in
    the same build pass. The isolated child observes the REAL tab bar from the
    pre-render frame-0 state through settling and fails if Status is selected
    for any frame. One subprocess per method — a second DPG context in one
    process hits the known teardown segfault. Timeout-wrapped for the native
    render-hang class."""

    _METHODS = (
        "test_trust_matrix_shows_guidance_on_every_frame",
        "test_self_check_shows_guidance_on_every_frame",
    )

    def test_isolated_real_render_frontdoor_landing(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        for method in self._METHODS:
            with self.subTest(method=method):
                test_id = (
                    "tests.isolated_diagnostics_frontdoor_landing."
                    f"IsolatedDiagnosticsFrontDoorLandingTest.{method}"
                )
                try:
                    result = subprocess.run(
                        [sys.executable, "-m", "unittest", test_id],
                        cwd=repo_root,
                        capture_output=True,
                        text=True,
                        timeout=120,
                    )
                except subprocess.TimeoutExpired as exc:
                    output_parts: list[str] = []
                    for part in (exc.stdout, exc.stderr):
                        if isinstance(part, bytes):
                            output_parts.append(part.decode(errors="replace"))
                        elif part:
                            output_parts.append(part)
                    self.fail(
                        "Isolated front-door landing child hung (native render "
                        "hang class).\n\nChild output before timeout:\n"
                        + "\n".join(output_parts)
                    )

                output = "\n".join(
                    part for part in (result.stdout, result.stderr) if part
                )
                if any(line.strip() == "OK" for line in output.splitlines()):
                    continue
                self.fail(
                    "Isolated front-door landing test did not report unittest OK.\n"
                    f"Return code: {result.returncode}\n"
                    f"Command: {sys.executable} -m unittest {test_id}\n\n"
                    f"Child output:\n{output}"
                )


class DiagnosticsPrecedingTabTests(unittest.TestCase):
    """The first-visible-tab guard's tab-order arithmetic.

    Pure functions, so this runs in the mocked suite — the REAL-render
    behaviour they exist to prevent is gated separately by
    ``DiagnosticsTabPersistenceIsolatedTests``.
    """

    def test_preceding_tabs_for_each_position(self) -> None:
        mounted = ("status", "actions", "guidance")
        self.assertEqual(diagnostics._preceding_tab_tags("status", mounted), ())
        self.assertEqual(
            diagnostics._preceding_tab_tags("actions", mounted), ("diag_tab_status",)
        )
        self.assertEqual(
            diagnostics._preceding_tab_tags("guidance", mounted),
            ("diag_tab_status", "diag_tab_actions"),
        )

    def test_a_tab_that_is_gone_hides_nothing(self) -> None:
        """The regression this guard must never cause: a blank tab bar.

        Treating every mounted tab as "preceding" would hide the WHOLE bar for a
        frame.
        """

        self.assertEqual(
            diagnostics._preceding_tab_tags(
                "developer", ("status", "actions", "guidance")
            ),
            (),
        )

    def test_unknown_tab_id_hides_nothing(self) -> None:
        self.assertEqual(
            diagnostics._preceding_tab_tags("bogus", ("status", "actions", "guidance")),
            (),
        )


class DiagnosticsTabPersistenceIsolatedTests(unittest.TestCase):
    """Real-render gate for active-tab persistence under REAL DPG.

    The tab_bar callback's app_data is the selected tab's INTEGER item id
    under real Dear PyGui, but the mocked suite injects the alias STRING — so
    ``_diag_tab_tag_to_id`` matched only the string form and every real
    selection fell through to the ``status`` default, silently resetting the
    persisted tab. That surfaced as the forced first-run consent-gate "How to
    verify this" link landing on Status instead of Guidance (v2.6.1 CU smoke).
    The isolated child drives the REAL integer-app_data callback across
    rendered frames and gates that the selection survives a rebuild. One
    subprocess per method — a second DPG context in one process hits the known
    teardown segfault."""

    _METHODS = (
        "test_trust_surface_selection_survives_rebuild",
        "test_presence_rebuild_after_focus_consumed_holds_guidance",
        "test_real_user_tab_selection_persists_across_rebuild",
    )

    def test_isolated_real_render_tab_persistence(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        for method in self._METHODS:
            with self.subTest(method=method):
                test_id = (
                    "tests.isolated_diagnostics_tab_persistence."
                    f"IsolatedDiagnosticsTabPersistenceTest.{method}"
                )
                try:
                    result = subprocess.run(
                        [sys.executable, "-m", "unittest", test_id],
                        cwd=repo_root,
                        capture_output=True,
                        text=True,
                        timeout=120,
                    )
                except subprocess.TimeoutExpired as exc:
                    output_parts: list[str] = []
                    for part in (exc.stdout, exc.stderr):
                        if isinstance(part, bytes):
                            output_parts.append(part.decode(errors="replace"))
                        elif part:
                            output_parts.append(part)
                    self.fail(
                        "Isolated tab-persistence child hung (native render "
                        "hang class).\n\nChild output before timeout:\n"
                        + "\n".join(output_parts)
                    )

                output = "\n".join(
                    part for part in (result.stdout, result.stderr) if part
                )
                if any(line.strip() == "OK" for line in output.splitlines()):
                    continue
                self.fail(
                    "Isolated tab-persistence test did not report unittest OK.\n"
                    f"Return code: {result.returncode}\n"
                    f"Command: {sys.executable} -m unittest {test_id}\n\n"
                    f"Child output:\n{output}"
                )


class DiagnosticsWordsTests(unittest.TestCase):
    def test_health_summary_surfaces_stale_state(self) -> None:
        connected_stale = DeviceState(connection_state="connected", data_freshness="stale")
        connected_fresh = DeviceState(
            connection_state="connected", data_freshness="fresh", last_read_time="2026-04-22T12:00:00Z"
        )
        disconnected = DeviceState(connection_state="no_device", data_freshness="never_read")

        self.assertEqual(
            diagnostics.health_summary_text(connected_stale),
            "Stale\nController state may be out of date until the next read.",
        )
        self.assertEqual(
            diagnostics.health_summary_text(connected_fresh),
            "Settings Read\nLegendCTL has read this controller's settings.",
        )
        self.assertEqual(
            diagnostics.health_summary_text(disconnected),
            "Disconnected\nNo supported controller is currently active.",
        )

    def test_health_summary_localizes_in_zh_cn(self) -> None:
        cases = [
            (
                DeviceState(connection_state="no_device", data_freshness="never_read"),
                "diagnostics.health.state.disconnected",
                "diagnostics.health.body.disconnected",
            ),
            (
                DeviceState(connection_state="connected", data_freshness="stale"),
                "diagnostics.health.state.stale",
                "diagnostics.health.body.stale",
            ),
            (
                DeviceState(
                    connection_state="connected",
                    data_freshness="fresh",
                    last_read_time="2026-05-07T06:02:44+00:00",
                ),
                "diagnostics.health.state.read",
                "diagnostics.health.body.read",
            ),
            (
                DeviceState(connection_state="connected", data_freshness="fresh"),
                "diagnostics.health.state.never_read",
                "diagnostics.health.body.never_read",
            ),
        ]
        i18n.set_locale("zh-CN")
        try:
            for state, state_key, body_key in cases:
                with self.subTest(state_key=state_key):
                    text = diagnostics.health_summary_text(state)
                    self.assertEqual(text, f"{i18n.t(state_key)}\n{i18n.t(body_key)}")
                    self.assertEqual(
                        re.findall(r"[A-Za-z]{4,}", text.replace("LegendCTL", "")), []
                    )
        finally:
            i18n.set_locale("en")

    def test_connection_details_say_when_it_was_read_and_written(self) -> None:
        none = _connection_details(DeviceState())
        self.assertIn(i18n.t("diagnostics.connection.value.no_read_recorded"), none)
        self.assertIn(i18n.t("diagnostics.connection.value.no_write_recorded"), none)

        both = _connection_details(
            DeviceState(
                last_read_time="2026-06-01T14:30:00", last_apply_time="2026-06-01T14:35:00"
            )
        )
        self.assertIn("Last Read: 2026-06-01 14:30", both)
        self.assertIn("Last Write: 2026-06-01 14:35", both)

    def test_connection_details_localize_in_zh_cn(self) -> None:
        state = DeviceState(
            connection_mode="USB",
            stable_identifier="USB\\VID_413D&PID_2104\\ABC123",
            firmware_version="Unknown",
            sleep_setting="Unknown",
            active_onboard_profile=1,
            last_read_time="2026-05-07T06:02:44",
        )
        i18n.set_locale("zh-CN")
        try:
            text = _connection_details(state, "XInput (Battery)")
            self.assertIn(f"{i18n.t('diagnostics.connection.field.transport')}: USB", text)
            self.assertIn(
                f"{i18n.t('diagnostics.connection.field.device_id')}: USB\\VID_413D&PID_2104",
                text,
            )
            self.assertNotIn("ABC123", text)
            self.assertIn(f"{i18n.t('diagnostics.connection.field.firmware')}: {i18n.t('common.unknown')}", text)
            self.assertIn(f"{i18n.t('diagnostics.connection.field.sleep')}: {i18n.t('common.unknown')}", text)
            self.assertIn(
                f"{i18n.t('diagnostics.connection.field.active_config')}: {i18n.t('profile.config_state.not_verified')}",
                text,
            )
            self.assertIn(
                f"{i18n.t('diagnostics.connection.field.summary_source')}: {i18n.t('diagnostics.connection.value.xinput_battery')}",
                text,
            )
            self.assertNotIn("XInput（电池）", text)
            self.assertIn("2026-05-07 06:02", text)
            self.assertNotIn("Active Config:", text)
            self.assertNotIn("Controller Summary Source:", text)
        finally:
            i18n.set_locale("en")

    def test_active_config_status_waits_for_real_source(self) -> None:
        unknown = DeviceState(active_onboard_profile=1)
        known = DeviceState(active_onboard_profile=2)
        known.summary_sources["active_profile"] = "protocol"

        self.assertEqual(diagnostics.active_config_status_text(unknown), "Not verified")
        self.assertEqual(diagnostics.active_config_status_text(known), "Profile 2")


if __name__ == "__main__":
    unittest.main()
