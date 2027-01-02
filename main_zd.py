"""Entry point for the ZD Ultimate Legend MVP control center.

Default boot is stock mode: no dual-mode auto-trigger.

Architectural note (2026-04-30): v1's StandaloneTriggerService activates
VID_20BC dual-mode at boot, which hides the standard MI_02 HID interface
from PnP enumeration. SettingsService writes settings through MI_02, so it
cannot function while dual-mode is active.

Operator workflow is settings-first and stock-mode based: open wrapper,
adjust firmware-persisted settings, close wrapper, then play. Polling rate
and other settings remain applied after the wrapper exits, so production
boot keeps MI_02 visible and SettingsService functional.

The VMware Workstation USB-redirect warning is preserved because VMware can
still intercept USB device traffic regardless of which service drives the
controller.
"""

from __future__ import annotations

import logging
import os
import sys
import threading


sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from zd_app.i18n import set_locale, t
from zd_app.services import crash_reporter
from zd_app.services.device_service import DeviceService
from zd_app.services.diagnostics_service import DiagnosticsService
from zd_app.services.logging_setup import (
    LOG_FORMAT,
    apply_logging_verbosity,
    begin_startup_logging,
    shutdown_file_logging,
)
from zd_app.services.settings_service import SettingsService, SetPollingRateOutcome
from zd_app.services.diagnostic_bundle import DiagnosticBundleService
from zd_app.services.single_copy import SingleCopy, say_it_does_not_answer
from zd_app.services.module_passport import ModulePassportService
from zd_app.services.wear_ledger import WearLedgerService
from zd_app.storage.settings_store import (
    SettingsStore,
    _default_user_data_dir,
    initialize_user_data_dir,
    saved_language,
)
from zd_app.storage.wrapper_profile_store import WrapperProfileStore
from zd_app.ui.app_shell import AppShell, threaded_hid_executor


logger = logging.getLogger(__name__)


def _warn_if_vmware_usb_redirect_active() -> None:
    """Pre-warn the operator if VMware Workstation may intercept USB."""
    from zd_app.services.host_environment import warn_if_vmware_usb_redirect_active

    warn_if_vmware_usb_redirect_active()


def _settings_service_watchdog(
    shell: AppShell,
    settings_service: SettingsService,
    stop_event: threading.Event,
    *,
    retry_interval: float = 2.0,
) -> None:
    """Retry SettingsService.start() until a controller appears."""

    # Before it connects to anything.
    shell.show_our_controller_to(settings_service)
    while not stop_event.wait(retry_interval):
        if shell.settings_service is not None:
            continue
        outcome = settings_service.start()
        if outcome == SetPollingRateOutcome.OK:
            logger.info("SettingsService now available; controller connected")
            shell.attach_settings_service(settings_service)


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format=LOG_FORMAT,
    )
    # Before anything reads or writes the data folder or the controller.
    single_copy = SingleCopy(_default_user_data_dir())
    try:
        claim = single_copy.claim()
        if claim == "ours":
            return _run(single_copy)
        logger.info("LegendCTL is already running: %s", claim)
        if claim != "shown":
            # Only a look at the language: the folder is the other copy's.
            set_locale(saved_language(_default_user_data_dir() / "settings.json"))
            say_it_does_not_answer(t(f"single_copy.{claim}"), t("app.window_title"))
        return 0
    finally:
        single_copy.close()


def _run(single_copy: SingleCopy) -> int:
    # Buffer early startup records in memory until settings_store.load()
    # tells us whether file logging is enabled (Off/Quiet/Normal/Verbose).
    # When Off, logs/ is never created and nothing is written to zd_wrapper.log.
    settings_service: SettingsService | None = None
    try:
        begin_startup_logging()
        # Install crash handlers BEFORE any further startup work — DPG init,
        # SettingsService start, and thread spawns can all surface the kinds of
        # failures the reporter exists to capture.
        user_data_dir = initialize_user_data_dir()
        crash_reporter.install_crash_handlers(user_data_dir)

        settings_store = SettingsStore()
        settings = settings_store.load()  # Load the on-disk settings (empty AppSettings if first run).
        apply_logging_verbosity(settings.logging_verbosity, user_data_dir=user_data_dir)

        settings_service = SettingsService()
        settings_start = settings_service.start()
        settings_service_for_ui = settings_service
        if settings_start != SetPollingRateOutcome.OK:
            logger.warning(
                "SettingsService failed to start: %s; settings UI will be limited",
                settings_start.value,
            )
            settings_service_for_ui = None

        _warn_if_vmware_usb_redirect_active()

        logger.info(
            "Starting AppShell in stock mode; VID_20BC dual-mode trigger is not auto-run."
        )

        wear_ledger_service = WearLedgerService(base_dir=user_data_dir / "wear_ledger")
        module_passport_service = ModulePassportService(
            base_dir=user_data_dir / "module_passport",
            wear_ledger=wear_ledger_service,
        )
        diagnostic_bundle_service = DiagnosticBundleService(
            base_dir=user_data_dir / "diagnostic_bundles",
            module_passport_service=module_passport_service,
            wear_ledger=wear_ledger_service,
            app_data_dir=user_data_dir,
        )

        app = AppShell(
            device_service=DeviceService(),
            diagnostics_service=DiagnosticsService(),
            settings_store=settings_store,
            settings_service=settings_service_for_ui,
            wrapper_profile_store=WrapperProfileStore(),
            wear_ledger_service=wear_ledger_service,
            module_passport_service=module_passport_service,
            diagnostic_bundle_service=diagnostic_bundle_service,
            # Production runs the long HID flows (footer Read, profile apply,
            # RP restore) on a worker thread so the render loop keeps
            # animating; tests construct AppShell without an executor and get
            # the synchronous inline behavior.
            hid_executor=threaded_hid_executor,
            show_if_asked=single_copy.show_if_asked,
        )
        stop_event = threading.Event()
        watchdog = None
        if settings_service_for_ui is None:
            watchdog = threading.Thread(
                target=_settings_service_watchdog,
                args=(app, settings_service, stop_event),
                daemon=True,
            )
            watchdog.start()
        try:
            app.run()
            return 0
        finally:
            stop_event.set()
            if watchdog is not None:
                watchdog.join(timeout=3.0)
    finally:
        if settings_service is not None:
            settings_service.stop()
        shutdown_file_logging()


if __name__ == "__main__":
    sys.exit(main())
