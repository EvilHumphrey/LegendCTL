"""Shared application models for the ZD Ultimate Legend MVP."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

from zd_app import i18n


ConnectionState = Literal[
    "no_device",
    "connecting",
    "connected",
    "unsupported_firmware",
    "wrong_mode",
    "device_error",
]

DataFreshness = Literal[
    "never_read",
    "fresh",
    "stale",
]

SyncStatus = Literal[
    "Disconnected",
    "Connected",
    "Ready",
    "Read Failed",
    "Apply Failed",
    "Apply Unclear",
]

SummaryFieldSource = Literal["unknown", "xinput", "official_app_ui", "protocol"]

# Capability tier of the connected controller. ``zd_ultimate_legend`` is the only
# hardware whose HID settings/write protocol is verified (the allowlist lives in
# ``device_service``); ``generic_xinput`` is any other connected XInput pad — the
# read-only live tester (sticks / circularity / buttons / triggers) is pure XInput
# and works for it, but no HID write/settings burst may be attempted on it;
# ``none`` is no controller detected.
DeviceClass = Literal["zd_ultimate_legend", "generic_xinput", "none"]

# Capability map: device class -> what the UI may offer. The WRITE half is
# allowlisted to the verified ZD Ultimate Legend (the load-bearing honesty seam —
# never claim or attempt settings support on an untested controller); the
# read-only XInput live tester is model-agnostic, so any connected pad gets it.
# ``DeviceState.write_supported`` / ``live_verify_supported`` read these sets, so
# this dict is the single source of truth for both gating and labeling.
_WRITE_SUPPORTED_DEVICE_CLASSES: frozenset[str] = frozenset({"zd_ultimate_legend"})
_LIVE_VERIFY_DEVICE_CLASSES: frozenset[str] = frozenset(
    {"zd_ultimate_legend", "generic_xinput"}
)

def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class WrapperProfile:
    """Named snapshot of wrapper-controlled controller settings."""

    name: str
    snapshot: Any
    description: str = ""
    created_at: str = field(default_factory=utc_now_iso)
    last_modified_at: str = field(default_factory=utc_now_iso)
    # False for a file that doesn't say it was saved with today's button names.
    current_button_names: bool = True

    @property
    def maybe_renamed_paddles(self) -> tuple[str, ...]:
        """Extra buttons that may do something else than when this was saved."""

        from zd_app.storage.snapshot_codec import paddles_with_changed_names

        return () if self.current_button_names else paddles_with_changed_names(self.snapshot)

    def to_dict(self) -> dict[str, Any]:
        from zd_app.storage.snapshot_codec import (
            BUTTON_NAMES_VERSION,
            paddles_with_changed_names,
            snapshot_to_dict,
        )

        payload = {
            "schema_version": 1,
            "name": self.name,
            "description": self.description,
            "created_at": self.created_at,
            "last_modified_at": self.last_modified_at,
            "snapshot": snapshot_to_dict(self.snapshot),
        }
        # Only where it matters: older versions call it an unknown field.
        if self.current_button_names and paddles_with_changed_names(self.snapshot):
            payload["button_names"] = BUTTON_NAMES_VERSION
        return payload

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "WrapperProfile":
        from zd_app.storage.snapshot_codec import has_current_button_names, snapshot_from_dict

        # A non-object root is a ValueError too. A tampered file whose root is a
        # list reaches .get() and raises AttributeError, which neither
        # WrapperProfileStore.load nor list_profiles catches, so one bad file
        # would stop the whole profile list instead of being skipped.
        try:
            if payload.get("schema_version") != 1:
                raise ValueError(
                    f"Unsupported wrapper-profile schema_version: {payload.get('schema_version')!r}"
                )
            return cls(
                name=payload["name"],
                description=payload.get("description", ""),
                created_at=payload["created_at"],
                last_modified_at=payload["last_modified_at"],
                snapshot=snapshot_from_dict(payload["snapshot"]),
                current_button_names=has_current_button_names(payload),
            )
        except (KeyError, TypeError, AttributeError) as exc:
            raise ValueError(f"Invalid wrapper-profile payload: {exc}") from exc


@dataclass
class DeviceState:
    product_name: str = "ZD Ultimate Legend"
    # Capability tier of the connected controller, set by
    # ``DeviceService.refresh_state``. Defaults to ``zd_ultimate_legend`` so a
    # freshly-constructed state (before detection runs, and in tests/headless
    # paths) behaves exactly as it did before the any-XInput widening — the HID
    # transport is itself ZD-scoped, so this default never enables a write to
    # other hardware. ``refresh_state`` downgrades it to ``generic_xinput`` /
    # ``none`` the moment a non-ZD / absent controller is seen.
    device_class: DeviceClass = "zd_ultimate_legend"
    stable_identifier: str = "unknown"
    connection_mode: str = "Unknown"
    firmware_version: str = "Unknown"
    battery_level: str = "Unknown"
    sleep_setting: str = "Unknown"
    active_onboard_profile: int = 1
    # True only while a genuine protocol profile switch (0xd0 0x0f readback) is
    # still valid for the CURRENTLY-connected session. Set by
    # ``record_protocol_active_profile``; cleared the moment the controller
    # disconnects (or the identity changes) because a disconnect ends the
    # readback's validity — the user can change the onboard profile on the
    # controller itself (START+D-Pad) while unplugged, and that switch is
    # invisible to us. The trust matrix's "Verified from device" profile chip
    # requires this flag, so a retained ``protocol`` source can never re-green
    # to verified on a same-unit reconnect without a fresh protocol readback.
    active_profile_protocol_verified_this_connection: bool = False
    sync_status: SyncStatus = "Disconnected"
    connection_state: ConnectionState = "no_device"
    data_freshness: DataFreshness = "never_read"
    summary_sources: dict[str, SummaryFieldSource] = field(
        default_factory=lambda: {
            "battery": "unknown",
            "firmware": "unknown",
            "active_profile": "unknown",
            "sleep": "unknown",
        }
    )
    xinput_slot: int | None = None
    # When the settings were last read on this connection.
    last_read_time: str | None = None
    last_apply_time: str | None = None
    # How the write at ``last_apply_time`` went, for reports: "worked" only if the
    # controller read all of it back. ``data_freshness`` is only about reads.
    # "unknown" if something went wrong while sending.
    last_write_result: Literal["worked", "unconfirmed", "unknown", "failed"] | None = None
    # The back buttons in that write. None if it had none.
    settings_read_failed: bool = False

    @property
    def write_supported(self) -> bool:
        """True when the connected controller is an allowlisted ZD Ultimate
        Legend — the only hardware whose HID settings/write protocol is verified.

        This is the gate the write surfaces (settings apply, deadzone, profiles,
        restore points) consult: a ``generic_xinput`` pad or ``none`` returns
        False, so no HID write is attempted and the surfaces label themselves
        ``unverified on this device``. Reads from the capability map so the
        policy lives in one place.
        """

        return self.device_class in _WRITE_SUPPORTED_DEVICE_CLASSES

    @property
    def live_verify_supported(self) -> bool:
        """True when a controller the read-only live tester can read is present.

        The live tester (per-stick axes + circularity, live buttons/triggers) is
        pure XInput and model-agnostic, so ANY connected XInput pad qualifies —
        not just the ZD. ``none`` (no controller) returns False.
        """

        return self.device_class in _LIVE_VERIFY_DEVICE_CLASSES


@dataclass
class AppSettings:
    language: str = "en"
    colors: str = "system"  # Or "light" or "dark".
    logging_verbosity: str = "Normal"
    diagnostics_bundle_dir: str = "zd_data/diagnostics"
    last_reviewed_crash_timestamp: str | None = None
    first_run_acknowledged: bool = False

    def to_dict(self) -> dict:
        return {
            "language": self.language,
            "colors": self.colors,
            "logging_verbosity": self.logging_verbosity,
            "diagnostics_bundle_dir": self.diagnostics_bundle_dir,
            "last_reviewed_crash_timestamp": self.last_reviewed_crash_timestamp,
            "first_run_acknowledged": self.first_run_acknowledged,
        }

    @classmethod
    def from_dict(cls, payload: dict) -> "AppSettings":
        # Keys of older versions, such as ``vendor_path``, ``auto_read_on_connect``
        # and ``developer_panels_visible``, are ignored and not written again.
        # ``last_reviewed_crash_timestamp`` defaults to None for forward-compat
        # with settings.json files written before the crash-review feature landed.
        # ``first_run_acknowledged`` defaults to False for forward-compat with
        # settings.json files written before the first-run acknowledgment gate
        # landed — an existing install with no flag is treated as not-yet
        # acknowledged and sees the gate once on its next launch.
        last_reviewed = payload.get("last_reviewed_crash_timestamp")
        colors = payload.get("colors")
        return cls(
            language=_normalize_language_code(payload.get("language", "en")),
            colors=colors if colors in ("light", "dark") else "system",
            logging_verbosity=_normalize_logging_verbosity(
                payload.get("logging_verbosity", "Normal")
            ),
            diagnostics_bundle_dir=payload.get("diagnostics_bundle_dir", "zd_data/diagnostics"),
            last_reviewed_crash_timestamp=last_reviewed if isinstance(last_reviewed, str) else None,
            first_run_acknowledged=bool(payload.get("first_run_acknowledged", False)),
        )


VALID_LOGGING_VERBOSITIES: tuple[str, ...] = ("Off", "Quiet", "Normal", "Verbose")


def _normalize_logging_verbosity(value: object) -> str:
    if isinstance(value, str) and value in VALID_LOGGING_VERBOSITIES:
        return value
    return "Normal"


def _normalize_language_code(value: str | None) -> str:
    if not isinstance(value, str):
        return "en"
    if value in i18n.SUPPORTED_LOCALES:
        return value
    return {
        "": "en",
        "English": "en",
        "Simplified Chinese": "zh-CN",
        "Chinese (Simplified)": "zh-CN",
        "简体中文": "zh-CN",
        "zh": "zh-CN",
        "Korean": "ko",
        "한국어": "ko",
        "ko-KR": "ko",
    }.get(value, "en")
