from __future__ import annotations

import unittest
from dataclasses import replace
from typing import get_args
from unittest.mock import MagicMock

import dearpygui.dearpygui as dpg

from zd_app.i18n import set_locale, t
from zd_app.models import AppSettings, DeviceState, SyncStatus
from zd_app.services.device_service import DeviceService
from zd_app.services.settings_service import empty_controller_snapshot
from zd_app.ui.app_shell import AppShell
from zd_app.ui.pages import frame
from zd_app.ui.screens import diagnostics
from zd_app.ui.themes import COLORS


class AppShellCopyTests(unittest.TestCase):
    def make_shell(self) -> AppShell:
        settings_store = MagicMock()
        settings_store.load.return_value = AppSettings()
        device_service = MagicMock()
        device_service.state = DeviceState()
        device_service.recent_events.return_value = []
        device_service.summary_source_summary.return_value = "Not verified"
        diagnostics_service = MagicMock()
        shell = AppShell(
            device_service=device_service,
            diagnostics_service=diagnostics_service,
            settings_store=settings_store,
        )
        shell.rebuild_current_screen = lambda: None
        return shell

    def test_the_profile_in_use_waits_for_the_controller_to_say_it(self) -> None:
        shell = self.make_shell()
        service = shell.device_service = DeviceService(clock=lambda: 0.0)
        plain = ["Profile 1", "Profile 2", "Profile 3", "Profile 4"]
        service.state.active_onboard_profile = 2
        service.state.connection_state = "connected"
        self.assertEqual(frame.profile_names(shell), plain)

        service.record_protocol_active_profile(2)
        self.assertEqual(
            frame.profile_names(shell),
            ["Profile 1", "Profile 2 (in use)", "Profile 3", "Profile 4"],
        )
        # It may be another one by the time it's back.
        service.state.connection_state = "no_device"
        self.assertEqual(frame.profile_names(shell), plain)

    def test_bundle_device_identity_preserves_firmware_source_token(self) -> None:
        shell = self.make_shell()
        shell.device_service.state = DeviceState(firmware_version="1.24")
        shell.device_service.state.summary_sources["firmware"] = "official_app_ui"

        # From an earlier connection, so it isn't known to be this controller's.
        identity = shell._bundle_device_identity()
        self.assertEqual(identity["firmware_version"], "1.24 (last read)")
        self.assertEqual(identity["firmware_source"], "official_app_ui")

        shell.device_service.state.connection_state = "connected"
        shell.device_service._mark_summary_field_refreshed_this_connection("firmware")
        identity = shell._bundle_device_identity()
        self.assertEqual(identity["firmware_version"], "1.24")

        shell.device_service.state.firmware_version = ""
        self.assertIsNone(shell._bundle_device_identity()["firmware_source"])

    def test_connection_state_shows_in_each_language(self) -> None:
        shell = self.make_shell()
        state = shell.device_service.state
        state.connection_state = "connected"
        self.addCleanup(set_locale, "en")
        self._build_frame(shell)
        for locale in ("zh-CN", "ko"):
            set_locale(locale)
            said = []
            for state.sync_status in get_args(SyncStatus):
                shell.refresh_shell()
                said.append(dpg.get_value("connection_text"))
            with self.subTest(locale=locale):
                self.assertEqual(said[1], t("status.state.connected"))
                self.assertEqual(len(set(said)), len(said))
                self.assertFalse(set(get_args(SyncStatus)) & set(said))

    def test_connection_dot_color_changes_with_state(self) -> None:
        shell = self.make_shell()
        state = shell.device_service.state
        self._build_frame(shell)

        for connection, status, role in (
            ("no_device", "Connected", "text.muted"),
            ("connected", "Connected", "success"),
            ("connected", "Apply Unclear", "warning"),
        ):
            with self.subTest(connection=connection, status=status):
                state.connection_state, state.sync_status = connection, status
                shell.refresh_shell()
                color = dpg.get_item_configuration("connection_dot")["color"]
                self.assertEqual(
                    tuple(round(channel * 255) for channel in color), COLORS[role]
                )

    def test_the_line_next_to_apply_follows_the_language(self) -> None:
        shell = self.make_shell()
        shell.device_service.last_apply_result = None
        shell._take_read(replace(empty_controller_snapshot(), step_size=30), "unknown")
        self.addCleanup(set_locale, "en")
        self._build_frame(shell)

        said = []
        for locale in ("en", "zh-CN", "ko"):
            set_locale(locale)
            shell.refresh_shell()
            said.append(dpg.get_value(frame.NOTE_TAG))
            self.assertEqual(said[-1], t("bar.as_read", number=1))
        self.assertEqual(said[0], "These are the settings read from Profile 1.")
        self.assertEqual(len(set(said)), 3)

    def _build_frame(self, shell) -> None:
        """The menu and the Apply bar, without a page."""

        dpg.create_context()
        self.addCleanup(dpg.destroy_context)
        shell._dpg_context_ready = True
        with dpg.window():
            frame.build_menu(shell)
            frame.build_bar(shell)

    def test_diagnostics_connection_details_do_not_boot_with_default_config_1(self) -> None:
        shell = self.make_shell()
        shell.current_screen = "Diagnostics"

        dpg.create_context()
        try:
            with dpg.window():
                with dpg.child_window(tag="content_region"):
                    pass
            diagnostics.build(shell, "content_region")
            shell.refresh_current_screen()
            details = dpg.get_value("diag_connection_details")
            self.assertIn("On-device profile: Not verified", details)
            self.assertIn("Controller Summary Source: Not verified", details)
            self.assertNotIn("Active Profile: 1", details)
        finally:
            dpg.destroy_context()


if __name__ == "__main__":
    unittest.main()
