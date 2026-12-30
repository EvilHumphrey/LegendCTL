"""Tests for the dedicated Live Verify screen (circularity + inline deadzone).

Covers:
* screen build smoke in all 3 XInput availability states (Part I.2);
* the self-rescheduling frame callback registers, re-arms, self-terminates on
  teardown (stopping the worker), and dies quietly when superseded (Part I.2);
* the no-nested-scroll-trap layout invariant (the reason for the move);
* the inline-deadzone live-write path: busy gate, hydration gate, full-frame
  build, throttle, and trailing read-back verify (Part I.3, shell-side);
* the F3 rich-bundle re-point (Part I.4);
* nav wiring (NAV_ITEMS + SCREEN_BUILDERS) + the Diagnostics "Open Live Verify"
  link, and en/zh parity for the keys (Part I.5).
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import dearpygui.dearpygui as dpg

from tests.r2_shell_test_helpers import empty_snapshot, make_shell
from zd_app import i18n
from zd_app.models import AppSettings, DeviceState
from zd_app.services.diagnostic_bundle import (
    DiagnosticBundlePreviewItem,
    DiagnosticBundlePreviewManifest,
    DiagnosticBundleService,
)
from zd_app.services.settings_apply_coordinator import ApplyResult
from zd_app.services.settings_service import (
    BackPaddleBinding,
    ButtonMapping,
    ButtonSlot,
    ControllerButtonTarget,
    MacroSlot,
    StickDeadzones,
)
from zd_app.services.xinput_poll_service import XInputSnapshot
from zd_app.ui import app_shell, components, typography
from zd_app.ui import right_rail
from zd_app.ui.app_shell import AppShell
from zd_app.ui.screens import diagnostics, live_verify


# ---------------------------------------------------------------------------
# Fakes / harness
# ---------------------------------------------------------------------------


class _FakeXInputService:
    """Deterministic stand-in for XInputPollService: serves a fixed snapshot
    and records start()/stop() so lifecycle assertions don't spawn a thread.

    Also mirrors the slot-selection surface (``select_slot`` / ``select_auto`` /
    ``active_slot`` / ``selection_mode``) so the live-verify player-override row
    can build and forward picks against the fake without a real worker."""

    def __init__(self, snapshot: XInputSnapshot) -> None:
        self._snapshot = snapshot
        self.started = 0
        self.stopped = 0
        self.selection_mode = "auto"
        self.active_slot = snapshot.slot
        self.selected: list = []  # records select_slot(i) / select_auto() picks

    def start(self) -> None:
        self.started += 1

    def stop(self, **_kw) -> None:
        self.stopped += 1

    def get_snapshot(self) -> XInputSnapshot:
        return self._snapshot

    @property
    def dll_available(self) -> bool:
        return self._snapshot.dll_available

    def select_slot(self, index: int) -> None:
        self.selection_mode = "manual"
        self.active_slot = index
        self.selected.append(index)

    def select_auto(self) -> None:
        self.selection_mode = "auto"
        self.active_slot = None
        self.selected.append("auto")


class _DeadzoneService:
    """Settings-service stub for the deadzone live-write path."""

    def __init__(self, current: StickDeadzones) -> None:
        self.readback = current
        self.writes: list[StickDeadzones] = []
        self.read_calls = 0

    def get_deadzones(self) -> StickDeadzones:
        self.read_calls += 1
        return self.readback

    def set_all_deadzones(self, deadzones: StickDeadzones):
        self.writes.append(deadzones)
        return SimpleNamespace(
            outcome=SimpleNamespace(name="OK", value="ok"), error_code=None
        )


def _live_snap(**over) -> XInputSnapshot:
    base = dict(
        connected=True,
        dll_available=True,
        packet_number=1,
        buttons=frozenset({ControllerButtonTarget.A}),
        left_trigger=128,
        right_trigger=0,
        left_stick_x=32767,
        left_stick_y=0,
        right_stick_x=0,
        right_stick_y=0,
    )
    base.update(over)
    return XInputSnapshot(**base)


def _make_write_shell(settings_service) -> AppShell:
    """Minimal shell for the write-path tests (mirrors the busy-guard harness:
    refresh/rebuild nulled so the device-touching method runs DPG-free)."""

    settings_store = MagicMock()
    settings_store.load.return_value = AppSettings()
    device_service = MagicMock()
    device_service.state = DeviceState()
    device_service.recent_events.return_value = []
    device_service.last_read_duration_ms = None
    device_service.last_write_duration_ms = None
    profile_service = MagicMock()
    profile_service.pending_changes_count.return_value = 0
    wrapper = MagicMock()
    wrapper.list_profiles.return_value = []
    restore_point_service = MagicMock()
    restore_point_service.capture.return_value = SimpleNamespace(
        id="rp_live_verify_test",
        title="Live Verify test restore point",
    )
    shell = AppShell(
        device_service=device_service,
        profile_service=profile_service,
        diagnostics_service=MagicMock(),
        settings_store=settings_store,
        settings_service=settings_service,
        wrapper_profile_store=wrapper,
        restore_point_service=restore_point_service,
    )
    shell.refresh_shell = lambda: None
    shell.refresh_current_screen = lambda: None
    shell.rebuild_current_screen = lambda: None
    return shell


def _capture(callback):
    """Run ``callback`` under patched DPG mutators (does_item_exist True)."""

    with patch("zd_app.ui.app_shell.dpg.does_item_exist", return_value=True), patch(
        "zd_app.ui.app_shell.dpg.set_value"
    ), patch("zd_app.ui.app_shell.dpg.configure_item"):
        return callback()


def _fake_dpg():
    fake = MagicMock()
    fake._registered = []
    fake._exists = {"v": True}
    fake.set_frame_callback.side_effect = lambda frame, cb: fake._registered.append(cb)
    fake.get_frame_count.return_value = 0
    fake.does_item_exist.side_effect = lambda *_a, **_k: fake._exists["v"]
    fake.get_value.return_value = 0
    return fake


def _last_set_value(fake, tag):
    """Most-recent ``dpg.set_value(tag, value)`` value recorded by ``fake``."""

    for call in reversed(fake.set_value.call_args_list):
        if call.args and call.args[0] == tag:
            return call.args[1]
    return None


def _last_configure(fake, tag):
    """Kwargs of the most-recent ``dpg.configure_item(tag, ...)`` on ``fake``."""

    for call in reversed(fake.configure_item.call_args_list):
        if call.args and call.args[0] == tag:
            return call.kwargs
    return None


def _configure_calls(fake, tag) -> list[dict]:
    return [
        call.kwargs
        for call in fake.configure_item.call_args_list
        if call.args and call.args[0] == tag
    ]


def _collapsing_header_call(fake, tag) -> dict:
    for call in fake.collapsing_header.call_args_list:
        if call.kwargs.get("tag") == tag:
            return call.kwargs
    raise AssertionError(f"missing collapsing_header call for {tag}")


def _bounds_center(bounds):
    (x1, y1), (x2, y2) = bounds
    return ((x1 + x2) / 2, (y1 + y2) / 2)


def _rects_overlap(a, b) -> bool:
    return (
        a[0][0] < b[1][0]
        and a[1][0] > b[0][0]
        and a[0][1] < b[1][1]
        and a[1][1] > b[0][1]
    )


def _rect_overlaps_circle(rect, center, radius: float) -> bool:
    closest_x = min(max(center[0], rect[0][0]), rect[1][0])
    closest_y = min(max(center[1], rect[0][1]), rect[1][1])
    dx = center[0] - closest_x
    dy = center[1] - closest_y
    return dx * dx + dy * dy < radius * radius


def _circle_overlaps_circle(a_center, a_radius: float, b_center, b_radius: float) -> bool:
    dx = a_center[0] - b_center[0]
    dy = a_center[1] - b_center[1]
    return dx * dx + dy * dy < (a_radius + b_radius) * (a_radius + b_radius)


def _collect_labels(root) -> list[str]:
    labels: list[str] = []
    stack = [root]
    while stack:
        item = stack.pop()
        label = dpg.get_item_label(item)
        value = (
            dpg.get_value(item)
            if dpg.get_item_type(item) == "mvAppItemType::mvText"
            else None
        )
        if label:
            labels.append(str(label))
        if value:
            labels.append(str(value))
        for slot in range(4):
            stack.extend(dpg.get_item_children(item, slot) or [])
    return labels


class _TimeoutReadDeadzoneService(_DeadzoneService):
    """Deadzone stub whose read-back times out (the item-J smoke condition)."""

    def get_deadzones(self):
        self.read_calls += 1
        raise TimeoutError("HID read timed out after 1000ms")


# ---------------------------------------------------------------------------
# Part I.2 — screen build smoke in the 3 availability states
# ---------------------------------------------------------------------------


class LiveVerifyScreenBuildTests(unittest.TestCase):
    def setUp(self) -> None:
        i18n._loaded.clear()
        i18n._reverse_en.clear()
        i18n.set_locale("en")

    def _build_full_screen(self, snapshot: XInputSnapshot) -> _FakeXInputService:
        shell = make_shell(settings_service=MagicMock())
        fake = _FakeXInputService(snapshot)
        shell._xinput_poll_service = fake
        with dpg.window():
            with dpg.child_window(tag="content_region"):
                pass
        live_verify.build(shell, "content_region")
        return fake

    @staticmethod
    def _nested_child_windows(root_tag):
        """All child_window items under ``root_tag`` (root itself excluded)."""

        found = []

        def walk(item):
            for child in dpg.get_item_children(item, 1) or []:
                try:
                    itype = dpg.get_item_type(child)
                except Exception:
                    itype = ""
                if itype.endswith("mvChildWindow"):
                    found.append(child)
                walk(child)

        walk(root_tag)
        return found

    def _assert_core_tags(self) -> None:
        self.assertTrue(dpg.does_item_exist(live_verify.LIVE_VERIFY_ROOT_TAG))
        self.assertTrue(dpg.does_item_exist(live_verify.LIVE_VERIFY_AVAILABILITY_TAG))
        # Player-slot override row (multi-slot selection) builds in every state.
        self.assertTrue(dpg.does_item_exist(live_verify.PLAYER_SELECT_COMBO_TAG))
        self.assertTrue(dpg.does_item_exist(live_verify.PLAYER_ACTIVE_TAG))
        self.assertTrue(dpg.does_item_exist(live_verify.LIVE_VERIFY_VIEW_FRONT_BUTTON_TAG))
        self.assertTrue(dpg.does_item_exist(live_verify.LIVE_VERIFY_VIEW_BACK_BUTTON_TAG))
        self.assertTrue(dpg.does_item_exist(live_verify.LIVE_VERIFY_VIEW_TOP_BUTTON_TAG))
        self.assertTrue(dpg.does_item_exist(live_verify.LIVE_VERIFY_SHOW_BINDINGS_TAG))
        self.assertTrue(dpg.does_item_exist(live_verify._test_button_tag("left")))
        self.assertTrue(dpg.does_item_exist(live_verify._test_button_tag("right")))
        self.assertTrue(
            dpg.does_item_exist(live_verify._button_chip_tag(ControllerButtonTarget.A))
        )
        self.assertTrue(dpg.does_item_exist(live_verify.TRIGGER_LEFT_BAR_TAG))
        self.assertTrue(
            dpg.does_item_exist(live_verify._deadzone_slider_tag("left", "center"))
        )
        # Polish-pass additions: B center->dot radial line, N2 header avg-error
        # %, G label-above-slider items.
        for side in ("left", "right"):
            self.assertTrue(dpg.does_item_exist(live_verify._radial_tag(side)))
            self.assertTrue(dpg.does_item_exist(live_verify._header_error_tag(side)))
        for side, kind in (("left", "center"), ("right", "outer")):
            self.assertTrue(
                dpg.does_item_exist(live_verify._deadzone_label_tag(side, kind))
            )

    def test_envelope_polygon_is_filled(self) -> None:
        # Item C: the swept envelope carries a semi-transparent fill, not just
        # an outline, and it isn't clipped to the unit circle.
        dpg.create_context()
        try:
            self._build_full_screen(_live_snap())
            cfg = dpg.get_item_configuration(live_verify._envelope_tag("left"))
            fill = cfg.get("fill")
            self.assertIsNotNone(fill)
            self.assertGreater(fill[3], 0)  # non-zero alpha == shaded
            self.assertLess(fill[3], 255)  # semi-transparent, not opaque
        finally:
            dpg.destroy_context()

    def test_deadzone_label_is_separate_item_above_slider(self) -> None:
        # Item G: each label is its own item (so it can sit above the slider),
        # and the slider itself carries no inline (right-side) label.
        dpg.create_context()
        try:
            self._build_full_screen(_live_snap())
            for side, kind in (
                ("left", "center"),
                ("left", "outer"),
                ("right", "center"),
                ("right", "outer"),
            ):
                self.assertTrue(
                    dpg.does_item_exist(live_verify._deadzone_label_tag(side, kind))
                )
                slider_cfg = dpg.get_item_configuration(
                    live_verify._deadzone_slider_tag(side, kind)
                )
                self.assertFalse(slider_cfg.get("label"))
        finally:
            dpg.destroy_context()

    def test_face_diagram_renders_hotspot_tags_for_every_live_control(self) -> None:
        dpg.create_context()
        try:
            self._build_full_screen(_live_snap())
            self.assertTrue(dpg.does_item_exist(live_verify.DIAGRAM_FACE_DRAWLIST_TAG))
            for target in live_verify._BUTTON_CHIP_ORDER:
                with self.subTest(target=target.name):
                    self.assertTrue(
                        dpg.does_item_exist(live_verify._face_hotspot_tag(target)),
                        target.name,
                    )
                    self.assertTrue(
                        dpg.does_item_exist(live_verify._face_label_tag(target)),
                        target.name,
                    )
            for target in (ControllerButtonTarget.LT, ControllerButtonTarget.RT):
                with self.subTest(target=target.name):
                    self.assertTrue(
                        dpg.does_item_exist(live_verify._face_hotspot_tag(target)),
                        target.name,
                    )
            for side in ("left", "right"):
                with self.subTest(side=side):
                    self.assertTrue(
                        dpg.does_item_exist(live_verify._face_stick_dot_tag(side)),
                        side,
                    )
            for target in live_verify._FRONT_BINDING_BADGE_TARGETS:
                with self.subTest(badge=target.name):
                    self.assertTrue(
                        dpg.does_item_exist(live_verify._face_binding_badge_tag(target)),
                        target.name,
                    )
        finally:
            dpg.destroy_context()

    def test_face_hotspot_geometry_is_distinct_and_non_overlapping(self) -> None:
        rects = {
            **live_verify._FACE_TRIGGER_RECTS,
            **live_verify._FACE_BUMPER_RECTS,
        }
        for target, rect in live_verify._FACE_TRIGGER_RECTS.items():
            bumper = (
                ControllerButtonTarget.LB
                if target is ControllerButtonTarget.LT
                else ControllerButtonTarget.RB
            )
            with self.subTest(trigger=target.name, bumper=bumper.name):
                self.assertLess(
                    rect[1][1],
                    live_verify._FACE_BUMPER_RECTS[bumper][0][1],
                )

        rect_items = list(rects.items())
        for index, (left_target, left_rect) in enumerate(rect_items):
            for right_target, right_rect in rect_items[index + 1 :]:
                with self.subTest(left=left_target.name, right=right_target.name):
                    self.assertFalse(_rects_overlap(left_rect, right_rect))

        circle_targets = [
            target
            for target in live_verify._BUTTON_CHIP_ORDER
            if target not in live_verify._FACE_BUMPER_RECTS
        ]
        for rect_target, rect in rects.items():
            for circle_target in circle_targets:
                radius = (
                    live_verify._FACE_STICK_R
                    if circle_target
                    in (ControllerButtonTarget.LS, ControllerButtonTarget.RS)
                    else live_verify._FACE_BUTTON_R
                )
                with self.subTest(rect=rect_target.name, circle=circle_target.name):
                    self.assertFalse(
                        _rect_overlaps_circle(
                            rect,
                            live_verify._FACE_BUTTON_POS[circle_target],
                            radius,
                        )
                    )

        for index, left in enumerate(circle_targets):
            left_radius = (
                live_verify._FACE_STICK_R
                if left in (ControllerButtonTarget.LS, ControllerButtonTarget.RS)
                else live_verify._FACE_BUTTON_R
            )
            for right in circle_targets[index + 1 :]:
                right_radius = (
                    live_verify._FACE_STICK_R
                    if right in (ControllerButtonTarget.LS, ControllerButtonTarget.RS)
                    else live_verify._FACE_BUTTON_R
                )
                with self.subTest(left=left.name, right=right.name):
                    self.assertFalse(
                        _circle_overlaps_circle(
                            live_verify._FACE_BUTTON_POS[left],
                            left_radius,
                            live_verify._FACE_BUTTON_POS[right],
                            right_radius,
                        )
                    )

    def test_top_hotspot_geometry_is_distinct_correctly_sided(self) -> None:
        left_labels = ("L1", "L2", "LK")
        right_labels = ("R1", "R2", "RK")
        for label in left_labels:
            with self.subTest(left=label):
                self.assertLess(live_verify._top_control_center(label)[0], 280)
        for label in right_labels:
            with self.subTest(right=label):
                self.assertGreater(live_verify._top_control_center(label)[0], 280)

        rect_items = [
            (label, live_verify._top_control_bounds(label))
            for label in live_verify._TOP_CONTROLS
        ]
        for index, (left_label, left_rect) in enumerate(rect_items):
            for right_label, right_rect in rect_items[index + 1 :]:
                with self.subTest(left=left_label, right=right_label):
                    self.assertFalse(_rects_overlap(left_rect, right_rect))

        self.assertTrue(live_verify._top_is_source_only("LK"))
        self.assertTrue(live_verify._top_is_source_only("RK"))
        self.assertFalse(live_verify._top_is_source_only("L1"))
        self.assertFalse(live_verify._top_is_source_only("R2"))

    def test_contour_smoothing_helpers_generate_stable_high_segment_shapes(self) -> None:
        anchors = [(0.0, 0.0), (20.0, 0.0), (20.0, 12.0), (0.0, 12.0)]
        smoothed = live_verify._smooth_closed_points(anchors, samples=4)
        self.assertEqual(len(smoothed), len(anchors) * 4)
        self.assertEqual(smoothed[0], anchors[0])
        self.assertEqual(smoothed[4], anchors[1])

        rounded = live_verify._rounded_rect_points((10, 20), (50, 60), 8, segments=4)
        self.assertGreater(len(rounded), 16)
        xs = [point[0] for point in rounded]
        ys = [point[1] for point in rounded]
        self.assertAlmostEqual(min(xs), 10)
        self.assertAlmostEqual(max(xs), 50)
        self.assertAlmostEqual(min(ys), 20)
        self.assertAlmostEqual(max(ys), 60)

    def test_back_layout_matches_manual_top_claws_and_inner_paddles(self) -> None:
        pos = live_verify.BACK_PADDLE_POS
        self.assertEqual(
            set(live_verify._BACK_TOP_CLAW_SLOTS),
            {MacroSlot.RK, MacroSlot.LK},
        )
        self.assertLess(pos[MacroSlot.RK][0], 150)
        self.assertGreater(pos[MacroSlot.LK][0], 150)
        self.assertLess(pos[MacroSlot.RK][1], pos[MacroSlot.RM][1])
        self.assertLess(pos[MacroSlot.LK][1], pos[MacroSlot.LM][1])
        self.assertEqual(
            live_verify._BACK_UPPER_PADDLE_SLOTS,
            (MacroSlot.RM, MacroSlot.LM),
        )
        self.assertEqual(
            live_verify._BACK_LOWER_PADDLE_SLOTS,
            (MacroSlot.M2, MacroSlot.M1),
        )
        self.assertLess(pos[MacroSlot.RM][1], pos[MacroSlot.M2][1])
        self.assertLess(pos[MacroSlot.LM][1], pos[MacroSlot.M1][1])
        self.assertLess(pos[MacroSlot.RM][0], pos[MacroSlot.LM][0])
        self.assertLess(pos[MacroSlot.M2][0], pos[MacroSlot.M1][0])

    def test_front_binding_badges_anchor_to_redesigned_hotspots(self) -> None:
        self.assertEqual(
            live_verify._front_binding_badge_pos(ControllerButtonTarget.LT),
            (216, 22),
        )
        self.assertEqual(
            live_verify._front_binding_badge_pos(ControllerButtonTarget.LB),
            (192, 66),
        )
        for target in (
            ControllerButtonTarget.LT,
            ControllerButtonTarget.LB,
            ControllerButtonTarget.A,
            ControllerButtonTarget.LS,
        ):
            with self.subTest(target=target.name):
                _p1, p2 = live_verify._face_hotspot_bounds(target)
                badge_x, _badge_y = live_verify._front_binding_badge_pos(target)
                self.assertGreater(badge_x, p2[0])

    def test_back_view_prebuilds_static_paddle_tags_and_badges(self) -> None:
        dpg.create_context()
        try:
            self._build_full_screen(_live_snap())
            self.assertTrue(dpg.does_item_exist(live_verify.DIAGRAM_BACK_DRAWLIST_TAG))
            for slot in live_verify._BACK_PADDLE_SLOTS:
                with self.subTest(slot=slot.name):
                    self.assertTrue(dpg.does_item_exist(live_verify._back_hotspot_tag(slot)))
                    self.assertTrue(dpg.does_item_exist(live_verify._back_label_tag(slot)))
                    self.assertTrue(
                        dpg.does_item_exist(live_verify._back_binding_badge_tag(slot))
                    )
        finally:
            dpg.destroy_context()

    def test_top_view_prebuilds_live_and_source_only_hotspots(self) -> None:
        dpg.create_context()
        try:
            self._build_full_screen(_live_snap())
            self.assertTrue(dpg.does_item_exist(live_verify.DIAGRAM_TOP_DRAWLIST_TAG))
            for label in live_verify._TOP_CONTROLS:
                with self.subTest(label=label):
                    self.assertTrue(dpg.does_item_exist(live_verify._top_hotspot_tag(label)))
                    self.assertTrue(dpg.does_item_exist(live_verify._top_label_tag(label)))
                    self.assertTrue(
                        dpg.does_item_exist(live_verify._top_binding_badge_tag(label))
                    )
        finally:
            dpg.destroy_context()

    def test_inspector_builds_stable_widgets_and_selectors(self) -> None:
        dpg.create_context()
        try:
            self._build_full_screen(_live_snap())
            for tag in (
                live_verify.LIVE_VERIFY_INSPECTOR_HINT_TAG,
                live_verify.LIVE_VERIFY_INSPECTOR_IDENTITY_TAG,
                live_verify.LIVE_VERIFY_INSPECTOR_LIVE_TAG,
                live_verify.LIVE_VERIFY_INSPECTOR_LIVE_BAR_TAG,
                live_verify.LIVE_VERIFY_INSPECTOR_BINDING_TAG,
                live_verify.LIVE_VERIFY_INSPECTOR_BINDING_TIP_TAG,
                live_verify.LIVE_VERIFY_INSPECTOR_REMAP_TAG,
                live_verify.LIVE_VERIFY_INSPECTOR_EXPLANATION_TAG,
                live_verify.LIVE_VERIFY_INSPECTOR_EDIT_TAG,
                live_verify._control_selectable_tag(ControllerButtonTarget.A),
                live_verify._control_selectable_tag(MacroSlot.M1),
            ):
                with self.subTest(tag=tag):
                    self.assertTrue(dpg.does_item_exist(tag), tag)
            self.assertEqual(
                dpg.get_value(live_verify.LIVE_VERIFY_INSPECTOR_HINT_TAG),
                i18n.t("diagnostics.live_verify.inspector.select_hint"),
            )
            self.assertEqual(
                dpg.get_value(live_verify.LIVE_VERIFY_INSPECTOR_EXPLANATION_TAG),
                i18n.t("diagnostics.live_verify.face_diagram.note"),
            )
        finally:
            dpg.destroy_context()

    def test_face_diagram_honest_note_renders(self) -> None:
        dpg.create_context()
        try:
            self._build_full_screen(_live_snap())
            labels = _collect_labels(live_verify.LIVE_VERIFY_ROOT_TAG)
            self.assertIn(
                i18n.t("diagnostics.live_verify.face_diagram.title"),
                labels,
            )
            self.assertIn(
                i18n.t("diagnostics.live_verify.face_diagram.note"),
                labels,
            )
            self.assertTrue(
                dpg.does_item_exist(live_verify.DIAGRAM_FACE_SOURCE_NOTE_TAG)
            )
            self.assertIn(
                i18n.t("diagnostics.live_verify.back_diagram.note"),
                labels,
            )
            self.assertIn(
                i18n.t("diagnostics.live_verify.top_diagram.title"),
                labels,
            )
            self.assertIn(
                i18n.t("diagnostics.live_verify.top_diagram.note"),
                labels,
            )
        finally:
            dpg.destroy_context()

    def test_on_device_binding_guide_renders_manual_combos(self) -> None:
        dpg.create_context()
        try:
            self._build_full_screen(_live_snap())
            labels = _collect_labels(live_verify.LIVE_VERIFY_ROOT_TAG)
            for key in (
                "diagnostics.live_verify.binding_guide.title",
                "diagnostics.live_verify.binding_guide.framing",
                "diagnostics.live_verify.binding_guide.assign",
                "diagnostics.live_verify.binding_guide.clear",
                "diagnostics.live_verify.binding_guide.profiles",
            ):
                with self.subTest(key=key):
                    self.assertIn(i18n.t(key), labels)
            rendered = "\n".join(labels)
            self.assertIn(
                "Mode + [LK / RK / LM / RM / M1 / M2 / M3 / M4]",
                rendered,
            )
            self.assertIn("START + D-Pad Up / Left / Down / Right", rendered)
        finally:
            dpg.destroy_context()

    def test_no_nested_scroll_capturing_child_window(self) -> None:
        # HARD REQUIREMENT 1 — the whole reason for the move, and the fix for the
        # per-card scrollbars the operator saw. The screen root is the single
        # governing scroll: it KEEPS the legacy autosize_x + autosize_y (= ImGui
        # size==0 → FILL the content_region) so it spans the content area and owns
        # the one scrollbar (NOT no_scrollbar). Every nested card instead uses
        # _fit_card() (auto_resize_y = ImGui ChildFlags_AutoResizeY) so it FITS
        # its content height — the dearpygui-2.x content-fit flag. The shared
        # card()'s LEGACY autosize_y would FILL instead, ballooning a stacked card
        # to the bottom of the screen (the operator's screenshot; a real-DPG bench
        # measured the stick card at 625px before the fix, 338px after). So the
        # invariant is: nested cards carry auto_resize_y and do NOT carry the
        # legacy autosize_y fill flag, and none re-introduces no_scrollbar.
        dpg.create_context()
        try:
            self._build_full_screen(_live_snap())
            root_cfg = dpg.get_item_configuration(live_verify.LIVE_VERIFY_ROOT_TAG)
            self.assertTrue(root_cfg.get("autosize_x"))
            self.assertTrue(root_cfg.get("autosize_y"))
            self.assertFalse(root_cfg.get("no_scrollbar"))

            nested = self._nested_child_windows(live_verify.LIVE_VERIFY_ROOT_TAG)
            # 2 stick cards + buttons/triggers card + deadzone card.
            self.assertGreaterEqual(len(nested), 4)
            for item in nested:
                cfg = dpg.get_item_configuration(item)
                alias = dpg.get_item_alias(item)
                # The anti-balloon invariant: every nested card FITS its content
                # via auto_resize_y (the dearpygui-2.x content-fit flag) and does
                # NOT use the legacy autosize_y fill flag, and never no_scrollbar.
                self.assertTrue(
                    cfg.get("auto_resize_y"),
                    f"{alias} lacks auto_resize_y (would FILL/balloon, not fit)",
                )
                self.assertFalse(
                    cfg.get("autosize_y"),
                    f"{alias} uses the legacy autosize_y fill flag (balloons on "
                    "dearpygui 2.x)",
                )
                self.assertFalse(
                    cfg.get("no_scrollbar"),
                    f"{alias} re-introduces the no_scrollbar wheel-trap",
                )
        finally:
            dpg.destroy_context()

    def test_stick_plots_are_equal_size(self) -> None:
        # Work item 5: the two stick cards are exactly equal width and both FIT
        # their height via auto_resize_y (_fit_card) — with identical content they
        # fit to the SAME height (a real-DPG bench measured both at 338px) — and
        # hold equal _PLOT_SIZE drawlists, so the left/right reference circles
        # match exactly. (Headless can't measure rendered height; the equal-height
        # contract rests on identical width + the same content-fit flag + identical
        # content. The 338px figure is locked structurally below + by the bench.)
        dpg.create_context()
        try:
            self._build_full_screen(_live_snap())
            left = dpg.get_item_configuration(live_verify._stick_block_tag("left"))
            right = dpg.get_item_configuration(live_verify._stick_block_tag("right"))
            self.assertEqual(left.get("width"), right.get("width"))
            self.assertGreater(left.get("width"), 0)
            # Both FIT content (auto_resize_y), neither FILLS (legacy autosize_y);
            # symmetric flags + identical content => equal rendered height.
            self.assertTrue(left.get("auto_resize_y"))
            self.assertTrue(right.get("auto_resize_y"))
            self.assertFalse(left.get("autosize_y"))
            self.assertFalse(right.get("autosize_y"))
        finally:
            dpg.destroy_context()

    def test_fit_card_uses_content_fit_flag_not_legacy_fill(self) -> None:
        # Root-cause lock. On dearpygui 2.x the shared card()'s legacy autosize_y
        # means "fill the parent's available height" (ImGui size.y == 0), NOT
        # "shrink to content" — the content-fit behaviour was split into the
        # separate auto_resize_y (ImGui ChildFlags_AutoResizeY). So a legacy
        # autosize_y card stacked above other content BALLOONS to fill the screen
        # (a real-DPG bench measured the Live Verify stick card at 625px before
        # the fix, 338px after). _fit_card() must therefore open its card with
        # auto_resize_y=True AND suppress the legacy autosize_y fill flag — the
        # single invariant the whole stick-card trim rests on.
        dpg.create_context()
        try:
            with dpg.window():
                with live_verify._fit_card(tag="probe_fit_card", width=410):
                    dpg.add_text("content")
            cfg = dpg.get_item_configuration("probe_fit_card")
            self.assertTrue(
                cfg.get("auto_resize_y"),
                "_fit_card must use auto_resize_y so the card fits content",
            )
            self.assertFalse(
                cfg.get("autosize_y"),
                "_fit_card must NOT use the legacy autosize_y fill flag (balloons)",
            )
            self.assertEqual(cfg.get("width"), 410)
        finally:
            dpg.destroy_context()

    def test_wide_viewport_renders_rail_and_scaled_workspace(self) -> None:
        shell = make_shell(settings_service=MagicMock())
        shell._xinput_poll_service = _FakeXInputService(_live_snap())
        shell._viewport_client_width = lambda: 2560
        dpg.create_context()
        try:
            with dpg.window():
                with dpg.child_window(tag="content_region"):
                    pass
            live_verify.build(shell, "content_region")

            self.assertTrue(dpg.does_item_exist(right_rail.RAIL_TAG))
            self.assertTrue(dpg.does_item_exist("live_verify_work_column"))
            face_cfg = dpg.get_item_configuration(live_verify.DIAGRAM_FACE_DRAWLIST_TAG)
            self.assertGreater(face_cfg["width"], live_verify._FACE_DIAGRAM_W)
            self.assertEqual(
                face_cfg["width"],
                int(round(live_verify._FACE_DIAGRAM_W * live_verify._WIDE_DIAGRAM_SCALE)),
            )
        finally:
            dpg.destroy_context()

    def test_builds_when_xinput_unavailable(self) -> None:
        dpg.create_context()
        try:
            fake = self._build_full_screen(XInputSnapshot.unavailable())
            self._assert_core_tags()
            self.assertGreaterEqual(fake.started, 1)  # service started in build
        finally:
            dpg.destroy_context()

    def test_builds_when_no_controller(self) -> None:
        dpg.create_context()
        try:
            fake = self._build_full_screen(XInputSnapshot.disconnected())
            self._assert_core_tags()
            self.assertGreaterEqual(fake.started, 1)
        finally:
            dpg.destroy_context()

    def test_builds_when_live(self) -> None:
        dpg.create_context()
        try:
            fake = self._build_full_screen(_live_snap())
            self._assert_core_tags()
            self.assertGreaterEqual(fake.started, 1)
        finally:
            dpg.destroy_context()


# ---------------------------------------------------------------------------
# Part I.2 — frame-callback lifecycle (patched DPG)
# ---------------------------------------------------------------------------


class LiveVerifyFrameCallbackTests(unittest.TestCase):
    def setUp(self) -> None:
        i18n._loaded.clear()
        i18n._reverse_en.clear()
        i18n.set_locale("en")

    def _build_with_fake(self, snapshot: XInputSnapshot):
        shell = _make_write_shell(settings_service=MagicMock())
        service = _FakeXInputService(snapshot)
        shell._xinput_poll_service = service
        fake = _fake_dpg()
        # components.dpg too: the cards now route through the card() helper,
        # which lives in zd_app.ui.components and uses that module's dpg — patch
        # it so card() builds against the fake (not the real, stack-less DPG).
        with patch.object(live_verify, "dpg", fake), patch.object(
            typography, "dpg", fake
        ), patch.object(components, "dpg", fake):
            live_verify.build(shell, "content_region")
        return shell, service, fake

    def _tick(self, fake) -> None:
        cb = fake._registered[-1]
        with patch.object(live_verify, "dpg", fake), patch.object(
            typography, "dpg", fake
        ), patch.object(components, "dpg", fake):
            cb()

    def _click_model(self, shell, fake, view: str, point) -> None:
        origin = (23, 41)
        fake.get_mouse_pos.return_value = [
            origin[0] + point[0],
            origin[1] + point[1],
        ]
        fake.get_item_rect_min.return_value = [origin[0], origin[1]]
        with patch.object(live_verify, "dpg", fake):
            live_verify._handle_diagram_click(shell, view)

    def _set_view(self, shell, fake, view: str) -> None:
        with patch.object(live_verify, "dpg", fake):
            live_verify._set_workspace_view(shell, view)
        fake.configure_item.reset_mock()
        fake.set_value.reset_mock()

    def test_build_registers_chain_and_starts_service(self) -> None:
        _shell, service, fake = self._build_with_fake(_live_snap())
        self.assertEqual(len(fake._registered), 1)
        self.assertGreaterEqual(service.started, 1)

    def test_binding_guide_expand_flag_is_consumed_after_first_build(self) -> None:
        shell = _make_write_shell(settings_service=MagicMock())
        shell._xinput_poll_service = _FakeXInputService(_live_snap())
        shell.live_verify_binding_guide_open = True
        fake = _fake_dpg()

        with patch.object(live_verify, "dpg", fake), patch.object(
            typography, "dpg", fake
        ), patch.object(components, "dpg", fake):
            live_verify.build(shell, "content_region")

        first_header = _collapsing_header_call(
            fake, "live_verify_binding_guide_header"
        )
        self.assertTrue(first_header["default_open"])
        self.assertFalse(shell.live_verify_binding_guide_open)

        fake.collapsing_header.reset_mock()
        with patch.object(live_verify, "dpg", fake), patch.object(
            typography, "dpg", fake
        ), patch.object(components, "dpg", fake):
            live_verify.build(shell, "content_region")

        second_header = _collapsing_header_call(
            fake, "live_verify_binding_guide_header"
        )
        self.assertFalse(second_header["default_open"])

    def test_tick_reschedules_while_root_exists(self) -> None:
        _shell, service, fake = self._build_with_fake(_live_snap())
        self._tick(fake)
        self.assertEqual(len(fake._registered), 2)  # re-armed
        self.assertEqual(service.stopped, 0)

    def test_tick_stops_service_on_teardown(self) -> None:
        _shell, service, fake = self._build_with_fake(_live_snap())
        # One live tick so the chain has SEEN the root (root_seen=True); only
        # after the screen has gone live does a missing root mean a genuine
        # nav-away teardown (item I).
        self._tick(fake)
        self.assertEqual(len(fake._registered), 2)  # re-armed while live
        fake._exists["v"] = False  # nav-away deleted the root
        self._tick(fake)
        self.assertEqual(service.stopped, 1)
        self.assertEqual(len(fake._registered), 2)  # NOT re-armed after teardown

    def test_not_ready_first_tick_keeps_chain_alive(self) -> None:
        # Item I: a missing root on an EARLY tick (before the screen root has
        # ever been seen) must NOT be mistaken for a teardown — the chain keeps
        # re-arming and the worker is left running until the root appears, so a
        # frame-count timing hiccup can't permanently freeze the screen.
        _shell, service, fake = self._build_with_fake(_live_snap())
        fake._exists["v"] = False  # root not committed yet on the first tick
        self._tick(fake)
        self.assertEqual(service.stopped, 0)  # worker NOT stopped
        self.assertEqual(len(fake._registered), 2)  # re-armed (chain alive)
        # Once the root appears, the chain goes live and keeps ticking.
        fake._exists["v"] = True
        self._tick(fake)
        self.assertEqual(service.stopped, 0)
        self.assertEqual(len(fake._registered), 3)

    def test_axis_readout_uses_five_decimals(self) -> None:
        # Item A: the live axis readout shows 5 decimals (resting-drift visible).
        _shell, _service, fake = self._build_with_fake(
            _live_snap(left_stick_x=32767, left_stick_y=0)
        )
        self._tick(fake)
        value = _last_set_value(fake, live_verify._axes_tag("left"))
        self.assertIsNotNone(value)
        self.assertRegex(value, r"[+-]\d+\.\d{5}\b.*[+-]\d+\.\d{5}\b")

    def test_header_error_updates_live_while_active(self) -> None:
        # Item N2: while a stick test is active, the header avg-error % is
        # updated every tick (not only on Stop), as a "X.X%" value.
        shell, _service, fake = self._build_with_fake(
            _live_snap(left_stick_x=32767, left_stick_y=0)
        )
        shell._live_verify_state.left_active = True
        self._tick(fake)
        value = _last_set_value(fake, live_verify._header_error_tag("left"))
        self.assertIsNotNone(value)
        self.assertRegex(value, r"\d+\.\d%")

    def test_header_error_not_churned_when_idle(self) -> None:
        # Symmetry with the live test: with no active test the header number is
        # left at its build-time "—%" (the gate lives on {side}_active), so the
        # refresh writes no new value to it.
        shell, _service, fake = self._build_with_fake(_live_snap())
        shell._live_verify_state.left_active = False
        self._tick(fake)
        self.assertIsNone(_last_set_value(fake, live_verify._header_error_tag("left")))

    def test_tick_dies_quietly_when_superseded(self) -> None:
        shell, service, fake = self._build_with_fake(_live_snap())
        shell._live_verify_state = object()  # a newer build replaced it
        self._tick(fake)
        self.assertEqual(service.stopped, 0)  # newer chain owns the worker
        self.assertEqual(len(fake._registered), 1)  # NOT re-armed

    def test_active_stick_feeds_circularity_sweep(self) -> None:
        shell, _service, fake = self._build_with_fake(
            _live_snap(left_stick_x=32767, left_stick_y=0)
        )
        shell._live_verify_state.left_active = True
        before = shell._live_verify_state.left_sweep.sample_count
        self._tick(fake)
        self.assertGreater(
            shell._live_verify_state.left_sweep.sample_count, before
        )

    def test_face_highlight_lights_pressed_a_and_mutes_other_buttons(self) -> None:
        shell, _service, fake = self._build_with_fake(
            _live_snap(buttons=frozenset({ControllerButtonTarget.A}))
        )
        self._tick(fake)
        self.assertEqual(
            _last_configure(fake, live_verify._face_hotspot_tag(ControllerButtonTarget.A))["color"],
            shell.COLORS["good"],
        )
        for target in live_verify._BUTTON_CHIP_ORDER:
            if target is ControllerButtonTarget.A:
                continue
            with self.subTest(target=target.name):
                self.assertEqual(
                    _last_configure(fake, live_verify._face_hotspot_tag(target))["color"],
                    shell.COLORS["muted"],
                )

    def test_face_trigger_intensity_and_stick_dot_mapping(self) -> None:
        shell, _service, fake = self._build_with_fake(
            _live_snap(
                buttons=frozenset(),
                left_trigger=255,
                right_trigger=0,
                left_stick_x=32767,
                left_stick_y=32767,
                right_stick_x=-32768,
                right_stick_y=-32768,
            )
        )
        self._tick(fake)

        left_trigger = _last_configure(
            fake, live_verify._face_hotspot_tag(ControllerButtonTarget.LT)
        )
        right_trigger = _last_configure(
            fake, live_verify._face_hotspot_tag(ControllerButtonTarget.RT)
        )
        self.assertEqual(left_trigger["color"], shell.COLORS["good"])
        self.assertEqual(right_trigger["color"], shell.COLORS["muted"])
        self.assertGreater(left_trigger["fill"][3], right_trigger["fill"][3])

        left_dot = _last_configure(fake, live_verify._face_stick_dot_tag("left"))
        right_dot = _last_configure(fake, live_verify._face_stick_dot_tag("right"))
        self.assertEqual(left_dot["color"], shell.COLORS["good"])
        self.assertEqual(left_dot["fill"], shell.COLORS["good"])
        self.assertEqual(right_dot["color"], shell.COLORS["good"])
        self.assertEqual(right_dot["fill"], shell.COLORS["good"])
        left_cx, left_cy = live_verify._FACE_STICK_CENTERS["left"]
        right_cx, right_cy = live_verify._FACE_STICK_CENTERS["right"]
        self.assertAlmostEqual(
            left_dot["center"][0],
            left_cx + _live_snap(left_stick_x=32767).left_stick_normalized[0] * live_verify._FACE_STICK_DOT_TRAVEL,
            places=2,
        )
        self.assertAlmostEqual(
            left_dot["center"][1],
            left_cy - _live_snap(left_stick_y=32767).left_stick_normalized[1] * live_verify._FACE_STICK_DOT_TRAVEL,
            places=2,
        )
        self.assertAlmostEqual(
            right_dot["center"][0],
            right_cx + _live_snap(right_stick_x=-32768).right_stick_normalized[0] * live_verify._FACE_STICK_DOT_TRAVEL,
            places=2,
        )
        self.assertAlmostEqual(
            right_dot["center"][1],
            right_cy - _live_snap(right_stick_y=-32768).right_stick_normalized[1] * live_verify._FACE_STICK_DOT_TRAVEL,
            places=2,
        )

    def test_live_lt_highlight_does_not_light_lb_bumper(self) -> None:
        shell, _service, fake = self._build_with_fake(
            _live_snap(
                buttons=frozenset(),
                left_trigger=255,
                right_trigger=0,
                left_stick_x=0,
                left_stick_y=0,
                right_stick_x=0,
                right_stick_y=0,
            )
        )
        self._tick(fake)

        self.assertEqual(
            _last_configure(
                fake, live_verify._face_hotspot_tag(ControllerButtonTarget.LT)
            )["color"],
            shell.COLORS["good"],
        )
        lb_calls = _configure_calls(
            fake, live_verify._face_hotspot_tag(ControllerButtonTarget.LB)
        )
        self.assertTrue(lb_calls)
        self.assertFalse(
            any(call.get("color") == shell.COLORS["good"] for call in lb_calls)
        )
        self.assertEqual(lb_calls[-1]["color"], shell.COLORS["muted"])

    def test_face_trigger_display_threshold_mutes_resting_noise(self) -> None:
        shell, service, fake = self._build_with_fake(
            _live_snap(
                buttons=frozenset(),
                left_trigger=10,
                right_trigger=0,
                left_stick_x=0,
                left_stick_y=0,
                right_stick_x=0,
                right_stick_y=0,
            )
        )
        self._tick(fake)

        low_trigger = _last_configure(
            fake, live_verify._face_hotspot_tag(ControllerButtonTarget.LT)
        )
        self.assertEqual(low_trigger["color"], shell.COLORS["muted"])
        self.assertEqual(low_trigger["fill"][3], 28)

        service._snapshot = _live_snap(
            buttons=frozenset(),
            left_trigger=180,
            right_trigger=0,
            left_stick_x=0,
            left_stick_y=0,
            right_stick_x=0,
            right_stick_y=0,
        )
        self._tick(fake)
        high_trigger = _last_configure(
            fake, live_verify._face_hotspot_tag(ControllerButtonTarget.LT)
        )
        self.assertEqual(high_trigger["color"], shell.COLORS["good"])
        self.assertGreater(high_trigger["fill"][3], 28)

    def test_face_stick_dot_deadzone_recenters_and_mutes_drift(self) -> None:
        shell, service, fake = self._build_with_fake(
            _live_snap(
                buttons=frozenset(),
                left_trigger=0,
                right_trigger=0,
                left_stick_x=int(0.05 * 32768),
                left_stick_y=0,
                right_stick_x=0,
                right_stick_y=0,
            )
        )
        self._tick(fake)

        cx, cy = live_verify._FACE_STICK_CENTERS["left"]
        drift_dot = _last_configure(fake, live_verify._face_stick_dot_tag("left"))
        self.assertEqual(drift_dot["color"], shell.COLORS["muted"])
        self.assertEqual(drift_dot["fill"], shell.COLORS["muted"])
        self.assertEqual(drift_dot["center"], [cx, cy])

        service._snapshot = _live_snap(
            buttons=frozenset(),
            left_trigger=0,
            right_trigger=0,
            left_stick_x=int(0.7 * 32768),
            left_stick_y=0,
            right_stick_x=0,
            right_stick_y=0,
        )
        self._tick(fake)
        deflected_dot = _last_configure(
            fake, live_verify._face_stick_dot_tag("left")
        )
        expected_x = (
            cx
            + service._snapshot.left_stick_normalized[0]
            * live_verify._FACE_STICK_DOT_TRAVEL
        )
        self.assertEqual(deflected_dot["color"], shell.COLORS["good"])
        self.assertEqual(deflected_dot["fill"], shell.COLORS["good"])
        self.assertAlmostEqual(deflected_dot["center"][0], expected_x, places=2)
        self.assertAlmostEqual(deflected_dot["center"][1], cy, places=2)

    def test_segmented_switch_toggles_prebuilt_view_visibility(self) -> None:
        shell, _service, fake = self._build_with_fake(_live_snap())
        fake.configure_item.reset_mock()

        with patch.object(live_verify, "dpg", fake):
            live_verify._set_workspace_view(shell, live_verify._WORKSPACE_VIEW_BACK)

        self.assertFalse(
            _last_configure(fake, live_verify.DIAGRAM_FACE_DRAWLIST_TAG)["show"]
        )
        self.assertTrue(
            _last_configure(fake, live_verify.DIAGRAM_BACK_DRAWLIST_TAG)["show"]
        )
        self.assertFalse(
            _last_configure(fake, live_verify.DIAGRAM_TOP_DRAWLIST_TAG)["show"]
        )

        fake.configure_item.reset_mock()
        with patch.object(live_verify, "dpg", fake):
            live_verify._set_workspace_view(shell, live_verify._WORKSPACE_VIEW_TOP)

        self.assertFalse(
            _last_configure(fake, live_verify.DIAGRAM_FACE_DRAWLIST_TAG)["show"]
        )
        self.assertFalse(
            _last_configure(fake, live_verify.DIAGRAM_BACK_DRAWLIST_TAG)["show"]
        )
        self.assertTrue(
            _last_configure(fake, live_verify.DIAGRAM_TOP_DRAWLIST_TAG)["show"]
        )

        fake.configure_item.reset_mock()
        with patch.object(live_verify, "dpg", fake):
            live_verify._set_workspace_view(shell, live_verify._WORKSPACE_VIEW_FRONT)

        self.assertTrue(
            _last_configure(fake, live_verify.DIAGRAM_FACE_DRAWLIST_TAG)["show"]
        )
        self.assertFalse(
            _last_configure(fake, live_verify.DIAGRAM_BACK_DRAWLIST_TAG)["show"]
        )
        self.assertFalse(
            _last_configure(fake, live_verify.DIAGRAM_TOP_DRAWLIST_TAG)["show"]
        )

    def test_back_view_is_not_live_lit_by_frame_refresh(self) -> None:
        shell, _service, fake = self._build_with_fake(
            _live_snap(buttons=frozenset({ControllerButtonTarget.A}))
        )
        with patch.object(live_verify, "dpg", fake):
            live_verify._set_workspace_view(shell, live_verify._WORKSPACE_VIEW_BACK)
        fake.configure_item.reset_mock()

        self._tick(fake)

        back_tags = {
            live_verify._back_hotspot_tag(slot)
            for slot in live_verify._BACK_PADDLE_SLOTS
        }
        touched = [
            call.args[0]
            for call in fake.configure_item.call_args_list
            if call.args and call.args[0] in back_tags
        ]
        self.assertEqual(touched, [])

    def test_top_view_lights_live_outputs_but_not_source_only_claws(self) -> None:
        shell, _service, fake = self._build_with_fake(
            _live_snap(
                buttons=frozenset(
                    {
                        ControllerButtonTarget.LB,
                        ControllerButtonTarget.RB,
                    }
                ),
                left_trigger=255,
                right_trigger=0,
            )
        )
        fake.configure_item.reset_mock()

        self._tick(fake)

        self.assertEqual(
            _last_configure(fake, live_verify._top_hotspot_tag("L1"))["color"],
            shell.COLORS["good"],
        )
        self.assertEqual(
            _last_configure(fake, live_verify._top_hotspot_tag("R1"))["color"],
            shell.COLORS["good"],
        )
        self.assertEqual(
            _last_configure(fake, live_verify._top_hotspot_tag("L2"))["color"],
            shell.COLORS["good"],
        )
        self.assertEqual(
            _last_configure(fake, live_verify._top_hotspot_tag("R2"))["color"],
            shell.COLORS["muted"],
        )
        source_tags = {
            live_verify._top_hotspot_tag("LK"),
            live_verify._top_hotspot_tag("RK"),
        }
        touched = [
            call.args[0]
            for call in fake.configure_item.call_args_list
            if call.args and call.args[0] in source_tags
        ]
        self.assertEqual(touched, [])

    def test_front_binding_badges_show_real_remaps_only(self) -> None:
        shell, _service, fake = self._build_with_fake(_live_snap())
        shell.last_controller_snapshot = empty_snapshot(
            button_bindings={
                ButtonSlot.A: ButtonMapping.controller_button(ControllerButtonTarget.B),
                ButtonSlot.B: ButtonMapping.controller_button(ControllerButtonTarget.B),
                ButtonSlot.X: ButtonMapping(
                    target_kind=0x02,
                    target_low=0x00,
                    target_value=ControllerButtonTarget.A.value,
                ),
            }
        )
        fake.set_value.reset_mock()
        fake.configure_item.reset_mock()

        with patch.object(live_verify, "dpg", fake):
            live_verify.refresh_binding_overlays(shell)

        self.assertEqual(
            _last_set_value(
                fake,
                live_verify._face_binding_badge_tag(ControllerButtonTarget.A),
            ),
            f"{live_verify._BINDING_BADGE_ARROW}B",
        )
        self.assertTrue(
            _last_configure(fake, live_verify._face_binding_badge_tag(ControllerButtonTarget.A))["show"]
        )
        for target in (ControllerButtonTarget.B, ControllerButtonTarget.X, ControllerButtonTarget.Y):
            with self.subTest(target=target.name):
                self.assertEqual(
                    _last_set_value(
                        fake,
                        live_verify._face_binding_badge_tag(target),
                    ),
                    "",
                )
                self.assertFalse(
                    _last_configure(fake, live_verify._face_binding_badge_tag(target))["show"]
                )

    def test_show_bindings_toggle_flips_badge_visibility(self) -> None:
        shell, _service, fake = self._build_with_fake(_live_snap())
        shell.last_controller_snapshot = empty_snapshot(
            button_bindings={
                ButtonSlot.A: ButtonMapping.controller_button(ControllerButtonTarget.B)
            }
        )
        with patch.object(live_verify, "dpg", fake):
            live_verify.refresh_binding_overlays(shell)

        fake.configure_item.reset_mock()
        with patch.object(live_verify, "dpg", fake):
            live_verify._set_binding_badges_visible(shell, False)
        self.assertFalse(
            _last_configure(fake, live_verify._face_binding_badge_tag(ControllerButtonTarget.A))["show"]
        )

        fake.configure_item.reset_mock()
        with patch.object(live_verify, "dpg", fake):
            live_verify._set_binding_badges_visible(shell, True)
        self.assertTrue(
            _last_configure(fake, live_verify._face_binding_badge_tag(ControllerButtonTarget.A))["show"]
        )

    def test_back_binding_badges_are_session_only_or_not_set_here(self) -> None:
        shell, _service, fake = self._build_with_fake(_live_snap())
        shell.last_controller_snapshot = empty_snapshot(
            back_paddle_bindings={
                MacroSlot.M1: BackPaddleBinding(target=ControllerButtonTarget.A),
                MacroSlot.M2: BackPaddleBinding(target=None),
            }
        )
        with patch.object(live_verify, "dpg", fake):
            live_verify._set_workspace_view(shell, live_verify._WORKSPACE_VIEW_BACK)
        fake.set_value.reset_mock()
        fake.configure_item.reset_mock()

        with patch.object(live_verify, "dpg", fake):
            live_verify.refresh_binding_overlays(shell)

        self.assertEqual(
            _last_set_value(fake, live_verify._back_binding_badge_tag(MacroSlot.M1)),
            f"{live_verify._BINDING_BADGE_ARROW}A",
        )
        self.assertEqual(
            _last_set_value(fake, live_verify._back_binding_badge_tag(MacroSlot.M2)),
            f"{live_verify._BINDING_BADGE_ARROW}{i18n.t('controller.back_paddles.unbound')}",
        )
        self.assertEqual(
            _last_set_value(fake, live_verify._back_binding_badge_tag(MacroSlot.LM)),
            i18n.t("controller.back_paddles.not_set_here"),
        )
        for slot in (MacroSlot.M1, MacroSlot.M2, MacroSlot.LM):
            with self.subTest(slot=slot.name):
                self.assertTrue(
                    _last_configure(fake, live_verify._back_binding_badge_tag(slot))["show"]
                )

    def test_select_control_updates_inspector_binding_and_face_highlight(self) -> None:
        shell, _service, fake = self._build_with_fake(_live_snap())
        shell.last_controller_snapshot = empty_snapshot(
            button_bindings={
                ButtonSlot.A: ButtonMapping.controller_button(ControllerButtonTarget.B)
            }
        )

        with patch.object(live_verify, "dpg", fake):
            live_verify._select_control(shell, ControllerButtonTarget.A)

        self.assertEqual(
            _last_set_value(fake, live_verify.LIVE_VERIFY_INSPECTOR_IDENTITY_TAG),
            "A",
        )
        self.assertEqual(
            _last_set_value(fake, live_verify.LIVE_VERIFY_INSPECTOR_BINDING_TAG),
            "A -> B",
        )
        self.assertEqual(
            _last_set_value(fake, live_verify.LIVE_VERIFY_INSPECTOR_REMAP_TAG),
            "(remapped)",
        )
        self.assertEqual(
            _last_configure(fake, live_verify._face_hotspot_tag(ControllerButtonTarget.A))["color"],
            shell.COLORS["accent_hover"],
        )

    def test_front_model_click_selects_control_through_row_button_path(self) -> None:
        shell, _service, fake = self._build_with_fake(_live_snap())
        point = _bounds_center(
            live_verify._face_hotspot_bounds(ControllerButtonTarget.A)
        )

        with patch.object(
            live_verify,
            "_select_control",
            wraps=live_verify._select_control,
        ) as select_spy:
            self._click_model(shell, fake, live_verify._WORKSPACE_VIEW_FRONT, point)

        select_spy.assert_called_once_with(shell, ControllerButtonTarget.A)
        self.assertIs(
            shell._live_verify_state.selected_control,
            ControllerButtonTarget.A,
        )
        self.assertEqual(
            _last_set_value(fake, live_verify.LIVE_VERIFY_INSPECTOR_IDENTITY_TAG),
            "A",
        )
        self.assertFalse(
            _last_configure(
                fake,
                live_verify._control_selectable_tag(ControllerButtonTarget.A),
            )["enabled"]
        )
        self.assertEqual(
            _last_configure(
                fake,
                live_verify._face_hotspot_tag(ControllerButtonTarget.A),
            )["color"],
            shell.COLORS["accent_hover"],
        )

    def test_back_model_click_selects_paddle_through_row_button_path(self) -> None:
        shell, _service, fake = self._build_with_fake(_live_snap())
        self._set_view(shell, fake, live_verify._WORKSPACE_VIEW_BACK)

        with patch.object(
            live_verify,
            "_select_control",
            wraps=live_verify._select_control,
        ) as select_spy:
            self._click_model(
                shell,
                fake,
                live_verify._WORKSPACE_VIEW_BACK,
                live_verify._back_paddle_center(MacroSlot.M1),
            )

        select_spy.assert_called_once_with(shell, MacroSlot.M1)
        self.assertIs(shell._live_verify_state.selected_control, MacroSlot.M1)
        self.assertEqual(
            _last_set_value(fake, live_verify.LIVE_VERIFY_INSPECTOR_IDENTITY_TAG),
            live_verify._control_identity(MacroSlot.M1),
        )
        self.assertFalse(
            _last_configure(
                fake,
                live_verify._control_selectable_tag(MacroSlot.M1),
            )["enabled"]
        )
        self.assertEqual(
            _last_configure(fake, live_verify._back_hotspot_tag(MacroSlot.M1)),
            {"color": shell.COLORS["accent_hover"], "thickness": 4.0},
        )

    def test_top_model_click_selects_output_through_row_button_path(self) -> None:
        shell, _service, fake = self._build_with_fake(
            _live_snap(buttons=frozenset(), left_trigger=0)
        )
        self._set_view(shell, fake, live_verify._WORKSPACE_VIEW_TOP)

        with patch.object(
            live_verify,
            "_select_control",
            wraps=live_verify._select_control,
        ) as select_spy:
            self._click_model(
                shell,
                fake,
                live_verify._WORKSPACE_VIEW_TOP,
                live_verify._top_control_center("L2"),
            )

        select_spy.assert_called_once_with(shell, ControllerButtonTarget.LT)
        self.assertIs(
            shell._live_verify_state.selected_control,
            ControllerButtonTarget.LT,
        )
        self.assertEqual(
            _last_set_value(fake, live_verify.LIVE_VERIFY_INSPECTOR_IDENTITY_TAG),
            "LT",
        )
        self.assertFalse(
            _last_configure(
                fake,
                live_verify._control_selectable_tag(ControllerButtonTarget.LT),
            )["enabled"]
        )
        self.assertEqual(
            _last_configure(fake, live_verify._top_hotspot_tag("L2")),
            {"color": shell.COLORS["accent_hover"], "thickness": 4.0},
        )

    def test_top_model_click_on_source_claw_selects_paddle_not_output(self) -> None:
        shell, _service, fake = self._build_with_fake(_live_snap(buttons=frozenset()))
        self._set_view(shell, fake, live_verify._WORKSPACE_VIEW_TOP)

        with patch.object(
            live_verify,
            "_select_control",
            wraps=live_verify._select_control,
        ) as select_spy:
            self._click_model(
                shell,
                fake,
                live_verify._WORKSPACE_VIEW_TOP,
                live_verify._top_control_center("LK"),
            )

        select_spy.assert_called_once_with(shell, MacroSlot.LK)
        self.assertIs(shell._live_verify_state.selected_control, MacroSlot.LK)
        self.assertEqual(
            _last_set_value(fake, live_verify.LIVE_VERIFY_INSPECTOR_IDENTITY_TAG),
            live_verify._control_identity(MacroSlot.LK),
        )
        self.assertFalse(
            _last_configure(
                fake,
                live_verify._control_selectable_tag(MacroSlot.LK),
            )["enabled"]
        )
        self.assertEqual(
            _last_configure(fake, live_verify._top_hotspot_tag("LK")),
            {"color": shell.COLORS["accent_hover"], "thickness": 4.0},
        )

    def test_empty_model_click_does_nothing_in_each_view(self) -> None:
        for view in live_verify._WORKSPACE_VIEWS:
            with self.subTest(view=view):
                shell, _service, fake = self._build_with_fake(_live_snap())
                with patch.object(live_verify, "dpg", fake):
                    live_verify._select_control(shell, ControllerButtonTarget.A)
                self._set_view(shell, fake, view)
                fake.configure_item.reset_mock()
                fake.set_value.reset_mock()

                with patch.object(
                    live_verify,
                    "_select_control",
                    wraps=live_verify._select_control,
                ) as select_spy:
                    self._click_model(shell, fake, view, (10, 10))

                select_spy.assert_not_called()
                self.assertIs(
                    shell._live_verify_state.selected_control,
                    ControllerButtonTarget.A,
                )
                fake.set_value.assert_not_called()
                fake.configure_item.assert_not_called()

    def test_selecting_lt_highlights_only_lt_not_lb(self) -> None:
        shell, _service, fake = self._build_with_fake(
            _live_snap(buttons=frozenset(), left_trigger=0, right_trigger=0)
        )

        with patch.object(live_verify, "dpg", fake):
            live_verify._select_control(shell, ControllerButtonTarget.LT)

        self.assertEqual(
            _last_configure(
                fake, live_verify._face_hotspot_tag(ControllerButtonTarget.LT)
            ),
            {"color": shell.COLORS["accent_hover"], "thickness": 4.0},
        )
        lb_calls = _configure_calls(
            fake, live_verify._face_hotspot_tag(ControllerButtonTarget.LB)
        )
        self.assertFalse(
            any(
                call.get("color") == shell.COLORS["accent_hover"]
                for call in lb_calls
            )
        )
        self.assertEqual(lb_calls[-1], {"thickness": 2.0})
        self.assertFalse(
            _last_configure(
                fake,
                live_verify._control_selectable_tag(ControllerButtonTarget.LT),
            )["enabled"]
        )
        self.assertTrue(
            _last_configure(
                fake,
                live_verify._control_selectable_tag(ControllerButtonTarget.LB),
            )["enabled"]
        )

    def test_inspector_live_block_shows_pressed_for_selected_button(self) -> None:
        shell, _service, fake = self._build_with_fake(
            _live_snap(buttons=frozenset({ControllerButtonTarget.A}))
        )
        with patch.object(live_verify, "dpg", fake):
            live_verify._select_control(shell, ControllerButtonTarget.A)

        self._tick(fake)

        self.assertEqual(
            _last_set_value(fake, live_verify.LIVE_VERIFY_INSPECTOR_LIVE_TAG),
            i18n.t("diagnostics.live_verify.inspector.pressed"),
        )
        self.assertEqual(
            _last_configure(fake, live_verify.LIVE_VERIFY_INSPECTOR_LIVE_TAG)["color"],
            shell.COLORS["good"],
        )

    def test_inspector_live_block_never_fakes_released_for_paddle(self) -> None:
        shell, _service, fake = self._build_with_fake(_live_snap(buttons=frozenset()))
        with patch.object(live_verify, "dpg", fake):
            live_verify._select_control(shell, MacroSlot.M1)

        self._tick(fake)

        value = _last_set_value(fake, live_verify.LIVE_VERIFY_INSPECTOR_LIVE_TAG)
        self.assertIn("Not readable live", value)
        self.assertIn("XInput", value)
        self.assertNotEqual(
            value,
            i18n.t("diagnostics.live_verify.inspector.released"),
        )
        self.assertEqual(
            _last_configure(fake, live_verify.LIVE_VERIFY_INSPECTOR_LIVE_TAG)["color"],
            shell.COLORS["muted"],
        )

    def test_inspector_binding_reproduces_absent_default_remap_raw_states(self) -> None:
        cases = [
            (
                ControllerButtonTarget.LB,
                {ButtonSlot.A: ButtonMapping.controller_button(ControllerButtonTarget.A)},
                "LB -> —",
                "",
                True,
            ),
            (
                ControllerButtonTarget.A,
                {ButtonSlot.A: ButtonMapping.controller_button(ControllerButtonTarget.A)},
                "A -> A",
                "",
                False,
            ),
            (
                ControllerButtonTarget.A,
                {ButtonSlot.A: ButtonMapping.controller_button(ControllerButtonTarget.B)},
                "A -> B",
                "(remapped)",
                False,
            ),
            (
                ControllerButtonTarget.A,
                {
                    ButtonSlot.A: ButtonMapping(
                        target_kind=0x02,
                        target_low=0x00,
                        target_value=ControllerButtonTarget.B.value,
                    )
                },
                "A -> kind=0x02 low=0x00 val=0x10",
                "",
                False,
            ),
        ]
        for selected, bindings, expected, remap, tip_shown in cases:
            with self.subTest(selected=selected.name, expected=expected):
                shell, _service, fake = self._build_with_fake(_live_snap())
                shell.last_controller_snapshot = empty_snapshot(button_bindings=bindings)
                with patch.object(live_verify, "dpg", fake):
                    live_verify._select_control(shell, selected)

                self.assertEqual(
                    _last_set_value(fake, live_verify.LIVE_VERIFY_INSPECTOR_BINDING_TAG),
                    expected,
                )
                self.assertEqual(
                    _last_set_value(fake, live_verify.LIVE_VERIFY_INSPECTOR_REMAP_TAG),
                    remap,
                )
                self.assertEqual(
                    _last_configure(fake, live_verify.LIVE_VERIFY_INSPECTOR_BINDING_TIP_TAG)["show"],
                    tip_shown,
                )

    def test_inspector_binding_shows_paddle_not_set_here(self) -> None:
        shell, _service, fake = self._build_with_fake(_live_snap())
        shell.last_controller_snapshot = empty_snapshot(back_paddle_bindings={})

        with patch.object(live_verify, "dpg", fake):
            live_verify._select_control(shell, MacroSlot.M1)

        self.assertEqual(
            _last_set_value(fake, live_verify.LIVE_VERIFY_INSPECTOR_BINDING_TAG),
            f"M1 -> {i18n.t('controller.back_paddles.not_set_here')}",
        )

    def test_inspector_binding_shows_known_session_paddle_target(self) -> None:
        shell, _service, fake = self._build_with_fake(_live_snap())
        shell.last_controller_snapshot = empty_snapshot(
            back_paddle_bindings={
                MacroSlot.M1: BackPaddleBinding(target=ControllerButtonTarget.A)
            }
        )

        with patch.object(live_verify, "dpg", fake):
            live_verify._select_control(shell, MacroSlot.M1)

        self.assertEqual(
            _last_set_value(fake, live_verify.LIVE_VERIFY_INSPECTOR_BINDING_TAG),
            "M1 -> A",
        )

    def test_edit_binding_navigates_to_buttons_with_source_preselected(self) -> None:
        shell, _service, fake = self._build_with_fake(_live_snap())
        shell.switch_screen = MagicMock()
        shell.on_binding_source_changed = MagicMock()
        with patch.object(live_verify, "dpg", fake):
            live_verify._select_control(shell, ControllerButtonTarget.UP)

        fake.set_value.reset_mock()
        with patch.object(live_verify, "dpg", fake):
            live_verify._edit_selected_binding(shell)

        self.assertEqual(shell.controller_active_tab, "buttons")
        shell.switch_screen.assert_called_once_with("controller")
        fake.set_value.assert_any_call("binding_source_combo", "Up")
        shell.on_binding_source_changed.assert_called_once_with("Up")

    def test_edit_binding_for_back_paddle_navigates_to_back_paddles_section(self) -> None:
        shell, _service, fake = self._build_with_fake(_live_snap())
        shell.switch_screen = MagicMock()
        with patch.object(live_verify, "dpg", fake):
            live_verify._select_control(shell, MacroSlot.M1)

        fake.set_value.reset_mock()
        fake.focus_item.reset_mock()
        with patch.object(live_verify, "dpg", fake):
            live_verify._edit_selected_binding(shell)

        self.assertEqual(shell.controller_active_tab, "buttons")
        shell.switch_screen.assert_called_once_with("controller")
        fake.focus_item.assert_called_once_with("back_paddle_combo_M1")
        self.assertFalse(
            any(
                call.args[:1] == ("binding_source_combo",)
                for call in fake.set_value.call_args_list
            )
        )

    def test_edit_binding_link_hides_for_non_bindable_selection(self) -> None:
        shell, _service, fake = self._build_with_fake(_live_snap())
        shell._live_verify_state.selected_control = object()
        fake.configure_item.reset_mock()

        with patch.object(live_verify, "dpg", fake):
            live_verify._refresh_inspector_static(shell)

        cfg = _last_configure(fake, live_verify.LIVE_VERIFY_INSPECTOR_EDIT_TAG)
        self.assertFalse(cfg["show"])
        self.assertFalse(cfg["enabled"])

    def test_inspector_refresh_guarded_no_throw_when_unmounted(self) -> None:
        shell, _service, fake = self._build_with_fake(_live_snap())
        fake._exists["v"] = False
        shell._live_verify_state.selected_control = ControllerButtonTarget.A
        fake.set_value.reset_mock()
        fake.configure_item.reset_mock()

        with patch.object(live_verify, "dpg", fake):
            live_verify._refresh_inspector_live(shell, _live_snap())
            live_verify.refresh_inspector_binding(shell)

        # Only existence probes are expected; no value/config writes when all
        # inspector tags are reported unmounted.
        fake.set_value.assert_not_called()
        fake.configure_item.assert_not_called()

    def test_face_refresh_guarded_no_throw_when_unmounted(self) -> None:
        shell = SimpleNamespace(COLORS={"good": (1, 2, 3, 255), "muted": (4, 5, 6, 255)})
        fake = MagicMock()
        fake.does_item_exist.return_value = False
        with patch.object(live_verify, "dpg", fake):
            live_verify._refresh_live_face_highlights(
                shell,
                _live_snap(buttons=frozenset({ControllerButtonTarget.A})),
            )
        fake.configure_item.assert_not_called()


# ---------------------------------------------------------------------------
# Part I.3 — inline deadzone live-write (shell-side write safety / J / L)
# ---------------------------------------------------------------------------


class DiagnosticsDeadzoneWriteTests(unittest.TestCase):
    def _shell(self, current: StickDeadzones):
        service = _DeadzoneService(current)
        shell = _make_write_shell(settings_service=service)
        shell._diag_deadzone_hydrated = True
        return shell, service

    def _queue_elapsed_deadzone_write(self, shell, deadzones: StickDeadzones) -> None:
        """Build a real metadata-carrying pending throttle entry for a flush test."""

        throttle = shell._slider_throttle
        now = monotonic()
        throttle._last_write_ts["deadzones"] = now
        self.assertFalse(
            throttle.should_write_now(
                "deadzones",
                deadzones,
                now=now + 0.001,
                no_restore_point=False,
                stable_identifier=shell._manual_write_stable_identifier(),
            )
        )
        throttle._last_write_ts["deadzones"] = monotonic() - 60.0

    def test_busy_refuses_without_writing(self) -> None:
        shell, service = self._shell(StickDeadzones(5, 6, 7, 8))
        shell._hid_job_in_flight = True
        out = _capture(
            lambda: shell.apply_diagnostics_deadzone(StickDeadzones(1, 2, 3, 4))
        )
        self.assertIsNone(out)
        self.assertEqual(service.writes, [])

    def test_unhydrated_ignores_callback(self) -> None:
        shell, service = self._shell(StickDeadzones(0, 0, 0, 0))
        shell._diag_deadzone_hydrated = False
        _capture(lambda: shell.apply_diagnostics_deadzone(StickDeadzones(1, 2, 3, 4)))
        self.assertEqual(service.writes, [])

    def _sync(self, shell, deadzones, *, mounted: bool = True, shown=None) -> MagicMock:
        shown = shown or StickDeadzones(0, 0, 0, 0)
        fake = MagicMock()
        fake.does_item_exist.return_value = mounted
        fake.get_value.side_effect = {
            live_verify._deadzone_slider_tag("left", "center"): shown.left_center,
            live_verify._deadzone_slider_tag("right", "center"): shown.right_center,
            live_verify._deadzone_slider_tag("left", "outer"): shown.left_outer,
            live_verify._deadzone_slider_tag("right", "outer"): shown.right_outer,
        }.get
        with patch.object(live_verify, "dpg", fake):
            live_verify.sync_deadzone_card(shell, deadzones)
        return fake

    def test_finished_read_replaces_values_a_profile_apply_changed(self) -> None:
        shell, _service = self._shell(StickDeadzones(0, 0, 0, 0))
        shell._diag_deadzone_hydrated = False
        fresh = StickDeadzones(left_center=1, right_center=2, left_outer=3, right_outer=4)
        fake = self._sync(shell, fresh)
        self.assertEqual(
            {call.args for call in fake.set_value.call_args_list},
            {
                (live_verify._deadzone_slider_tag("left", "center"), 1),
                (live_verify._deadzone_slider_tag("right", "center"), 2),
                (live_verify._deadzone_slider_tag("left", "outer"), 3),
                (live_verify._deadzone_slider_tag("right", "outer"), 4),
            },
        )
        self.assertTrue(all(c.kwargs == {"enabled": True} for c in fake.configure_item.call_args_list))
        self.assertTrue(shell._diag_deadzone_hydrated)
        self.assertEqual(shell._diag_deadzone_status_key, "idle")

    def test_read_without_deadzones_locks_the_sliders_and_says_so(self) -> None:
        shell, service = self._shell(StickDeadzones(0, 0, 0, 0))
        fake = self._sync(shell, None)
        fake.set_value.assert_not_called()
        self.assertEqual(fake.configure_item.call_count, 4)
        self.assertTrue(all(c.kwargs == {"enabled": False} for c in fake.configure_item.call_args_list))
        self.assertEqual(shell._diag_deadzone_status_key, "unavailable")
        _capture(lambda: shell.apply_diagnostics_deadzone(StickDeadzones(1, 2, 3, 4)))
        self.assertEqual(service.writes, [])

    def test_verified_status_only_outlives_a_read_of_the_same_values(self) -> None:
        shell, _service = self._shell(StickDeadzones(0, 0, 0, 0))
        written = StickDeadzones(5, 6, 7, 8)
        shell._diag_deadzone_status_key = "verified"
        self._sync(shell, written, shown=written)
        self.assertEqual(shell._diag_deadzone_status_key, "verified")
        self._sync(shell, StickDeadzones(1, 2, 3, 4), shown=written)
        self.assertEqual(shell._diag_deadzone_status_key, "idle")

    def test_newer_bulk_write_drops_the_queued_drag_it_replaces(self) -> None:
        profile = empty_snapshot(deadzones=StickDeadzones(1, 2, 3, 4))
        starts = {
            "profile": lambda shell: shell._apply_wrapper_profile_snapshot(
                "Apex", profile, include_device=False
            ),
            "restore": lambda shell: shell._prepare_controller_snapshot_for_restore(),
        }
        for name, start in starts.items():
            with self.subTest(name):
                shell, service = self._shell(StickDeadzones(0, 0, 0, 0))
                shell._apply_snapshot_to_controller = MagicMock(return_value=ApplyResult())
                shell.refresh_from_controller = MagicMock()
                shell._attach_profile_apply_readback_verification = MagicMock(return_value=True)
                self._queue_elapsed_deadzone_write(shell, StickDeadzones(9, 9, 9, 9))
                _capture(lambda: start(shell))
                _capture(shell._flush_slider_throttle)
                self.assertEqual(service.writes, [])
                # Nothing was sent, so the status must not say it was.
                self.assertEqual(shell._diag_deadzone_status_key, "idle")

    def test_profile_without_deadzones_keeps_the_queued_drag(self) -> None:
        shell, _service = self._shell(StickDeadzones(0, 0, 0, 0))
        self._queue_elapsed_deadzone_write(shell, StickDeadzones(9, 9, 9, 9))
        shell._supersede_slider_writes(app_shell._slider_fields_in(empty_snapshot()))
        self.assertEqual(shell._slider_throttle.peek_pending(), ["deadzones"])

    def test_read_leaves_an_unmounted_card_or_a_settling_write_alone(self) -> None:
        shell, _service = self._shell(StickDeadzones(0, 0, 0, 0))
        self._sync(shell, None, mounted=False)
        self.assertTrue(shell._diag_deadzone_hydrated)
        self._queue_elapsed_deadzone_write(shell, StickDeadzones(9, 9, 9, 9))
        fake = self._sync(shell, StickDeadzones(1, 2, 3, 4))
        fake.set_value.assert_not_called()
        fake.configure_item.assert_not_called()

    def test_leading_edge_writes_full_frame_without_readback(self) -> None:
        shell, service = self._shell(StickDeadzones(0, 0, 0, 0))
        dz = StickDeadzones(left_center=10, right_center=20, left_outer=30, right_outer=40)
        _capture(lambda: shell.apply_diagnostics_deadzone(dz))
        # The whole StickDeadzones (all 4 fields) is written, not a partial.
        self.assertEqual(service.writes, [dz])
        # Read-back is deferred to the trailing flush, not the leading edge.
        self.assertEqual(service.read_calls, 0)
        self.assertEqual(shell._diag_deadzone_status_key, "sending")

    def test_throttle_suppresses_second_write_and_stores_pending(self) -> None:
        shell, service = self._shell(StickDeadzones(0, 0, 0, 0))
        _capture(lambda: shell.apply_diagnostics_deadzone(StickDeadzones(1, 1, 1, 1)))
        _capture(lambda: shell.apply_diagnostics_deadzone(StickDeadzones(2, 2, 2, 2)))
        self.assertEqual(len(service.writes), 1)  # second is throttled
        pending = shell._slider_throttle._pending.get("deadzones")
        self.assertIsNotNone(pending)
        self.assertEqual(pending.value, StickDeadzones(2, 2, 2, 2))
        self.assertFalse(pending.no_restore_point)
        self.assertEqual(pending.stable_identifier, "unknown")

    def test_flush_writes_trailing_value_and_verifies(self) -> None:
        shell, service = self._shell(StickDeadzones(0, 0, 0, 0))
        dz = StickDeadzones(3, 3, 3, 3)
        service.readback = dz
        self._queue_elapsed_deadzone_write(shell, dz)
        _capture(shell._flush_slider_throttle)
        self.assertIn(dz, service.writes)
        self.assertGreaterEqual(service.read_calls, 1)  # read-back on flush
        self.assertEqual(shell._diag_deadzone_status_key, "verified")

    def test_flush_mismatch_sets_mismatch_status(self) -> None:
        shell, service = self._shell(StickDeadzones(0, 0, 0, 0))
        dz = StickDeadzones(3, 3, 3, 3)
        service.readback = StickDeadzones(9, 9, 9, 9)  # firmware reports something else
        self._queue_elapsed_deadzone_write(shell, dz)
        _capture(shell._flush_slider_throttle)
        self.assertEqual(shell._diag_deadzone_status_key, "mismatch")

    def test_mismatch_shows_the_values_that_were_found(self) -> None:
        # The next slider edit sends all four values.
        shell, service = self._shell(StickDeadzones(0, 0, 0, 0))
        shell._dpg_context_ready = True
        found = StickDeadzones(9, 9, 9, 9)
        service.readback = found
        self._queue_elapsed_deadzone_write(shell, StickDeadzones(3, 3, 3, 3))
        with patch("zd_app.ui.app_shell.live_verify.sync_deadzone_card") as sync, patch(
            "zd_app.ui.app_shell.controller.refresh_state"
        ), patch.object(shell, "refresh_shell"):
            _capture(shell._flush_slider_throttle)
        sync.assert_called_once_with(shell, found)
        self.assertEqual(shell._diag_deadzone_status_key, "mismatch")

    def test_flush_timeout_marks_sent_unverified(self) -> None:
        # Item J: a read-back TimeoutError after a SUCCESSFUL write reports
        # "sent, could not verify" — never a mismatch/failure — and never raises
        # on the render thread (the write already landed).
        service = _TimeoutReadDeadzoneService(StickDeadzones(0, 0, 0, 0))
        shell = _make_write_shell(settings_service=service)
        shell._diag_deadzone_hydrated = True
        dz = StickDeadzones(3, 3, 3, 3)
        self._queue_elapsed_deadzone_write(shell, dz)
        _capture(shell._flush_slider_throttle)  # must not raise
        self.assertIn(dz, service.writes)  # the write landed
        self.assertEqual(shell._diag_deadzone_status_key, "sent_unverified")

    def test_verify_read_runs_off_the_render_thread(self) -> None:
        # Item J: the confirm read is handed to the HID executor (worker
        # thread), not run inline on the render thread; the status stays
        # "verifying" until the completion drains, then firms to "verified".
        service = _DeadzoneService(StickDeadzones(0, 0, 0, 0))
        shell = _make_write_shell(settings_service=service)
        shell._diag_deadzone_hydrated = True
        recorded: list = []
        shell._hid_executor = lambda job, deliver: recorded.append((job, deliver))
        dz = StickDeadzones(3, 3, 3, 3)
        service.readback = dz
        self._queue_elapsed_deadzone_write(shell, dz)
        _capture(shell._flush_slider_throttle)
        # Write landed synchronously; the read is deferred to the worker.
        self.assertIn(dz, service.writes)
        self.assertEqual(service.read_calls, 0)  # NOT read on the render thread
        self.assertEqual(shell._diag_deadzone_status_key, "verifying")
        self.assertEqual(len(recorded), 1)
        # Run the worker job, deliver its result, then drain on the render
        # thread — only now does the status firm up.
        job, deliver = recorded[0]
        deliver(job())
        self.assertGreaterEqual(service.read_calls, 1)
        _capture(shell._drain_hid_job_completions)
        self.assertEqual(shell._diag_deadzone_status_key, "verified")

    def test_verify_match_degrades_when_connected_controller_changes(self) -> None:
        service = _DeadzoneService(StickDeadzones(0, 0, 0, 0))
        shell = _make_write_shell(settings_service=service)
        shell._diag_deadzone_hydrated = True
        state = shell.device_service.state
        state.connection_state = "connected"
        state.device_class = "zd_ultimate_legend"
        state.stable_identifier = "zd-unit-a"
        shell._observe_controller_presence()
        recorded: list = []
        shell._hid_executor = lambda job, deliver: recorded.append((job, deliver))
        dz = StickDeadzones(3, 3, 3, 3)
        service.readback = dz
        self._queue_elapsed_deadzone_write(shell, dz)
        _capture(shell._flush_slider_throttle)

        state.stable_identifier = "zd-unit-b"
        shell._observe_controller_presence()
        job, deliver = recorded[0]
        deliver(job())
        _capture(shell._drain_hid_job_completions)

        self.assertEqual(shell._diag_deadzone_status_key, "sent_unverified")

    def test_trailing_flush_during_in_flight_verify_reaches_final_state(self) -> None:
        # Item L: a deadzone trailing flush that comes due WHILE a prior
        # read-back verify still holds the gate must not strand the inline
        # status. The verify holds _hid_job_in_flight for ~1s (settle + read),
        # far longer than the throttle window, so a release mid-verify used to
        # land in the in-flight branch, which CONSUMED + dropped the pending —
        # leaving the status pinned at "sending" forever. The pending must be
        # re-queued and verify the moment the gate clears, so the status always
        # ends at a final state (never stuck at sending/verifying).
        service = _DeadzoneService(StickDeadzones(0, 0, 0, 0))
        shell = _make_write_shell(settings_service=service)
        shell._diag_deadzone_hydrated = True
        recorded: list = []
        shell._hid_executor = lambda job, deliver: recorded.append((job, deliver))
        throttle = shell._slider_throttle

        # Drag 1 commits + schedules an off-thread verify: the gate closes and
        # the status parks at "verifying" until the read-back drains.
        dz1 = StickDeadzones(3, 3, 3, 3)
        service.readback = dz1
        self._queue_elapsed_deadzone_write(shell, dz1)
        _capture(shell._flush_slider_throttle)
        self.assertTrue(shell._hid_job_in_flight)  # the verify holds the gate
        self.assertEqual(shell._diag_deadzone_status_key, "verifying")

        # The user keeps dragging: a newer final value is pending while the
        # verify still holds the gate. The render tick fires the flush, but the
        # gate is in flight — the pending must be RE-QUEUED, not consumed.
        dz2 = StickDeadzones(7, 7, 7, 7)
        self._queue_elapsed_deadzone_write(shell, dz2)
        _capture(shell._flush_slider_throttle)
        pending = throttle._pending.get("deadzones")
        self.assertIsNotNone(pending)
        self.assertEqual(pending.value, dz2)  # not consumed
        self.assertEqual(shell._diag_deadzone_status_key, "verifying")

        # Verify 1 drains: the gate reliably clears and dz1's status firms up.
        job1, deliver1 = recorded[0]
        deliver1(job1())
        _capture(shell._drain_hid_job_completions)
        self.assertFalse(shell._hid_job_in_flight)  # gate clears after the drain

        # The very next flush (gate now open) fires the re-queued dz2 trailing
        # write + its own verify — no further user input required.
        service.readback = dz2
        _capture(shell._flush_slider_throttle)
        self.assertIn(dz2, service.writes)  # drag-2 final value actually landed
        self.assertEqual(shell._diag_deadzone_status_key, "verifying")
        job2, deliver2 = recorded[1]
        deliver2(job2())
        _capture(shell._drain_hid_job_completions)

        # Ends at a final state — never stranded at sending/verifying.
        self.assertIn(
            shell._diag_deadzone_status_key,
            {"verified", "mismatch", "sent_unverified"},
        )
        self.assertEqual(shell._diag_deadzone_status_key, "verified")

    def test_single_callback_change_reaches_final_status(self) -> None:
        # Item N3: a SINGLE apply_diagnostics_deadzone call (a quick flick / a
        # drag that ends on its leading edge) creates NO trailing pending, so the
        # multi-callback trailing flush never runs — the inline status used to
        # strand at "sending" forever. The leading-edge value must arm a deferred
        # verify that fires once the throttle quiet window elapses, so a single
        # change still resolves to a FINAL status (verified/sent_unverified/
        # mismatch), never sending/verifying.
        shell, service = self._shell(StickDeadzones(0, 0, 0, 0))
        dz = StickDeadzones(12, 12, 12, 12)
        service.readback = dz
        # One callback only — the leading-edge write; no follow-up drag tick, so
        # nothing lands in the throttle's pending map.
        _capture(lambda: shell.apply_diagnostics_deadzone(dz))
        self.assertEqual(service.writes, [dz])  # value committed once
        self.assertEqual(service.read_calls, 0)  # no read on the leading edge
        self.assertEqual(shell._diag_deadzone_status_key, "sending")  # before the window
        self.assertEqual(shell._slider_throttle._pending.get("deadzones"), None)  # no pending
        self.assertEqual(
            shell._deadzone_pending_verify.written,
            dz,
        )  # deferred verify armed with its controller token
        # Age the leading write past the throttle quiet window so the deferred
        # verify is due, then drain one render tick's flush (sync mode -> the
        # read-back verify runs inline and firms the status).
        shell._slider_throttle._last_write_ts["deadzones"] = monotonic() - 60.0
        _capture(shell._flush_slider_throttle)
        self.assertEqual(service.writes, [dz])  # the verify is a READ, not a re-write
        self.assertGreaterEqual(service.read_calls, 1)  # deferred read-back ran
        self.assertNotIn(shell._diag_deadzone_status_key, {"sending", "verifying"})
        self.assertEqual(shell._diag_deadzone_status_key, "verified")
        self.assertIsNone(shell._deadzone_pending_verify)  # consumed, won't re-fire


# ---------------------------------------------------------------------------
# Part I.4 — F3 rich diagnostic bundle re-point
# ---------------------------------------------------------------------------


class ExportRichBundleTests(unittest.TestCase):
    def _bundle(self, *, result):
        bundle = MagicMock(spec=DiagnosticBundleService)
        bundle.base_dir = Path(tempfile.gettempdir())
        bundle.preview_bundle_manifest.return_value = (
            DiagnosticBundlePreviewManifest(
                items=(
                    DiagnosticBundlePreviewItem(
                        key="report",
                        count=1,
                        member_count=1,
                        member_paths=("report.md",),
                    ),
                ),
                excluded_items=(),
                member_paths=("report.md",),
            )
        )
        bundle.generate_bundle_zip.return_value = result
        return bundle

    def test_export_opens_preview_before_writing_bundle(self) -> None:
        shell = _make_write_shell(settings_service=MagicMock())
        result = Path(tempfile.gettempdir()) / "diagnostic_bundle_test.zip"
        bundle = self._bundle(result=result)
        shell.diagnostic_bundle_service = bundle
        with patch(
            "zd_app.ui.app_shell.diagnostic_bundle_preview.open_preview_modal"
        ) as open_preview:
            shell.export_rich_diagnostic_bundle()

        bundle.preview_bundle_manifest.assert_called_once()
        bundle.generate_bundle_zip.assert_not_called()
        open_preview.assert_called_once()
        self.assertIs(open_preview.call_args.args[0], shell)
        self.assertIs(
            open_preview.call_args.args[1],
            bundle.preview_bundle_manifest.return_value,
        )

    def test_preview_takes_the_seam_when_another_transition_holds_the_slot(self) -> None:
        # Export stays enabled during HID jobs, so the click can land while a
        # job's outcome modal holds the create slot; then the preview is
        # arbitrated instead of built inline beside that create.
        shell = _make_write_shell(settings_service=MagicMock())
        shell.diagnostic_bundle_service = self._bundle(
            result=Path(tempfile.gettempdir()) / "diagnostic_bundle_test.zip"
        )
        shell._modal_open_needs_seam = MagicMock(return_value=True)
        shell._defer_modal_swap = MagicMock()
        with patch(
            "zd_app.ui.app_shell.diagnostic_bundle_preview.open_preview_modal"
        ) as open_preview:
            shell.export_rich_diagnostic_bundle()
            open_preview.assert_not_called()
            kwargs = shell._defer_modal_swap.call_args.kwargs
            self.assertEqual(kwargs["key"], "diagnostics_bundle_preview")
            self.assertEqual(kwargs["owner_screen"], "diagnostics")
            self.assertTrue(kwargs["notify_if_dropped"])
            shell._defer_modal_swap.call_args.args[0]()  # the deferred create
        open_preview.assert_called_once()

    def test_front_door_check_never_touches_dpg_without_a_context(self) -> None:
        # dpg.does_item_exist with no context is a native access violation
        # that kills the whole test process; with no context nothing can share
        # a pass anyway.
        shell = _make_write_shell(settings_service=MagicMock())
        shell._dpg_context_ready = False
        with patch(
            "zd_app.ui.app_shell.dpg.does_item_exist",
            side_effect=AssertionError("touched dpg with no context"),
        ):
            self.assertFalse(shell._modal_open_needs_seam("any_tag", "any_key"))

    def test_preview_export_calls_generate_bundle_zip_with_rich_args(self) -> None:
        shell = _make_write_shell(settings_service=MagicMock())
        result = Path(tempfile.gettempdir()) / "diagnostic_bundle_test.zip"
        bundle = self._bundle(result=result)
        shell.diagnostic_bundle_service = bundle
        with patch(
            "zd_app.ui.app_shell.diagnostic_bundle_preview.open_preview_modal"
        ) as open_preview:
            shell.export_rich_diagnostic_bundle()
        on_export = open_preview.call_args.kwargs["on_export"]
        with patch("zd_app.ui.app_shell.os.startfile", create=True):
            on_export()
        bundle.generate_bundle_zip.assert_called_once()
        _args, kwargs = bundle.generate_bundle_zip.call_args
        self.assertTrue(kwargs.get("include_archived"))
        self.assertEqual(kwargs.get("health_report_limit"), 5)
        self.assertEqual(kwargs.get("wear_ledger_days"), 90)
        bundle.emit_generated_event.assert_called_once()

    def test_export_guards_none_result(self) -> None:
        shell = _make_write_shell(settings_service=MagicMock())
        bundle = self._bundle(result=None)
        shell.diagnostic_bundle_service = bundle
        with patch(
            "zd_app.ui.app_shell.diagnostic_bundle_preview.open_preview_modal"
        ) as open_preview:
            shell.export_rich_diagnostic_bundle()
        on_export = open_preview.call_args.kwargs["on_export"]
        with patch("zd_app.ui.app_shell.os.startfile", create=True):
            on_export()
        bundle.emit_generated_event.assert_not_called()

    def test_export_guards_missing_service(self) -> None:
        shell = _make_write_shell(settings_service=MagicMock())
        shell.diagnostic_bundle_service = None
        # Must not raise even when no bundle service is wired.
        shell.export_rich_diagnostic_bundle()


# ---------------------------------------------------------------------------
# Part I.5 — nav wiring + Diagnostics link
# ---------------------------------------------------------------------------


class LiveVerifyNavWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        i18n._loaded.clear()
        i18n._reverse_en.clear()
        i18n.set_locale("en")

    def test_live_verify_registered_in_nav_after_diagnostics(self) -> None:
        self.assertIn("live_verify", AppShell.NAV_ITEMS)
        items = list(AppShell.NAV_ITEMS)
        self.assertEqual(items[items.index("diagnostics") + 1], "live_verify")

    def test_live_verify_screen_builder_points_to_module(self) -> None:
        self.assertIs(AppShell.SCREEN_BUILDERS.get("live_verify"), live_verify.build)

    def test_live_verify_canonicalizes_from_display_name(self) -> None:
        # The SCREEN_ALIASES entry lets a display-name caller resolve the screen.
        self.assertEqual(AppShell.SCREEN_ALIASES.get("Live Verify"), "live_verify")

    def test_diagnostics_has_open_live_verify_link_that_navigates(self) -> None:
        dpg.create_context()
        try:
            shell = make_shell(settings_service=MagicMock())
            with dpg.window():
                with dpg.child_window(tag="content_region"):
                    pass
            diagnostics.build(shell, "content_region")
            self.assertTrue(
                dpg.does_item_exist(diagnostics.OPEN_LIVE_VERIFY_BUTTON_TAG)
            )
            # Invoking the link navigates to the dedicated screen.
            recorded: list = []
            shell.switch_screen = lambda screen: recorded.append(screen)
            cfg = dpg.get_item_configuration(diagnostics.OPEN_LIVE_VERIFY_BUTTON_TAG)
            cfg["callback"]()
            self.assertEqual(recorded, ["live_verify"])
        finally:
            dpg.destroy_context()


# ---------------------------------------------------------------------------
# Part I.5 — en/zh parity for new + existing keys
# ---------------------------------------------------------------------------


class LiveVerifyI18nTests(unittest.TestCase):
    def _locales(self):
        locale_dir = Path("zd_app/i18n/locales")
        en = json.loads((locale_dir / "en.json").read_text(encoding="utf-8"))
        zh = json.loads((locale_dir / "zh-CN.json").read_text(encoding="utf-8"))
        return en, zh

    def test_new_keys_present_and_nonempty_in_both_locales(self) -> None:
        en, zh = self._locales()
        required = [
            "nav.live_verify",
            "diagnostics.live_verify.open_button",
            "diagnostics.live_verify.buttons_triggers_title",
            "diagnostics.live_verify.title",
            "diagnostics.live_verify.intro",
            "diagnostics.live_verify.availability.unavailable",
            "diagnostics.live_verify.availability.no_controller",
            "diagnostics.live_verify.availability.live",
            "diagnostics.live_verify.run_stick_test",
            "diagnostics.live_verify.stop_stick_test",
            "diagnostics.live_verify.error",
            "diagnostics.live_verify.error_gated",
            "diagnostics.live_verify.coverage",
            "diagnostics.live_verify.circularity_help",
            "diagnostics.live_verify.buttons.title",
            "diagnostics.live_verify.triggers.title",
            "diagnostics.live_verify.face_diagram.title",
            "diagnostics.live_verify.face_diagram.home",
            "diagnostics.live_verify.face_diagram.note",
            "diagnostics.live_verify.face_diagram.source_note",
            "diagnostics.live_verify.deadzone.title",
            "diagnostics.live_verify.deadzone.note",
            "diagnostics.live_verify.deadzone.status.verified",
            "diagnostics.live_verify.deadzone.status.verifying",
            "diagnostics.live_verify.deadzone.status.mismatch",
            "diagnostics.live_verify.deadzone.status.sent_unverified",
            "diagnostics.trust_anchor_intro",
            "diagnostics.actions.bundle_note",
            "diagnostics.stale_warning.headline",
            "diagnostics.stale_warning.helper",
            "diagnostics.trust.body",
            "log.diagnostics.bundle_unavailable",
            "log.diagnostics.bundle_failed",
            # Player-slot override row (multi-slot selection).
            "diagnostics.live_verify.player.control_label",
            "diagnostics.live_verify.player.auto",
            "diagnostics.live_verify.player.slot",
            "diagnostics.live_verify.player.active",
            "diagnostics.live_verify.player.none",
            "diagnostics.live_verify.workspace.title",
            "diagnostics.live_verify.workspace.front_view",
            "diagnostics.live_verify.workspace.back_view",
            "diagnostics.live_verify.workspace.top_view",
            "diagnostics.live_verify.workspace.show_bindings",
            "diagnostics.live_verify.workspace.select_label",
            "diagnostics.live_verify.workspace.paddles_label",
            "diagnostics.live_verify.back_diagram.title",
            "diagnostics.live_verify.back_diagram.note",
            "diagnostics.live_verify.top_diagram.title",
            "diagnostics.live_verify.top_diagram.note",
            "diagnostics.live_verify.binding_guide.title",
            "diagnostics.live_verify.binding_guide.framing",
            "diagnostics.live_verify.binding_guide.assign",
            "diagnostics.live_verify.binding_guide.clear",
            "diagnostics.live_verify.binding_guide.profiles",
            "diagnostics.live_verify.advanced.sticks",
            "diagnostics.live_verify.advanced.buttons",
            "diagnostics.live_verify.advanced.deadzone",
            "diagnostics.live_verify.inspector.title",
            "diagnostics.live_verify.inspector.select_hint",
            "diagnostics.live_verify.inspector.identity",
            "diagnostics.live_verify.inspector.live",
            "diagnostics.live_verify.inspector.binding",
            "diagnostics.live_verify.inspector.explanation",
            "diagnostics.live_verify.inspector.paddle_identity",
            "diagnostics.live_verify.inspector.pressed",
            "diagnostics.live_verify.inspector.released",
            "diagnostics.live_verify.inspector.trigger_value",
            "diagnostics.live_verify.inspector.stick_value",
            "diagnostics.live_verify.inspector.not_readable_live",
            "diagnostics.live_verify.inspector.no_live_controller",
            "diagnostics.live_verify.inspector.explanation_output",
            "diagnostics.live_verify.inspector.explanation_paddle",
            "diagnostics.live_verify.inspector.edit_binding",
        ]
        for key in required:
            with self.subTest(key=key):
                self.assertIn(key, en)
                self.assertIn(key, zh)
                self.assertTrue(en[key])
                self.assertTrue(zh[key])

    def test_placeholders_preserved_across_locales(self) -> None:
        en, zh = self._locales()
        for key in (
            "diagnostics.live_verify.error",
            "diagnostics.live_verify.error_gated",
            "diagnostics.live_verify.coverage",
        ):
            with self.subTest(key=key):
                self.assertIn("{pct}", en[key])
                self.assertIn("{pct}", zh[key])
        self.assertIn("{x}", en["diagnostics.live_verify.stick.axes"])
        self.assertIn("{y}", zh["diagnostics.live_verify.stick.axes"])
        self.assertIn("{slot}", en["diagnostics.live_verify.inspector.paddle_identity"])
        self.assertIn("{slot}", zh["diagnostics.live_verify.inspector.paddle_identity"])
        self.assertIn("{value}", en["diagnostics.live_verify.inspector.trigger_value"])
        self.assertIn("{value}", zh["diagnostics.live_verify.inspector.trigger_value"])
        for token in ("{x}", "{y}", "{mag}"):
            self.assertIn(token, en["diagnostics.live_verify.inspector.stick_value"])
            self.assertIn(token, zh["diagnostics.live_verify.inspector.stick_value"])

    def test_trust_body_keeps_honest_reported_as_sent_wording(self) -> None:
        en, _zh = self._locales()
        self.assertIn("reported as sent", en["diagnostics.trust.body"])

    def test_face_diagram_note_names_xinput_output_boundary(self) -> None:
        en, zh = self._locales()
        self.assertIn("XInput output", en["diagnostics.live_verify.face_diagram.note"])
        self.assertIn("physical control", en["diagnostics.live_verify.face_diagram.note"])
        self.assertIn("XInput", zh["diagnostics.live_verify.face_diagram.note"])
        self.assertIn(
            "source labels",
            en["diagnostics.live_verify.face_diagram.source_note"],
        )
        self.assertIn(
            "不会实时亮起",
            zh["diagnostics.live_verify.face_diagram.source_note"],
        )
        self.assertIn(
            "Paddles aren't readable live",
            en["diagnostics.live_verify.back_diagram.note"],
        )
        self.assertIn(
            "unbound paddle press is invisible",
            en["diagnostics.live_verify.back_diagram.note"],
        )
        self.assertIn("XInput output", en["diagnostics.live_verify.top_diagram.note"])
        self.assertIn("source labels", en["diagnostics.live_verify.top_diagram.note"])
        self.assertIn("不会实时亮起", zh["diagnostics.live_verify.top_diagram.note"])
        self.assertIn(
            "can't read paddle bindings back",
            en["diagnostics.live_verify.binding_guide.framing"],
        )
        self.assertIn(
            "steps below",
            en["diagnostics.live_verify.binding_guide.framing"],
        )
        self.assertNotIn(
            "can't read or change",
            en["diagnostics.live_verify.binding_guide.framing"],
        )
        self.assertIn(
            "Mode + [LK / RK / LM / RM / M1 / M2 / M3 / M4]",
            en["diagnostics.live_verify.binding_guide.assign"],
        )
        self.assertIn(
            "START + D-Pad Up / Left / Down / Right",
            en["diagnostics.live_verify.binding_guide.profiles"],
        )
        self.assertIn(
            "无法回读背键绑定",
            zh["diagnostics.live_verify.binding_guide.framing"],
        )
        self.assertIn(
            "下面步骤",
            zh["diagnostics.live_verify.binding_guide.framing"],
        )
        self.assertNotIn(
            "无法读取或更改",
            zh["diagnostics.live_verify.binding_guide.framing"],
        )

    def test_stale_warning_keys_match_pinned_constants(self) -> None:
        en, _zh = self._locales()
        self.assertEqual(
            en["diagnostics.stale_warning.headline"],
            diagnostics.STALE_WARNING_HEADLINE,
        )
        self.assertEqual(
            en["diagnostics.stale_warning.helper"],
            diagnostics.STALE_WARNING_HELPER,
        )

    def test_zh_values_are_real_hanzi(self) -> None:
        _en, zh = self._locales()
        for key in (
            "nav.live_verify",
            "diagnostics.live_verify.title",
            "diagnostics.live_verify.deadzone.title",
        ):
            with self.subTest(key=key):
                self.assertTrue(
                    any("一" <= ch <= "鿿" for ch in zh[key])
                )

    def test_en_live_verify_strings_avoid_unrenderable_glyphs(self) -> None:
        # Item H: the English Inter font has no glyph for U+2014 (em-dash),
        # U+2026 (ellipsis), or U+2713 (check mark) — they render as "?". Keep
        # the live_verify copy free of them so no "?" artifacts surface (the
        # Open Live Verify link uses an ASCII "->" arrow for the same reason).
        en, _zh = self._locales()
        unrenderable = ("—", "…", "✓")
        offenders = {
            key: value
            for key, value in en.items()
            if key.startswith("diagnostics.live_verify.")
            and any(ch in value for ch in unrenderable)
        }
        self.assertEqual(offenders, {})

    def test_header_idle_literal_avoids_unrenderable_glyphs(self) -> None:
        # The header avg-error idle readout (N2) is a CODE literal, not i18n, so
        # the test above can't see it. The English Inter font renders U+2014 /
        # U+2026 / U+2713 as "?", so it must use ASCII (the "--%" convention) and
        # not the em-dash the spec sketched with.
        for ch in ("—", "…", "✓"):
            self.assertNotIn(ch, live_verify._HEADER_PCT_IDLE)


class LiveVerifyPlayerSelectorTests(unittest.TestCase):
    """The player-slot override row: builds, shows the active 'Player N', and
    forwards Auto / Player 1-4 picks to the poll service (which owns the slot
    logic). Pairs with tests/test_xinput_poll_service.py, which proves the
    service-side multi-slot selection itself."""

    def setUp(self) -> None:
        i18n._loaded.clear()
        i18n._reverse_en.clear()
        i18n.set_locale("en")

    def _build(self, fake) -> None:
        shell = make_shell(settings_service=MagicMock())
        shell._xinput_poll_service = fake
        with dpg.window():
            with dpg.child_window(tag="content_region"):
                pass
        live_verify.build(shell, "content_region")
        return shell

    def test_row_builds_with_combo_and_auto_player_items(self) -> None:
        dpg.create_context()
        try:
            self._build(_FakeXInputService(_live_snap(slot=1)))
            self.assertTrue(dpg.does_item_exist(live_verify.PLAYER_SELECT_COMBO_TAG))
            self.assertTrue(dpg.does_item_exist(live_verify.PLAYER_ACTIVE_TAG))
            items = dpg.get_item_configuration(
                live_verify.PLAYER_SELECT_COMBO_TAG
            )["items"]
            self.assertEqual(
                list(items),
                ["Auto", "Player 1", "Player 2", "Player 3", "Player 4"],
            )
        finally:
            dpg.destroy_context()

    def test_active_readout_shows_player_for_connected_slot(self) -> None:
        dpg.create_context()
        try:
            self._build(_FakeXInputService(_live_snap(slot=2)))
            # 1-based: snapshot slot 2 -> "Player 3".
            self.assertEqual(
                dpg.get_value(live_verify.PLAYER_ACTIVE_TAG), "Active: Player 3"
            )
        finally:
            dpg.destroy_context()

    def test_active_readout_reads_no_controller_when_disconnected(self) -> None:
        dpg.create_context()
        try:
            self._build(_FakeXInputService(XInputSnapshot.disconnected()))
            self.assertEqual(
                dpg.get_value(live_verify.PLAYER_ACTIVE_TAG),
                "Active: No controller",
            )
        finally:
            dpg.destroy_context()

    def test_override_forwards_player_pick_to_service(self) -> None:
        fake = _FakeXInputService(_live_snap(slot=0))
        live_verify._on_player_select(
            SimpleNamespace(xinput_poll_service=fake), "Player 3"
        )
        self.assertEqual(fake.selection_mode, "manual")
        self.assertEqual(fake.active_slot, 2)  # Player 3 -> zero-based slot 2
        self.assertEqual(fake.selected, [2])

    def test_override_auto_resumes_auto_selection(self) -> None:
        fake = _FakeXInputService(_live_snap(slot=0))
        fake.select_slot(1)  # start pinned
        live_verify._on_player_select(
            SimpleNamespace(xinput_poll_service=fake), "Auto"
        )
        self.assertEqual(fake.selection_mode, "auto")
        self.assertIsNone(fake.active_slot)

    def test_combo_default_reflects_manual_pin_then_auto(self) -> None:
        fake = _FakeXInputService(_live_snap(slot=2))
        fake.select_slot(2)
        self.assertEqual(live_verify._player_combo_default(fake), "Player 3")
        fake.select_auto()
        self.assertEqual(live_verify._player_combo_default(fake), "Auto")


class PollServiceConstructionTests(unittest.TestCase):
    """Item K: the lazy poll-service property is the sole construction site and
    memoizes, so the XInput DLL loads once and one worker is reused per run."""

    def test_poll_service_constructed_once_per_run(self) -> None:
        shell = _make_write_shell(settings_service=MagicMock())
        shell._xinput_poll_service = None
        count = {"n": 0}

        def _factory(*_a, **_k):
            count["n"] += 1
            return _FakeXInputService(XInputSnapshot.unavailable())

        with patch(
            "zd_app.ui.app_shell.XInputPollService", side_effect=_factory
        ):
            first = shell.xinput_poll_service
            again = shell.xinput_poll_service
            third = shell.xinput_poll_service
        self.assertIs(first, again)
        self.assertIs(again, third)
        self.assertEqual(count["n"], 1)  # constructed exactly once


class LiveVerifyInspectorWrapTests(unittest.TestCase):
    """The Inspector prose wrap must track the rail-aware panel width.

    The panel narrows from 400 (windowed) to 360 (rail/wide), but its wrap
    was a fixed 360 — exceeding the wide panel's ~328px inner width, so the
    explanation clipped mid-sentence ("A mapped paddle can look identical to
    th..." — 2026-07-06 visual review, 12_live_verify_front_maximized.png).
    Static width math: wrap = panel width - headroom, so each state's wrap
    stays inside its own card padding by construction."""

    def _shell(self, *, wide: bool):
        shell = make_shell(settings_service=MagicMock())
        shell._viewport_client_width = (lambda: 2560) if wide else (lambda: 1480)
        return shell

    def test_windowed_wrap_matches_previous_tuning(self) -> None:
        # 400-wide panel: wrap must stay the previously shipped 360 (no
        # windowed rendering change).
        shell = self._shell(wide=False)
        self.assertEqual(live_verify._inspector_wrap(shell), 360)

    def test_wide_wrap_fits_the_narrowed_panel(self) -> None:
        shell = self._shell(wide=True)
        wrap = live_verify._inspector_wrap(shell)
        panel = live_verify._workspace_inspector_width(shell)
        self.assertEqual(panel, live_verify._WORKSPACE_INSPECTOR_W_WIDE)
        self.assertEqual(wrap, panel - live_verify._INSPECTOR_WRAP_HEADROOM)
        # The wrap must fit inside the card's inner width (~32px WindowPadding).
        self.assertLessEqual(wrap, panel - 32)

    def test_wrap_tracks_panel_width_in_both_states(self) -> None:
        for wide in (False, True):
            with self.subTest(wide=wide):
                shell = self._shell(wide=wide)
                self.assertEqual(
                    live_verify._inspector_wrap(shell),
                    live_verify._workspace_inspector_width(shell)
                    - live_verify._INSPECTOR_WRAP_HEADROOM,
                )


if __name__ == "__main__":
    unittest.main()
