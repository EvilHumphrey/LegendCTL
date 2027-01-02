"""Settings protocol service for ZD Gaming Zone 1.2.7 feature reads/writes.

This service targets the stock ``VID_413D&PID_2104`` MI_02 vendor-defined
HID interface. Polling-rate writes do not require ``VID_20BC`` enumeration and
do not run a background keepalive loop.

Protocol source: the documented v1.2.7 vendor HID protocol.
"""

from __future__ import annotations

import ctypes as c
import logging
import threading
import time
from ctypes import wintypes as w
from dataclasses import dataclass, field, replace
from enum import Enum
from functools import partial
from typing import Any, Callable, Optional, TypeVar

from zd_app.system_dll import load_system_dll


logger = logging.getLogger(__name__)

_R = TypeVar("_R")


# ---------------------------------------------------------------------------
# VID/PID + interface constants
# ---------------------------------------------------------------------------

PUBLIC_VENDOR_ID = 0x413D
PUBLIC_PRODUCT_ID = 0x2104

# Standard HID device-interface GUID.
MI02_DEVICE_INTERFACE_GUID = "{4d1e55b2-f16f-11cf-88cb-001111000030}"


# ---------------------------------------------------------------------------
# HID feature-report protocol constants
# ---------------------------------------------------------------------------

HID_FEATURE_REPORT_SIZE = 65
HID_REPORT_ID = 0x00
MAGIC_WRITE_PREFIX = bytes.fromhex("1055aa51")
MAGIC_READ_QUERY_PREFIX = bytes.fromhex("1055aa50")
MAGIC_READ_RESPONSE_PREFIX = bytes.fromhex("3055aad0")
MAGIC_WRITE_ACK_PREFIX = bytes.fromhex("3055aad1")
READ_RESPONSE_TIMEOUT_MS = 1000
# Floor applied by _default_read_file when the caller-supplied timeout is
# missing or non-positive. Picked to be slow enough for legit reads
# (typically 10-100ms in normal operation) but fast enough that a wedged
# HID handle doesn't visibly delay startup beyond ~1.5 seconds. See
# refresh_from_controller's startup-hang regression for why this exists.
READ_FILE_TIMEOUT_MS_DEFAULT = 1500
# After a synchronous ReadFile reaches its caller-side deadline, allow this
# bounded grace period for CancelIoEx to let the worker return before treating
# its handle as unsafe to reuse.
READ_FILE_CANCEL_JOIN_TIMEOUT_MS = 250
# Deadline for one synchronous WriteFile. A healthy interrupt-OUT report completes
# in milliseconds; a controller that stops draining its settings endpoint leaves
# WriteFile blocked until the device is unplugged (observed for up to 693 s).
WRITE_FILE_TIMEOUT_MS = 2000
WRITE_FILE_CANCEL_JOIN_TIMEOUT_MS = 250
# stop() is allowed to wait only this long for the currently registered reader
# before it nulls and closes cached handles as the final shutdown escape hatch.
STOP_READER_REAP_TIMEOUT_S = 0.5
READ_STALE_RESPONSE_MAX_DISCARDS = 64
WRITE_RETRY_DELAY_S = 0.05
# Leave this long between two settings. The controller can ignore a write that
# follows another too closely: WriteFile returns OK but a later read shows the
# old value. Bench runs on one unit (firmware 1.24, 2026-12-30) saw that with
# gaps up to 0.12 s and not from 0.14 s up; the rest is margin for other units.
# _write_payload_with_retry enforces it for every setting this service sends.
WRITE_QUIET_S = 0.2
ERROR_DEVICE_NOT_CONNECTED = 1167
# Reported by _default_write_file when a write outlives WRITE_FILE_TIMEOUT_MS.
ERROR_WRITE_TIMEOUT = 1460
# Errors that end the admitted controller session: no retry, and no later field of
# the same burst may run. A timed-out write belongs here because its outcome is
# unknown (the report may or may not have reached the device), so replaying it or
# continuing the burst would build on state nobody has observed.
DISCONNECT_WIN32_ERRORS = {
    6,
    433,
    ERROR_DEVICE_NOT_CONNECTED,
    1168,
    ERROR_WRITE_TIMEOUT,
}
SHORT_WRITE_ERROR_CODE = 299
# The controller keeps four complete sets of settings, the profiles the ZD app shows.
# Every message names one of them in the byte after its category, counted from 0.
CONTROLLER_PROFILES = 4
# Asks for the firmware version and which profile is in use. Writing it makes the
# controller use the profile named in the message.
CATEGORY_INFO = 0x01
INFO_READ_ATTEMPTS = 2
QUICK_INFO_TIMEOUT_MS = 250
PROFILE_SWITCH_READ_ATTEMPTS = 3
# How long an answer that didn't come in time may still turn up.
INFO_ANSWER_MAY_COME_S = 30.0
CATEGORY_POLLING_RATE = 0x11
POLLING_RATE_SUBCOMMAND = 0x00
# The controller stores two more bytes after the USB rate, most likely its 2.4G and
# Bluetooth rates. These are their usual values; see SettingsService.set_polling_rate.
POLLING_RATE_SUFFIX = bytes.fromhex("0202")
CATEGORY_STEP_SIZE = 0x0D
STEP_SIZE_SUBCOMMAND = 0x00
STEP_SIZE_VALUE_MIN = 1
STEP_SIZE_VALUE_MAX = 255
# fw-1.24 vendor/device default; scale is 1:1 raw 1-255, confirmed 2026-05-30.
STEP_SIZE_VALUE_DEFAULT = 73
# step_size (cat 0x0d) is the field that most often silently rejects its write:
# WriteFile returns OK but the device never commits, so a later read paints the
# floor (1) onto the UI. A single un-verified write can still be rejected even
# behind the apply trailer's settle, so set_step_size_verified writes, settles,
# reads back, and re-writes on mismatch up to this many attempts before
# surfacing VERIFY_FAILED. The settle rides the injected self._sleep seam, so
# tests stub it to a no-op (no real sleep in the suite).
STEP_SIZE_VERIFY_ATTEMPTS = 3
STEP_SIZE_VERIFY_SETTLE_S = WRITE_QUIET_S
CATEGORY_BUTTON_BINDING = 0x02
BUTTON_BINDING_SUBCOMMAND = 0x00
# The 16 sequential per-slot button-binding reads intermittently drop or
# mis-read a single slot when they run inside the big capture / post-restore
# verify read burst -- local testing saw button_bindings report a
# false "mismatch after restore" even though every write landed (the captured
# Restore Point itself recorded only 15 of 16 slots). A steady-state probe read
# all 16 slots 5/5 passes, so it is timing/load sensitivity, not a decode bug.
# Retry a transient read a few times before giving up, mirroring the write-side
# WRITE_RETRY_DELAY_S / _write_payload_with_retry precedent. Kept small so a
# fully-unresponsive device can't balloon get_all_settings (worst case is
# BUTTON_BINDING_READ_ATTEMPTS reads per slot). The delay rides the injected
# self._sleep seam, so tests stub it to a no-op (no real sleep in the suite).
BUTTON_BINDING_READ_ATTEMPTS = 3
BUTTON_BINDING_READ_RETRY_DELAY_S = 0.02
CATEGORY_STICK_DEADZONE = 0x09
DEADZONE_SUBCOMMAND = 0x00
CATEGORY_STICK_SENSITIVITY = 0x06
# Dormant 1.2.9 8-point sensitivity category (= 0x06 | 0x80). Not wired into any
# active write path; see build_sensitivity_curve_payload_8point below.
CATEGORY_STICK_SENSITIVITY_8POINT = 0x86
SENSITIVITY_SUBCOMMAND = 0x00
SENSITIVITY_STICK_LEFT = 0x00
SENSITIVITY_STICK_RIGHT = 0x01
CATEGORY_STICK_INVERSION = 0x07
INVERSION_SUBCOMMAND = 0x00
INVERSION_STICK_LEFT = 0x00
INVERSION_STICK_RIGHT = 0x01
CATEGORY_TRIGGER_SETTINGS = 0x0A
TRIGGER_SUBCOMMAND = 0x00
TRIGGER_SELECTOR_LEFT = 0x00
TRIGGER_SELECTOR_RIGHT = 0x01
TRIGGER_RANGE_MIN_VALUE = 0
TRIGGER_RANGE_MAX_VALUE = 100
CATEGORY_VIBRATION = 0x0C
VIBRATION_SUBCOMMAND = 0x00
VIBRATION_STRENGTH_MIN = 0
VIBRATION_STRENGTH_MAX = 100
CATEGORY_MOTION = 0x0B
MOTION_SUBCOMMAND = 0x00
CATEGORY_LIGHTING = 0x10
LIGHTING_SUBCOMMAND = 0x00
# Lighting zones (cat 0x10) share the in-burst silent-reject quirk that step_size
# (cat 0x0d) does: WriteFile returns OK but the firmware never commits. It bites
# the LAST same-category zone write in a profile-apply burst hardest -- the apply
# writes HOME -> LEFT -> RIGHT back-to-back, and the 2026-06-27 hardware repro
# (fw 1.24) had RIGHT_LIGHT stay at its pre-apply on/FADE while the LEFT_LIGHT
# write just before it committed off/FLOW, converging only on a second apply
# (restore-point trail 20260627-071135 -> 071303). A single unverified
# set_zone_lighting can't tell a committed write from a silently-rejected one, so
# set_zone_lighting_verified writes, settles, reads back, and re-writes on a
# confirmed mismatch up to this many attempts -- the exact pattern
# set_step_size_verified uses. The settle rides the injected self._sleep seam, so
# tests stub it to a no-op (no real sleep in the suite).
LIGHTING_VERIFY_ATTEMPTS = 3
LIGHTING_VERIFY_SETTLE_S = WRITE_QUIET_S
CATEGORY_BACK_PADDLE_BINDING = 0x05
CATEGORY_BACK_PADDLE_MODE = 0x12  # How it starts, and whether it repeats.
BACK_PADDLE_EVENT_INDEX_TERMINATOR = 0x01
BACK_PADDLE_UNBOUND_FLAG = 0x02
BACK_PADDLE_DEFAULT_DURATION_MS = 10
BACK_PADDLE_SEQUENCE_FLAG = 0x02
PADDLE_MAX_STEPS = 32
LIGHTING_BRIGHTNESS_BYTE_MIN = 0
LIGHTING_BRIGHTNESS_BYTE_MAX = 255
DEADZONE_VALUE_MIN = 0
DEADZONE_VALUE_MAX = 100
SENSITIVITY_VALUE_MIN = 0
SENSITIVITY_VALUE_MAX = 100
SENSITIVITY_ANCHOR_COUNT = 3
SENSITIVITY_ANCHOR_COUNT_8POINT = 8
# Short read timeout used only by the 8-point capability probe. A capable
# fw-1.24 device answers the 0x86 read in ~10-100 ms; this caps the penalty on
# a non-capable (fw-1.18) device that never answers 0x86 — each get_all_settings
# pays it for one probe and its retry before falling back to the 3-point path.
# Generous enough to never false-negative a healthy capable device; see
# supports_8point_sensitivity.
SENSITIVITY_8POINT_PROBE_TIMEOUT_MS = 500


class PollingRate(Enum):
    """Confirmed USB polling-rate selector bytes from 1.2.7 captures."""

    HZ_250 = 0x01
    HZ_500 = 0x02
    HZ_1000 = 0x03
    HZ_2000 = 0x04
    HZ_4000 = 0x05
    HZ_8000 = 0x06


SUPPORTED_POLLING_RATES = frozenset(PollingRate)


POLLING_RATE_HZ: dict[PollingRate, int] = {
    PollingRate.HZ_250: 250,
    PollingRate.HZ_500: 500,
    PollingRate.HZ_1000: 1000,
    PollingRate.HZ_2000: 2000,
    PollingRate.HZ_4000: 4000,
    PollingRate.HZ_8000: 8000,
}


class TriggerMode(Enum):
    """Trigger mode selector bytes from wrapper-vendor round-trip verification."""

    LONG = 0x00
    SHORT = 0x01


class TriggerVibrationMode(Enum):
    """Confirmed trigger-vibration mode selector bytes from 1.2.7 captures."""

    NATIVE = 0x00
    STEREO_RESONANCE = 0x01
    TRIGGER_VIBRATION = 0x02


class MotionMappingTarget(Enum):
    """Where the motion gyro maps when active."""

    DISABLED = 0x00
    LEFT_JOYSTICK = 0x01
    RIGHT_JOYSTICK = 0x02


class MotionMappingMode(Enum):
    """How the motion mapping behaves when active."""

    INSTANT = 0x00
    CONTINUOUS = 0x01


class LightingZone(Enum):
    """Capture-confirmed lighting zones from the 1.2.7 Lighting tab."""

    HOME = 0x00
    LEFT_LIGHT = 0x01
    RIGHT_LIGHT = 0x02


class LightingMode(Enum):
    """Capture-confirmed per-zone lighting mode selector bytes."""

    OFF = 0x00
    ALWAYS_ON = 0x01
    BREATH = 0x02
    FADE = 0x03
    FLOW = 0x04


class ButtonSlot(Enum):
    """Confirmed button slot indices from 1.2.7 captures."""

    UP = 0x01
    RIGHT = 0x02
    DOWN = 0x03
    LEFT = 0x04
    A = 0x05
    B = 0x06
    X = 0x07
    Y = 0x08
    LB = 0x09
    RB = 0x0A
    BACK = 0x0B
    START = 0x0C
    LS = 0x0D
    RS = 0x0E
    LT = 0x0F
    RT = 0x10


class ControllerButtonTarget(Enum):
    """Controller-button target values.

    The numbers come from 1.2.7 captures. LT, RT, BACK, START, LS and RS were
    first matched to the wrong ones. ZD's web app has this table, and pressing
    extra buttons bound to 0x09, 0x0A, 0x17 and 0x18 gave LT, RT and the two
    stick clicks on a real controller (2026-12-31).
    """

    LT = 0x09
    RT = 0x0A
    UP = 0x0B
    RIGHT = 0x0C
    DOWN = 0x0D
    LEFT = 0x0E
    A = 0x0F
    B = 0x10
    X = 0x11
    Y = 0x12
    LB = 0x13
    RB = 0x14
    BACK = 0x15
    START = 0x16
    LS = 0x17
    RS = 0x18


class MacroSlot(Enum):
    """Back-paddle / macro slot indices for the supported firmware."""

    M1 = 0x00
    M2 = 0x01
    M3 = 0x02
    M4 = 0x03
    LM = 0x04
    RM = 0x05
    LK = 0x06
    RK = 0x07


SUPPORTED_BUTTON_SLOTS = frozenset(ButtonSlot)
SUPPORTED_CONTROLLER_BUTTON_TARGETS = frozenset(ControllerButtonTarget)
SUPPORTED_MACRO_SLOTS = frozenset(MacroSlot)


@dataclass(frozen=True)
class ButtonMapping:
    """What one front button does, in the three numbers the controller keeps.

    ``01 00 TT`` is one controller button, a :class:`ControllerButtonTarget`, or
    another code, like a stick direction (1 to 8). Only the first is set here. The ZD
    app also makes combos (``01``, with a second button in ``target_low``), keyboard
    keys (``02``, alone or two together) and macros (``03``).
    """

    target_kind: int = 0x01
    target_low: int = 0x00
    target_value: int = 0x10

    @classmethod
    def controller_button(cls, target: ControllerButtonTarget) -> "ButtonMapping":
        if not isinstance(target, ControllerButtonTarget):
            raise NotImplementedError(f"Unsupported controller-button target: {target!r}")
        return cls(target_kind=0x01, target_low=0x00, target_value=target.value)

    @property
    def is_plain(self) -> bool:
        """Whether it's one controller button, the only kind that's made here."""

        return (
            self.target_kind == 0x01
            and self.target_low == 0x00
            and self.target_value in {t.value for t in SUPPORTED_CONTROLLER_BUTTON_TARGETS}
        )

    @property
    def is_writable(self) -> bool:
        """Whether this app can write, and so restore, this mapping.

        The numbers are all there is to a combo or a keyboard key. (Written and read
        back on firmware 1.24, 2026-12-31.) They don't say what a macro does.
        """

        if self.is_plain:
            return True
        low, value = self.target_low, self.target_value
        if not (0 <= low <= 0xFF and 0 <= value <= 0xFF):
            return False
        if self.target_kind == 0x01:
            return bool(low and value)
        return self.target_kind == 0x02 and bool(low or value)


CAPTURED_A_TO_B_MAPPING = ButtonMapping.controller_button(ControllerButtonTarget.B)


class FrontAction(Enum):
    """What M3 and M4 do from the factory."""

    CHANGE_LIGHTS = 0x28
    SWITCH_SCREENSHOT = 0x29


@dataclass(frozen=True)
class PaddleStep:
    """One step of what an extra button does, as the controller stores it.

    ``cycle_ms`` is the time until the next step, or until it starts over.
    """

    key: int
    hold_ms: int
    cycle_ms: int
    keyboard: bool = False


@dataclass(frozen=True)
class PaddleMacro:
    """Anything but one plain controller button. It can be put back, not edited."""

    steps: tuple[PaddleStep, ...]
    # With `click` it plays only while the button is held. Without, one press plays all of
    # it, or starts repeating it until the next press. (Tried on firmware 1.24, 2027-01-01.)
    click: bool = False
    loop: bool = False


@dataclass(frozen=True)
class BackPaddleBinding:
    """What one extra button does.

    Usually a controller button, pressed for as long as the extra button is held.
    The controller also stores ``press_ms`` and ``gap_ms`` for it, but firmware 1.24
    does nothing with them outside a macro (tried on a controller, 2027-01-01).
    They're kept so that it can be put back exactly. Without a target or a macro
    it does nothing.
    """

    target: Optional[ControllerButtonTarget | FrontAction]
    press_ms: int = BACK_PADDLE_DEFAULT_DURATION_MS
    gap_ms: int = 0
    macro: Optional[PaddleMacro] = None

    @classmethod
    def from_steps(
        cls, steps: tuple[PaddleStep, ...], *, click: bool = False, loop: bool = False
    ) -> "BackPaddleBinding":
        """The one way to say what ``steps`` do, so two that do the same are equal."""

        if not steps:
            return cls(target=None)
        step = steps[0]
        if (
            len(steps) == 1
            and not (step.keyboard or click or loop)
            and step.key in PADDLE_TARGETS
            and step.cycle_ms >= step.hold_ms
        ):
            return cls(PADDLE_TARGETS[step.key], step.hold_ms, step.cycle_ms - step.hold_ms)
        return cls(target=None, macro=PaddleMacro(tuple(steps), click, loop))

    @property
    def sequence(self) -> PaddleMacro:
        """The steps that are sent for it."""

        if self.macro is not None:
            return self.macro
        if self.target is None:
            return PaddleMacro(())
        return PaddleMacro(
            (PaddleStep(self.target.value, self.press_ms, self.press_ms + self.gap_ms),)
        )


PADDLE_TARGETS: dict[int, ControllerButtonTarget | FrontAction] = {
    target.value: target for target in (*ControllerButtonTarget, *FrontAction)
}


@dataclass(frozen=True)
class SensitivityAnchor:
    """One sensitivity-curve anchor point from the captured left-stick layout."""

    x: int
    y: int


@dataclass(frozen=True)
class StickDeadzones:
    """All four stick deadzone values carried by one category-0x09 frame."""

    left_center: int
    right_center: int
    left_outer: int
    right_outer: int


@dataclass(frozen=True)
class AxisInversion:
    """Captured per-stick X/Y inversion flags."""

    x_inverted: bool
    y_inverted: bool

    def __post_init__(self) -> None:
        if type(self.x_inverted) is not bool:
            raise TypeError(f"x_inverted must be a bool, got {self.x_inverted!r}")
        if type(self.y_inverted) is not bool:
            raise TypeError(f"y_inverted must be a bool, got {self.y_inverted!r}")


@dataclass(frozen=True)
class TriggerSettings:
    """Captured per-trigger range and trigger-mode values."""

    range_min: int
    range_max: int
    mode: TriggerMode


@dataclass(frozen=True)
class VibrationSettings:
    """All vibration fields carried by one category-0x0c frame."""

    left_grip_strength: int
    right_grip_strength: int
    left_trigger_motor_strength: int
    right_trigger_motor_strength: int
    mode: TriggerVibrationMode


@dataclass(frozen=True)
class MotionSettings:
    """Motion-tab state carried by one category-0x0b frame.

    Decoded from the category-0x0b motion frame. This is read-only
    in the wrapper: profiles preserve it for completeness, but profile apply
    intentionally skips it.
    """

    target: MotionMappingTarget
    trigger_key: int
    mode: MotionMappingMode
    sensitivity: int


@dataclass(frozen=True)
class RgbColor:
    """Raw RGB color bytes carried by a lighting frame."""

    r: int
    g: int
    b: int


@dataclass(frozen=True)
class LightingSettings:
    """Captured per-zone lighting values carried by one category-0x10 frame."""

    light_on: bool
    mode: LightingMode
    brightness_byte: int
    color: RgbColor


# ---------------------------------------------------------------------------
# Win32 constants
# ---------------------------------------------------------------------------

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x1
FILE_SHARE_WRITE = 0x2
OPEN_EXISTING = 0x3
INVALID_HANDLE_VALUE = w.HANDLE(-1).value

DIGCF_PRESENT = 0x2
DIGCF_DEVICEINTERFACE = 0x10
ERROR_NO_MORE_ITEMS = 259

MI02_WRITE_OPEN_DESIRED_ACCESS = GENERIC_WRITE
MI02_WRITE_OPEN_SHARE_MODE = FILE_SHARE_READ | FILE_SHARE_WRITE
MI02_WRITE_OPEN_FLAGS_AND_ATTRIBUTES = 0x0
MI02_READ_WRITE_OPEN_DESIRED_ACCESS = GENERIC_READ | GENERIC_WRITE
MI02_READ_WRITE_OPEN_SHARE_MODE = FILE_SHARE_READ | FILE_SHARE_WRITE
MI02_READ_WRITE_OPEN_FLAGS_AND_ATTRIBUTES = 0x0


# ---------------------------------------------------------------------------
# ctypes structures
# ---------------------------------------------------------------------------

class _GUID(c.Structure):
    _fields_ = [
        ("Data1", w.DWORD),
        ("Data2", w.WORD),
        ("Data3", w.WORD),
        ("Data4", c.c_ubyte * 8),
    ]


class _SP_DEVICE_INTERFACE_DATA(c.Structure):
    _fields_ = [
        ("cbSize", w.DWORD),
        ("InterfaceClassGuid", _GUID),
        ("Flags", w.DWORD),
        ("Reserved", c.c_void_p),
    ]


# ---------------------------------------------------------------------------
# Lazy-bound Win32 surface
# ---------------------------------------------------------------------------

class _Win32:
    """Small Win32 surface for MI_02 HID writes.

    The service-level helpers below are dependency-injectable so tests never
    need to touch real ctypes. This class is intentionally narrow and mirrors
    the v1 service's lazy-binding pattern.
    """

    _kernel32 = None
    _setupapi = None
    _hid = None

    @classmethod
    def hid(cls):
        if cls._hid is None:
            cls._hid = load_system_dll("hid")
            cls._hid.HidD_FlushQueue.argtypes = [w.HANDLE]
            cls._hid.HidD_FlushQueue.restype = c.c_ubyte
        return cls._hid

    @classmethod
    def kernel32(cls):
        if cls._kernel32 is None:
            cls._kernel32 = load_system_dll("kernel32")
            cls._kernel32.CreateFileW.argtypes = [
                w.LPCWSTR, w.DWORD, w.DWORD, c.c_void_p, w.DWORD, w.DWORD, w.HANDLE,
            ]
            cls._kernel32.CreateFileW.restype = w.HANDLE
            cls._kernel32.CloseHandle.argtypes = [w.HANDLE]
            cls._kernel32.CloseHandle.restype = w.BOOL
            cls._kernel32.WriteFile.argtypes = [
                w.HANDLE, c.c_void_p, w.DWORD,
                c.POINTER(w.DWORD), c.c_void_p,
            ]
            cls._kernel32.WriteFile.restype = w.BOOL
            cls._kernel32.ReadFile.argtypes = [
                w.HANDLE, c.c_void_p, w.DWORD,
                c.POINTER(w.DWORD), c.c_void_p,
            ]
            cls._kernel32.ReadFile.restype = w.BOOL
            cls._kernel32.GetLastError.argtypes = []
            cls._kernel32.GetLastError.restype = w.DWORD
            cls._kernel32.CancelIoEx.argtypes = [w.HANDLE, c.c_void_p]
            cls._kernel32.CancelIoEx.restype = w.BOOL
        return cls._kernel32

    @classmethod
    def setupapi(cls):
        if cls._setupapi is None:
            cls._setupapi = load_system_dll("setupapi")
            cls._setupapi.SetupDiGetClassDevsW.argtypes = [
                c.POINTER(_GUID), w.LPCWSTR, w.HWND, w.DWORD,
            ]
            cls._setupapi.SetupDiGetClassDevsW.restype = c.c_void_p
            cls._setupapi.SetupDiEnumDeviceInterfaces.argtypes = [
                c.c_void_p, c.c_void_p,
                c.POINTER(_GUID), w.DWORD,
                c.POINTER(_SP_DEVICE_INTERFACE_DATA),
            ]
            cls._setupapi.SetupDiEnumDeviceInterfaces.restype = w.BOOL
            cls._setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [
                c.c_void_p, c.POINTER(_SP_DEVICE_INTERFACE_DATA),
                c.c_void_p, w.DWORD, c.POINTER(w.DWORD), c.c_void_p,
            ]
            cls._setupapi.SetupDiGetDeviceInterfaceDetailW.restype = w.BOOL
            cls._setupapi.SetupDiDestroyDeviceInfoList.argtypes = [c.c_void_p]
            cls._setupapi.SetupDiDestroyDeviceInfoList.restype = w.BOOL
        return cls._setupapi


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------

class WriteOutcome(Enum):
    """One write-path outcome vocabulary shared by every ``set_*`` writer."""

    OK = "ok"
    OK_WITH_RETRY = "ok_with_retry"
    DEVICE_NOT_FOUND = "device_not_found"
    AMBIGUOUS_DEVICE = "ambiguous_device"
    OPEN_FAILED = "open_failed"
    WRITE_FAILED = "write_failed"
    # It was going out when the write timed out or the connection ended, so the
    # controller may have it or not.
    UNKNOWN = "unknown"
    # Refused before any of it went out, such as when the connection ended just then.
    NOT_SENT = "not_sent"
    # The write seam reported OK (WriteFile succeeded), but reading it back after
    # the last try still showed a different value. Used by the verify-and-retry
    # setters (step size and lighting zones).
    VERIFY_FAILED = "verify_failed"


# Backwards-compatible aliases — each feature writer historically declared a
# byte-identical outcome enum. Every name below IS WriteOutcome (one class), so
# imports, isinstance checks, and cross-feature comparisons work unchanged.
SetPollingRateOutcome = WriteOutcome
SetButtonBindingOutcome = WriteOutcome
SetBackPaddleBindingOutcome = WriteOutcome
SetDeadzoneOutcome = WriteOutcome
SetStepSizeOutcome = WriteOutcome
SetSensitivityCurveOutcome = WriteOutcome
SetAxisInversionOutcome = WriteOutcome
SetTriggerSettingsOutcome = WriteOutcome
SetVibrationOutcome = WriteOutcome
SetLightingOutcome = WriteOutcome


@dataclass
class SetPollingRateResult:
    outcome: SetPollingRateOutcome
    rate: Optional[PollingRate]
    error_code: Optional[int]
    bytes_written: Optional[int]
    payload_hex: Optional[str]
    elapsed_ms: int


@dataclass
class SetButtonBindingResult:
    outcome: SetButtonBindingOutcome
    slot: Optional[ButtonSlot]
    mapping: Optional[ButtonMapping]
    error_code: Optional[int]
    bytes_written: Optional[int]
    payload_hex: Optional[str]
    elapsed_ms: int


@dataclass
class SetBackPaddleBindingResult:
    outcome: SetBackPaddleBindingOutcome
    slot: Optional[MacroSlot]
    binding: Optional[BackPaddleBinding]
    error_code: Optional[int]
    bytes_written: Optional[int]
    payload_hex: Optional[str]
    elapsed_ms: int


@dataclass
class SetDeadzoneResult:
    outcome: SetDeadzoneOutcome
    deadzones: Optional[StickDeadzones]
    error_code: Optional[int]
    bytes_written: Optional[int]
    payload_hex: Optional[str]
    elapsed_ms: int


@dataclass
class SetStepSizeResult:
    outcome: SetStepSizeOutcome
    value: Optional[int]
    error_code: Optional[int]
    bytes_written: Optional[int]
    payload_hex: Optional[str]
    elapsed_ms: int
    verify_inconclusive: bool = False


SensitivityAnchorTuple = tuple[
    SensitivityAnchor,
    SensitivityAnchor,
    SensitivityAnchor,
]

# Dormant 8-point curve type used only by the (unwired) 1.2.9 0x86 builder.
SensitivityAnchorTuple8 = tuple[
    SensitivityAnchor,
    SensitivityAnchor,
    SensitivityAnchor,
    SensitivityAnchor,
    SensitivityAnchor,
    SensitivityAnchor,
    SensitivityAnchor,
    SensitivityAnchor,
]


@dataclass
class SetSensitivityCurveResult:
    # ``anchors`` carries 3 points for the legacy 0x06 writer and 8 for the
    # 1.2.9 0x86 writer; the result shape is otherwise identical for both.
    outcome: SetSensitivityCurveOutcome
    anchors: Optional[SensitivityAnchorTuple | SensitivityAnchorTuple8]
    error_code: Optional[int]
    bytes_written: Optional[int]
    payload_hex: Optional[str]
    elapsed_ms: int


@dataclass(frozen=True)
class ControllerSnapshot:
    """All controller settings read in one operation for UI hydration."""

    polling_rate: Optional[PollingRate]
    vibration: Optional[VibrationSettings]
    deadzones: Optional[StickDeadzones]
    axis_inversion_left: Optional[AxisInversion]
    axis_inversion_right: Optional[AxisInversion]
    sensitivity_left: Optional[SensitivityAnchorTuple]
    sensitivity_right: Optional[SensitivityAnchorTuple]
    # 1.2.9 / fw-1.24 8-point curves (HID cat 0x86). Carried alongside the
    # 3-point fields above rather than replacing them: both are read straight
    # from the device, so the apply path always has a valid 3-point fallback.
    # Populated by get_all_settings only on devices that pass the cat-0x86
    # capability probe; ``None`` everywhere else. Declared with defaults near
    # the end of the dataclass (see below) to keep the constructor's
    # non-default field order stable for existing positional callers.
    trigger_left: Optional[TriggerSettings]
    trigger_right: Optional[TriggerSettings]
    button_bindings: dict[ButtonSlot, ButtonMapping]
    lighting_zones: dict[LightingZone, LightingSettings]
    motion_settings: Optional[MotionSettings] = None
    back_paddle_bindings: dict[MacroSlot, BackPaddleBinding] = field(default_factory=dict)
    step_size: Optional[int] = None
    sensitivity_left_8point: Optional[SensitivityAnchorTuple8] = None
    sensitivity_right_8point: Optional[SensitivityAnchorTuple8] = None


@dataclass(frozen=True)
class ControllerInfo:
    """What the controller says about itself."""

    firmware_version: str
    profile_in_use: Optional[int]  # From 0. None if it names one that doesn't exist.


@dataclass
class UseProfileResult:
    """How making the controller use another profile went."""

    outcome: WriteOutcome
    profile: int
    error_code: Optional[int]
    bytes_written: Optional[int]
    payload_hex: Optional[str]
    elapsed_ms: int
    in_use: Optional[int] = None  # What it said afterwards, if it answered.


@dataclass(frozen=True)
class ControllerSessionAdmission:
    """Immutable current-connection epoch for one multi-call operation."""

    generation: int
    target_path: str = field(repr=False)
    _owner: object = field(default=None, repr=False)


def empty_controller_snapshot() -> ControllerSnapshot:
    """Return an honest all-unread snapshot after admission cannot be proved."""

    return ControllerSnapshot(
        polling_rate=None,
        vibration=None,
        deadzones=None,
        axis_inversion_left=None,
        axis_inversion_right=None,
        sensitivity_left=None,
        sensitivity_right=None,
        trigger_left=None,
        trigger_right=None,
        button_bindings={},
        lighting_zones={},
    )


@dataclass
class SetAxisInversionResult:
    outcome: SetAxisInversionOutcome
    stick: Optional[str]
    inversion: Optional[AxisInversion]
    error_code: Optional[int]
    bytes_written: Optional[int]
    payload_hex: Optional[str]
    elapsed_ms: int


@dataclass
class SetTriggerSettingsResult:
    outcome: SetTriggerSettingsOutcome
    trigger: Optional[str]
    settings: Optional[TriggerSettings]
    error_code: Optional[int]
    bytes_written: Optional[int]
    payload_hex: Optional[str]
    elapsed_ms: int


@dataclass
class SetVibrationResult:
    outcome: SetVibrationOutcome
    settings: Optional[VibrationSettings]
    error_code: Optional[int]
    bytes_written: Optional[int]
    payload_hex: Optional[str]
    elapsed_ms: int


@dataclass
class SetLightingResult:
    outcome: SetLightingOutcome
    zone: Optional[str]
    settings: Optional[LightingSettings]
    error_code: Optional[int]
    bytes_written: Optional[int]
    payload_hex: Optional[str]
    elapsed_ms: int
    verify_inconclusive: bool = False


@dataclass(frozen=True)
class _HandleAdmission:
    handle: int
    generation: int
    target_path: str
    read_write: bool
    profile: int = 0


@dataclass
class _EnsureHandleResult:
    outcome: WriteOutcome
    handle: Optional[int] = None
    target_path: Optional[str] = None
    error_code: Optional[int] = None
    admission: Optional[_HandleAdmission] = None


@dataclass(frozen=True)
class _WritePayloadResult:
    ok: bool
    err: int
    bytes_written: int
    retried: bool = False
    sent: bool = True  # Whether any of it may have gone out.
    unknown: bool = False  # Whether it went out without an answer on how it went.


def _unsuccessful(sent: bool, unknown: bool) -> WriteOutcome:
    if unknown:
        return WriteOutcome.UNKNOWN
    return WriteOutcome.WRITE_FAILED if sent else WriteOutcome.NOT_SENT


class SettingsServiceError(RuntimeError):
    """Raised for read-from-controller protocol failures."""

    def __init__(self, message: str, *, win32_error: int | None = None):
        super().__init__(message)
        self.win32_error = win32_error


class StrandedReadTimeout(TimeoutError):
    """A timed-out ReadFile whose worker could not be confirmed reaped.

    This remains a ``TimeoutError`` so existing callers keep their timeout
    behavior, while ``_read_response`` can distinguish the unsafe
    handle-reuse case from a cancellation that was observed to complete.
    """

    def __init__(
        self,
        message: str,
        *,
        cancel_succeeded: bool,
        cancel_error: int | None,
        reader: threading.Thread,
    ) -> None:
        super().__init__(message)
        self.cancel_succeeded = cancel_succeeded
        self.cancel_error = cancel_error
        self.reader = reader


class ControllerNotAcceptingWritesError(TimeoutError):
    """The controller stopped accepting reports on its settings interface.

    A ``TimeoutError`` so existing read-timeout handlers keep working, but a
    distinct type because an immediate retry cannot help: the session is latched
    and stays closed until an explicit ``stop()`` re-admits the controller.
    """


def _cancel_io_ex_with_error(kernel32: object, handle: int) -> tuple[bool, int | None]:
    """Issue broad cancellation and retain the return evidence for callers."""

    try:
        cancel_succeeded = bool(kernel32.CancelIoEx(handle, None))  # type: ignore[attr-defined]
    except OSError as exc:
        return False, getattr(exc, "winerror", None)

    try:
        return cancel_succeeded, int(kernel32.GetLastError())  # type: ignore[attr-defined]
    except OSError:
        return cancel_succeeded, None


def _win32_error_from_exception(exc: BaseException) -> int | None:
    explicit = getattr(exc, "win32_error", None)
    if isinstance(explicit, int):
        return explicit

    marker = "Win32 err "
    text = str(exc)
    marker_index = text.find(marker)
    if marker_index < 0:
        return None

    digits_start = marker_index + len(marker)
    digits = []
    for char in text[digits_start:]:
        if not char.isdigit():
            break
        digits.append(char)
    if not digits:
        return None
    return int("".join(digits))


def _is_disconnect_win32_error(error_code: int | None) -> bool:
    return error_code in DISCONNECT_WIN32_ERRORS


# ---------------------------------------------------------------------------
# Path enumeration + low-level helpers
# ---------------------------------------------------------------------------

def _parse_guid_string(guid_str: str) -> _GUID:
    s = guid_str.strip().lstrip("{").rstrip("}")
    parts = s.split("-")
    if len(parts) != 5:
        raise ValueError(f"Invalid GUID format: {guid_str!r}")
    data4_bytes = bytes.fromhex(parts[3] + parts[4])
    if len(data4_bytes) != 8:
        raise ValueError(f"Invalid GUID Data4 length: {guid_str!r}")
    guid = _GUID()
    guid.Data1 = int(parts[0], 16)
    guid.Data2 = int(parts[1], 16)
    guid.Data3 = int(parts[2], 16)
    for i, byte in enumerate(data4_bytes):
        guid.Data4[i] = byte
    return guid


def enumerate_mi02_hid_paths(
    *,
    vendor_id: int = PUBLIC_VENDOR_ID,
    product_id: int = PUBLIC_PRODUCT_ID,
) -> list[str]:
    """Return HID interface paths matching ``VID_413D&PID_2104&MI_02``."""

    try:
        setupapi = _Win32.setupapi()
        kernel32 = _Win32.kernel32()
    except (OSError, AttributeError):  # pragma: no cover - non-Windows fallback
        return []

    interface_guid = _parse_guid_string(MI02_DEVICE_INTERFACE_GUID)
    info_set = setupapi.SetupDiGetClassDevsW(
        c.byref(interface_guid),
        None,
        None,
        DIGCF_PRESENT | DIGCF_DEVICEINTERFACE,
    )
    if not info_set:
        return []

    paths: list[str] = []
    try:
        index = 0
        while True:
            interface_data = _SP_DEVICE_INTERFACE_DATA()
            interface_data.cbSize = c.sizeof(_SP_DEVICE_INTERFACE_DATA)
            ok = bool(
                setupapi.SetupDiEnumDeviceInterfaces(
                    info_set,
                    None,
                    c.byref(interface_guid),
                    index,
                    c.byref(interface_data),
                )
            )
            if not ok:
                if kernel32.GetLastError() == ERROR_NO_MORE_ITEMS:
                    break
                break

            required_size = w.DWORD(0)
            setupapi.SetupDiGetDeviceInterfaceDetailW(
                info_set,
                c.byref(interface_data),
                None,
                0,
                c.byref(required_size),
                None,
            )
            if not required_size.value:
                index += 1
                continue

            detail = c.create_string_buffer(required_size.value)
            cb_size = 8 if c.sizeof(c.c_void_p) == 8 else 6
            c.cast(detail, c.POINTER(w.DWORD))[0] = cb_size
            ok = bool(
                setupapi.SetupDiGetDeviceInterfaceDetailW(
                    info_set,
                    c.byref(interface_data),
                    detail,
                    required_size,
                    None,
                    None,
                )
            )
            if ok:
                path = c.wstring_at(c.addressof(detail) + c.sizeof(w.DWORD))
                low = path.lower()
                needle = f"vid_{vendor_id:04x}&pid_{product_id:04x}&mi_02"
                if needle in low:
                    paths.append(path)
            index += 1
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(info_set)
    return paths


def _unique_mi02_paths(paths: list[str]) -> tuple[str, ...]:
    """Return non-empty MI_02 candidates, preserving order and exact uniqueness."""

    return tuple(dict.fromkeys(path for path in paths if isinstance(path, str) and path))


def _mi02_device_instance_key(path: str) -> str:
    """Identify the physical device that owns an MI_02 collection path."""

    parts = path.lower().split("#")
    if len(parts) >= 3 and parts[2]:
        return parts[2]
    return path.lower()


def _mi02_paths_are_ambiguous(paths: list[str]) -> bool:
    candidates = _unique_mi02_paths(paths)
    return len({_mi02_device_instance_key(path) for path in candidates}) > 1


def _mi02_paths_match(left: Optional[str], right: Optional[str]) -> bool:
    if left is None or right is None:
        return left is right
    return left.casefold() == right.casefold()


def _choose_mi02_path(paths: list[str]) -> Optional[str]:
    """Choose one physical controller's MI_02 interface, abstaining across units.

    Why abstain: with two Legend units attached, nothing correlates the handle
    a write burst uses with the unit the UI is displaying, reading, or
    verifying against, and the handle is then cached for the session. Guessing
    is a silent wrong-unit write. ``model_fingerprint._choose_mi02_path``
    (same name, same input) already abstains for exactly this reason on the
    read-only path; the write path guessed. This is the abstention-only first
    safety milestone from the multi-controller identity design -- "one
    uniquely bindable Legend instance keeps today's UX; multiple Legend
    instances with no selection refuse writes" -- which needs no picker and no
    identity model.

    One composite controller can legitimately expose several MI_02 collection
    paths. Those share a device-instance key, so preserve the historical HID
    path preference within that one physical unit. Distinct instance keys are
    ambiguous because this service has no controller picker or ContainerId
    binding with which to choose between them.
    """

    candidates = _unique_mi02_paths(paths)
    if not candidates:
        return None
    if _mi02_paths_are_ambiguous(list(candidates)):
        logger.warning(
            "Multiple distinct ZD controllers expose an MI_02 interface; "
            "abstaining rather than guessing which one the user meant."
        )
        return None
    for path in candidates:
        if path.lower().startswith(r"\\?\hid#"):
            return path
    return candidates[0]


def _default_open_write_handle(path: str) -> tuple[Optional[int], int]:
    try:
        kernel32 = _Win32.kernel32()
    except (OSError, AttributeError):  # pragma: no cover - non-Windows fallback
        return None, 0
    handle = kernel32.CreateFileW(
        path,
        MI02_WRITE_OPEN_DESIRED_ACCESS,
        MI02_WRITE_OPEN_SHARE_MODE,
        None,
        OPEN_EXISTING,
        MI02_WRITE_OPEN_FLAGS_AND_ATTRIBUTES,
        None,
    )
    if handle == INVALID_HANDLE_VALUE or not handle:
        return None, kernel32.GetLastError()
    return int(handle), 0


def _default_open_read_write_handle(path: str) -> tuple[Optional[int], int]:
    try:
        kernel32 = _Win32.kernel32()
    except (OSError, AttributeError):  # pragma: no cover - non-Windows fallback
        return None, 0
    handle = kernel32.CreateFileW(
        path,
        MI02_READ_WRITE_OPEN_DESIRED_ACCESS,
        MI02_READ_WRITE_OPEN_SHARE_MODE,
        None,
        OPEN_EXISTING,
        MI02_READ_WRITE_OPEN_FLAGS_AND_ATTRIBUTES,
        None,
    )
    if handle == INVALID_HANDLE_VALUE or not handle:
        return None, kernel32.GetLastError()
    return int(handle), 0


def _default_write_file(
    handle: int,
    payload: bytes,
    *,
    timeout_ms: int | None = None,
    on_writer_started: Callable[[threading.Thread], bool] | None = None,
    on_writer_finished: Callable[[threading.Thread], None] | None = None,
) -> tuple[bool, int, int]:
    """Write one report from a synchronous HID handle with a bounded wait.

    ``WriteFile`` on a handle opened without FILE_FLAG_OVERLAPPED has no native
    timeout. It runs on a worker thread, as ``_default_read_file`` does; past
    the deadline ``CancelIoEx`` is issued and the worker gets a short grace join.

    Returns ``(ok, win32_error, bytes_written)``. A write that completes during
    the cancel race reports its real result, as does one that failed because the
    device went away. Any other late failure, or a worker that never left the
    kernel, reports ``ERROR_WRITE_TIMEOUT``: its outcome is unknown, so callers
    must not replay it.

    ``on_writer_started`` runs on the calling thread before the worker starts;
    returning False refuses the write, and nothing is sent. Otherwise
    ``on_writer_finished`` runs exactly once after the kernel call has returned
    (or the worker failed to start).
    """

    try:
        kernel32 = _Win32.kernel32()
    except (OSError, AttributeError):  # pragma: no cover - non-Windows fallback
        return False, 0, 0

    if timeout_ms is None:
        timeout_ms = WRITE_FILE_TIMEOUT_MS

    # Captured by ``_writer`` for its whole lifetime: a stranded worker outlives
    # this call and the kernel may still touch both buffers.
    buf = c.create_string_buffer(payload)
    bytes_written = w.DWORD(0)
    result: list[tuple[bool, int, int]] = []
    error_box: list[BaseException] = []

    def _writer() -> None:
        try:
            ok = bool(
                kernel32.WriteFile(
                    handle,
                    c.cast(buf, c.c_void_p),
                    len(payload),
                    c.byref(bytes_written),
                    None,
                )
            )
            err = 0 if ok else kernel32.GetLastError()
            result.append((ok, err, int(bytes_written.value)))
        except BaseException as exc:  # noqa: BLE001 - re-raised on the calling thread
            error_box.append(exc)
        finally:
            if on_writer_finished is not None:
                on_writer_finished(threading.current_thread())

    writer = threading.Thread(target=_writer, daemon=True, name="hid-write-bounded")
    if on_writer_started is not None and not on_writer_started(writer):
        return False, ERROR_DEVICE_NOT_CONNECTED, 0
    try:
        writer.start()
    except BaseException:
        if on_writer_finished is not None:
            on_writer_finished(writer)
        raise
    writer.join(timeout=timeout_ms / 1000.0)
    timed_out = writer.is_alive()
    if timed_out:
        cancel_succeeded, cancel_error = _cancel_io_ex_with_error(kernel32, handle)
        writer.join(timeout=WRITE_FILE_CANCEL_JOIN_TIMEOUT_MS / 1000.0)
        stranded = writer.is_alive()
        logger.warning(
            "HID write timed out after %dms; CancelIoEx returned %s (Win32 err %s), "
            "writer %s",
            timeout_ms,
            cancel_succeeded,
            cancel_error,
            "still blocked" if stranded else "returned",
        )
        if stranded:
            return False, ERROR_WRITE_TIMEOUT, 0

    if error_box:
        raise error_box[0]
    ok, err, written = result[0]
    if timed_out and not ok and not _is_disconnect_win32_error(err):
        logger.debug("late HID write failure reported as a timeout (Win32 err %s)", err)
        return False, ERROR_WRITE_TIMEOUT, written
    return ok, err, written


def _default_flush_input(handle: int) -> bool:
    """Drop the input reports Windows still holds for this handle. Nothing goes to the device."""

    try:
        return bool(_Win32.hid().HidD_FlushQueue(handle))
    except (AttributeError, OSError):
        return False


def _default_read_file(
    handle: int,
    length: int,
    timeout_ms: int,
    *,
    on_reader_started: Callable[[threading.Thread], bool] | None = None,
    on_reader_finished: Callable[[threading.Thread], None] | None = None,
) -> bytes:
    """Read up to ``length`` bytes from a synchronous HID handle with a timeout.

    The handle is opened synchronously (no FILE_FLAG_OVERLAPPED), so plain
    ``kernel32.ReadFile`` has no native timeout — it blocks until the device
    responds. When the device is wedged (e.g. odd HID state after a hot-replug)
    this hangs the entire startup flow because ``refresh_from_controller``
    runs synchronously before ``dpg.create_viewport``.

    Args:
        handle: kernel32 HANDLE opened by ``_default_open_read_write_handle``.
        length: maximum bytes to read (a full feature report is 65 bytes;
            ``_read_payload`` always passes ``HID_FEATURE_REPORT_SIZE``).
        timeout_ms: per-call deadline. ``<=0`` falls back to
            ``READ_FILE_TIMEOUT_MS_DEFAULT`` (1500 ms). Callers in
            ``_read_response`` pass the remaining budget against the
            overall ``READ_RESPONSE_TIMEOUT_MS`` window.

    Strategy: run ``kernel32.ReadFile`` on a worker thread; the main thread
    joins with the caller-supplied ``timeout_ms``. If the join times out we
    call ``kernel32.CancelIoEx(handle, None)``, record its BOOL/error evidence,
    then give the worker a bounded post-cancel join. A confirmed-reaped reader
    raises plain ``TimeoutError`` and leaves the handle reusable. A failed or
    unconfirmed cancellation raises ``StrandedReadTimeout`` so the owning
    service can poison that handle before any retry.

    How callers should handle the exception:
        Most callers run via ``_read_response`` which already has its own
        retry-on-mismatch loop and a ``SettingsServiceError`` wrapper, so
        a ``TimeoutError`` propagates up to whichever public method was
        invoked (``get_polling_rate``, ``get_all_settings``, etc.). The
        startup-flow caller ``AppShell.refresh_from_controller`` wraps
        ``settings_service.get_all_settings()`` in a broad ``except
        Exception`` (intentional — see the comment at app_shell.py:839)
        and surfaces the failure as a localized status string + log
        entry, then proceeds to viewport creation. New callers should
        either propagate, retry with backoff, or catch + report.

    Raises:
        TimeoutError: device did not respond within ``timeout_ms``. A
            ``StrandedReadTimeout`` subtype means its worker could not be
            confirmed reaped and the handle must not be reused.
        SettingsServiceError: ReadFile returned an error or a short read.
    """

    if timeout_ms is None or timeout_ms <= 0:
        timeout_ms = READ_FILE_TIMEOUT_MS_DEFAULT

    try:
        kernel32 = _Win32.kernel32()
    except (OSError, AttributeError) as exc:  # pragma: no cover - non-Windows fallback
        raise SettingsServiceError("ReadFile unavailable") from exc

    # ``buf`` and ``bytes_read`` must remain captured by ``_reader`` for the
    # worker's entire lifetime. In particular, a stranded reader can outlive
    # this caller after it raises, so do not move these into shorter-lived state.
    buf = (c.c_ubyte * length)()
    bytes_read = w.DWORD(0)
    result: list[tuple[bool, int]] = []
    error_box: list[BaseException] = []

    def _reader() -> None:
        # Register from the worker immediately before ReadFile so stop() never
        # observes a blocked reader that has not reached the service registry.
        if on_reader_started is not None and not on_reader_started(threading.current_thread()):
            # Registration can lose a race with lifecycle invalidation after
            # the caller acquired its I/O lease. Balance that lease even though
            # no kernel ReadFile was issued.
            if on_reader_finished is not None:
                on_reader_finished(threading.current_thread())
            return
        try:
            ok = bool(
                kernel32.ReadFile(
                    handle,
                    c.cast(buf, c.c_void_p),
                    length,
                    c.byref(bytes_read),
                    None,
                )
            )
            result.append((ok, 0 if ok else kernel32.GetLastError()))
        except BaseException as exc:  # noqa: BLE001 - re-raised on main thread
            error_box.append(exc)
        finally:
            if on_reader_finished is not None:
                on_reader_finished(threading.current_thread())

    reader = threading.Thread(target=_reader, daemon=True, name="hid-read-bounded")
    reader.start()
    reader.join(timeout=timeout_ms / 1000.0)
    if reader.is_alive():
        # Worker is still blocked inside kernel32.ReadFile. The broad cancel is
        # retained for the synchronous handle architecture, but retries earn
        # handle reuse only after this worker is observed to leave ReadFile.
        cancel_succeeded, cancel_error = _cancel_io_ex_with_error(kernel32, handle)
        reader.join(timeout=READ_FILE_CANCEL_JOIN_TIMEOUT_MS / 1000.0)
        if not cancel_succeeded or reader.is_alive():
            cancel_text = "TRUE" if cancel_succeeded else "FALSE"
            raise StrandedReadTimeout(
                "HID read timed out after "
                f"{timeout_ms}ms; CancelIoEx returned {cancel_text} "
                f"(Win32 err {cancel_error}), reader not safely reaped",
                cancel_succeeded=cancel_succeeded,
                cancel_error=cancel_error,
                reader=reader,
            )
        raise TimeoutError(f"HID read timed out after {timeout_ms}ms")

    if error_box:
        raise error_box[0]
    if not result:
        # Reachable when the reader declined registration (its handle
        # generation was invalidated between dispatch and start) and exited
        # without issuing I/O; the read fails cleanly and a retry reopens.
        raise SettingsServiceError("ReadFile reader produced no result")
    ok, err = result[0]
    if not ok:
        raise SettingsServiceError(
            f"ReadFile failed (Win32 err {err})",
            win32_error=err,
        )
    if bytes_read.value < 5:
        raise SettingsServiceError(f"ReadFile returned only {bytes_read.value} bytes")
    return bytes(buf[: bytes_read.value])


def _default_close_handle(handle: int) -> bool:
    try:
        kernel32 = _Win32.kernel32()
    except (OSError, AttributeError):  # pragma: no cover - non-Windows fallback
        return False
    return bool(kernel32.CloseHandle(handle))


# ---------------------------------------------------------------------------
# Protocol helpers + service
# ---------------------------------------------------------------------------

def _new_feature_frame(
    prefix: bytes,
    category: int,
    sub_cmd: int = 0x00,
    *data: int,
) -> bytearray:
    """Allocate a 65-byte HID feature report with report ID, magic, category, and data."""

    payload = bytearray(HID_FEATURE_REPORT_SIZE)
    payload[0] = HID_REPORT_ID
    payload[1:5] = prefix
    payload[5] = category
    payload[6] = sub_cmd
    for offset, byte in enumerate(data, start=7):
        payload[offset] = byte
    return payload


def _addressed(payload: bytes, profile: int) -> bytes:
    """``payload`` for that profile. Info messages name their own."""

    if payload[5] == CATEGORY_INFO:
        return bytes(payload)
    return bytes(payload[:6]) + bytes([profile]) + bytes(payload[7:])


def _validate_profile(profile: object) -> int:
    return _validate_bounded_int(profile, name="profile", lo=0, hi=CONTROLLER_PROFILES - 1)


def profile_number(service: object) -> int:
    """Which of the controller's profiles ``service`` reads and changes, from 1."""

    profile = getattr(service, "profile", 0)
    return profile + 1 if type(profile) is int else 1


def _validate_bounded_int(value: object, *, name: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int in [{lo}, {hi}], got {value!r}")
    if value < lo or value > hi:
        raise ValueError(f"{name} must be in [{lo}, {hi}], got {value!r}")
    return value


def build_polling_rate_payload(
    rate: PollingRate,
    suffix: bytes = POLLING_RATE_SUFFIX,
) -> bytes:
    """Build the 65-byte feature-report frame for a confirmed polling rate."""

    if not isinstance(rate, PollingRate) or rate not in SUPPORTED_POLLING_RATES:
        raise ValueError(f"Unsupported polling rate: {rate!r}")
    if len(suffix) != len(POLLING_RATE_SUFFIX):
        raise ValueError(f"Unsupported polling rate suffix: {suffix!r}")
    payload = _new_feature_frame(
        MAGIC_WRITE_PREFIX,
        CATEGORY_POLLING_RATE,
        POLLING_RATE_SUBCOMMAND,
        rate.value,
    )
    payload[8:10] = suffix
    return bytes(payload)


def build_step_size_payload(value: int) -> bytes:
    """Build the 65-byte feature-report frame for the joystick step-size byte.

    The vendor app's HID traffic for this write breaks down as:
    cat 0x0D, sub 0x00, value byte at offset 7, LE 16-bit echo of the same value
    at offsets 30-31. Vendor app's inline help reads "smaller value = more
    precise stick response" — semantic is stick output quantization.
    """

    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"step_size must be int; got {type(value).__name__}")
    if value < STEP_SIZE_VALUE_MIN or value > STEP_SIZE_VALUE_MAX:
        raise ValueError(
            f"step_size must be in [{STEP_SIZE_VALUE_MIN}, {STEP_SIZE_VALUE_MAX}]; got {value}"
        )
    payload = _new_feature_frame(
        MAGIC_WRITE_PREFIX,
        CATEGORY_STEP_SIZE,
        STEP_SIZE_SUBCOMMAND,
        value,
    )
    payload[30:32] = value.to_bytes(2, "little")
    return bytes(payload)


def build_read_query_payload(category: int, sub_cmd: int = 0x00, selector: int = 0x00) -> bytes:
    """Build a 65-byte read-magic query frame."""

    category = _validate_byte_int(category, name="category")
    sub_cmd = _validate_byte_int(sub_cmd, name="sub_cmd")
    selector = _validate_byte_int(selector, name="selector")
    return bytes(
        _new_feature_frame(MAGIC_READ_QUERY_PREFIX, category, sub_cmd, selector)
    )


def build_button_binding_payload(slot: ButtonSlot, mapping: ButtonMapping) -> bytes:
    """Build a 65-byte feature-report frame for what a front button does."""

    if not isinstance(slot, ButtonSlot) or slot not in SUPPORTED_BUTTON_SLOTS:
        raise NotImplementedError(f"Unsupported button slot: {slot!r}")
    if not isinstance(mapping, ButtonMapping):
        raise NotImplementedError(f"Unsupported button mapping: {mapping!r}")
    if not mapping.is_writable:
        raise NotImplementedError(f"Unsupported button mapping: {mapping!r}")

    return bytes(
        _new_feature_frame(
            MAGIC_WRITE_PREFIX,
            CATEGORY_BUTTON_BINDING,
            BUTTON_BINDING_SUBCOMMAND,
            slot.value,
            mapping.target_kind,
            mapping.target_low,
            mapping.target_value,
            0x00,
        )
    )


def _paddle_time(value: object, *, name: str) -> tuple[int, int]:
    value = _validate_bounded_int(value, name=name, lo=0, hi=0xFFFF)
    return value >> 8, value & 0xFF


def _validate_back_paddle_binding(binding: object) -> BackPaddleBinding:
    if not isinstance(binding, BackPaddleBinding):
        raise NotImplementedError(f"Unsupported back-paddle binding: {binding!r}")
    if binding.macro is not None:
        if binding.target is not None or not binding.macro.steps:
            raise ValueError(f"a macro has steps and no target: {binding!r}")
    elif binding.target is not None and binding.target not in PADDLE_TARGETS.values():
        raise NotImplementedError(f"Unsupported back-paddle target: {binding.target!r}")
    elif binding.target is not None:
        # Longer than the ZD app allows is fine here: it may have been read.
        for name, value in (("press_ms", binding.press_ms), ("gap_ms", binding.gap_ms)):
            _validate_bounded_int(value, name=name, lo=0, hi=0xFFFF)
    return binding


def build_back_paddle_binding_payloads(
    slot: MacroSlot, binding: BackPaddleBinding
) -> tuple[bytes, ...]:
    """Every message that sets one extra button, in the order they have to go out.

    Writing the first step clears the ones after it. One step goes out the way this
    app always sent it, and more than one the way ZD's web app does. The last
    message says how it starts and whether it repeats, which a macro set before
    would leave behind.
    """

    if not isinstance(slot, MacroSlot) or slot not in SUPPORTED_MACRO_SLOTS:
        raise NotImplementedError(f"Unsupported back-paddle slot: {slot!r}")
    sequence = _validate_back_paddle_binding(binding).sequence
    steps = sequence.steps
    if len(steps) > PADDLE_MAX_STEPS:
        raise ValueError(f"a macro can have up to {PADDLE_MAX_STEPS} steps, got {len(steps)}")

    def frame() -> bytearray:
        payload = _new_feature_frame(MAGIC_WRITE_PREFIX, CATEGORY_BACK_PADDLE_BINDING)
        payload[8] = slot.value
        return payload

    frames = []
    for number, step in enumerate(steps):
        payload = frame()
        payload[7] = _validate_flag(step.keyboard, name="keyboard")
        payload[9] = number
        payload[10] = _validate_bounded_int(step.key, name="key", lo=1, hi=0xFF)
        payload[11:13] = _paddle_time(step.hold_ms, name="hold_ms")
        payload[13:15] = _paddle_time(step.cycle_ms, name="cycle_ms")
        if len(steps) > 1:
            payload[15] = number == len(steps) - 1
            payload[16] = BACK_PADDLE_SEQUENCE_FLAG
        else:
            payload[48] = slot.value
            payload[49] = step.key
            payload[57] = step.hold_ms & 0xFF
        frames.append(payload)
    if len(steps) < 2:
        end = frame()
        end[48] = slot.value
        if steps:
            end[9] = end[45] = BACK_PADDLE_EVENT_INDEX_TERMINATOR
        else:
            end[15] = BACK_PADDLE_UNBOUND_FLAG
        frames.append(end)
    frames.append(
        _new_feature_frame(
            MAGIC_WRITE_PREFIX,
            CATEGORY_BACK_PADDLE_MODE,
            0x00,
            slot.value,
            _validate_flag(sequence.click, name="click"),
            _validate_flag(sequence.loop, name="loop"),
        )
    )
    return tuple(bytes(payload) for payload in frames)


def _validate_flag(value: object, *, name: str) -> int:
    if not isinstance(value, bool):
        raise TypeError(f"{name} must be a bool, got {value!r}")
    return int(value)


def _validate_percent_int(value: object, *, name: str) -> int:
    return _validate_bounded_int(value, name=name, lo=0, hi=100)


def _validate_stick_deadzones(deadzones: object) -> StickDeadzones:
    if not isinstance(deadzones, StickDeadzones):
        raise TypeError(f"deadzones must be a StickDeadzones instance, got {deadzones!r}")
    _validate_percent_int(deadzones.left_center, name="left_center")
    _validate_percent_int(deadzones.right_center, name="right_center")
    _validate_percent_int(deadzones.left_outer, name="left_outer")
    _validate_percent_int(deadzones.right_outer, name="right_outer")
    return deadzones


def build_all_deadzones_payload(deadzones: StickDeadzones) -> bytes:
    """Build the captured all-stick-deadzones feature-report frame."""

    validated = _validate_stick_deadzones(deadzones)
    return bytes(
        _new_feature_frame(
            MAGIC_WRITE_PREFIX,
            CATEGORY_STICK_DEADZONE,
            DEADZONE_SUBCOMMAND,
            validated.left_center,
            validated.right_center,
            validated.left_outer,
            validated.right_outer,
        )
    )


def _build_sensitivity_frame(
    category: int,
    stick: int,
    validated_anchors: tuple[SensitivityAnchor, ...],
) -> bytes:
    payload = _new_feature_frame(
        MAGIC_WRITE_PREFIX,
        category,
        SENSITIVITY_SUBCOMMAND,
        stick,
    )
    for i, anchor in enumerate(validated_anchors):
        payload[8 + (i * 2)] = anchor.x
        payload[9 + (i * 2)] = anchor.y
    return bytes(payload)


def _validate_sensitivity_anchors(anchors: object) -> SensitivityAnchorTuple:
    if not isinstance(anchors, tuple):
        raise TypeError("anchors must be a tuple of exactly 3 SensitivityAnchor values")
    if len(anchors) != SENSITIVITY_ANCHOR_COUNT:
        raise TypeError("anchors must be a tuple of exactly 3 SensitivityAnchor values")
    for idx, anchor in enumerate(anchors):
        if not isinstance(anchor, SensitivityAnchor):
            raise TypeError(
                "anchors must be a tuple of exactly 3 SensitivityAnchor values; "
                f"item {idx} was {anchor!r}"
            )
        _validate_percent_int(anchor.x, name=f"anchors[{idx}].x")
        _validate_percent_int(anchor.y, name=f"anchors[{idx}].y")
    return anchors


def build_sensitivity_curve_payload(
    stick: int,
    anchors: SensitivityAnchorTuple,
) -> bytes:
    """Build a captured sensitivity-curve feature-report frame."""

    if not isinstance(stick, int) or isinstance(stick, bool):
        raise TypeError(f"stick selector must be an int, got {stick!r}")
    if stick not in (SENSITIVITY_STICK_LEFT, SENSITIVITY_STICK_RIGHT):
        raise NotImplementedError(f"Unsupported sensitivity stick selector: {stick!r}")
    validated = _validate_sensitivity_anchors(anchors)
    return _build_sensitivity_frame(CATEGORY_STICK_SENSITIVITY, stick, validated)


def build_left_stick_sensitivity_curve_payload(
    anchors: SensitivityAnchorTuple,
) -> bytes:
    """Build the captured left-stick sensitivity-curve feature-report frame."""

    return build_sensitivity_curve_payload(SENSITIVITY_STICK_LEFT, anchors)


def build_right_stick_sensitivity_curve_payload(
    anchors: SensitivityAnchorTuple,
) -> bytes:
    """Build the captured right-stick sensitivity-curve feature-report frame."""

    return build_sensitivity_curve_payload(SENSITIVITY_STICK_RIGHT, anchors)


def _validate_sensitivity_anchors_8point(anchors: object) -> SensitivityAnchorTuple8:
    if not isinstance(anchors, tuple):
        raise TypeError("anchors must be a tuple of exactly 8 SensitivityAnchor values")
    if len(anchors) != SENSITIVITY_ANCHOR_COUNT_8POINT:
        raise TypeError("anchors must be a tuple of exactly 8 SensitivityAnchor values")
    for idx, anchor in enumerate(anchors):
        if not isinstance(anchor, SensitivityAnchor):
            raise TypeError(
                "anchors must be a tuple of exactly 8 SensitivityAnchor values; "
                f"item {idx} was {anchor!r}"
            )
        _validate_percent_int(anchor.x, name=f"anchors[{idx}].x")
        _validate_percent_int(anchor.y, name=f"anchors[{idx}].y")
        if idx > 0:
            previous = anchors[idx - 1]
            if anchor.x < previous.x:
                raise ValueError(
                    f"anchors must be non-decreasing in x; anchors[{idx}].x "
                    f"({anchor.x}) < anchors[{idx - 1}].x ({previous.x})"
                )
            if anchor.y < previous.y:
                raise ValueError(
                    f"anchors must be non-decreasing in y; anchors[{idx}].y "
                    f"({anchor.y}) < anchors[{idx - 1}].y ({previous.y})"
                )
    return anchors


def build_sensitivity_curve_payload_8point(
    stick: int,
    anchors: SensitivityAnchorTuple8,
) -> bytes:
    """Build a dormant 8-point (category 0x86) sensitivity-curve frame.

    Mirrors :func:`build_sensitivity_curve_payload` but emits the 1.2.9
    8-point layout: ``b5 = CATEGORY_STICK_SENSITIVITY_8POINT`` and eight
    interleaved ``(X, Y)`` pairs at ``b8..b23`` (``b7`` is the stick selector).

    This is dormant capability. Firmware *acceptance* of the 0x86 category is
    unverified (writes succeed at the HID layer but readback was blocked),
    so no ``SettingsService`` method, apply
    coordinator, or Restore-Point path calls it. The legacy 3-point 0x06 path
    remains the sole active sensitivity writer.
    """

    if not isinstance(stick, int) or isinstance(stick, bool):
        raise TypeError(f"stick selector must be an int, got {stick!r}")
    if stick not in (SENSITIVITY_STICK_LEFT, SENSITIVITY_STICK_RIGHT):
        raise NotImplementedError(f"Unsupported sensitivity stick selector: {stick!r}")
    validated = _validate_sensitivity_anchors_8point(anchors)
    return _build_sensitivity_frame(CATEGORY_STICK_SENSITIVITY_8POINT, stick, validated)


def build_left_stick_sensitivity_curve_payload_8point(
    anchors: SensitivityAnchorTuple8,
) -> bytes:
    """Build the dormant left-stick 8-point sensitivity-curve frame."""

    return build_sensitivity_curve_payload_8point(SENSITIVITY_STICK_LEFT, anchors)


def build_right_stick_sensitivity_curve_payload_8point(
    anchors: SensitivityAnchorTuple8,
) -> bytes:
    """Build the dormant right-stick 8-point sensitivity-curve frame."""

    return build_sensitivity_curve_payload_8point(SENSITIVITY_STICK_RIGHT, anchors)


def _decode_sensitivity_curve_8point(
    response: bytes,
) -> Optional[SensitivityAnchorTuple8]:
    """Decode + strictly validate eight ``(X, Y)`` anchors from a cat-0x86 read.

    ``response`` is the raw buffer ``SettingsService._read_response`` returned:
    report ID at ``[0]``, read magic at ``[1:5]``, category at ``[5]``, the
    stick selector at ``[7]``, and the eight pairs at ``[8..23]``. That layout
    is identical to the 0x86 *write* payload because Windows prepends the
    report-ID byte to the 64-byte device frame (``30 55 aa d0 86 00 <stick>
    X1 Y1 ... X8 Y8``), shifting every wire byte up by one.

    Returns ``None`` (never raises) on a short buffer, an out-of-range value,
    or a non-monotonic curve, so callers degrade to the legacy 3-point path.
    Validation mirrors :func:`_validate_sensitivity_anchors_8point`
    (non-decreasing in both axes, every value in ``[0, 100]``); the strictness
    is deliberate — it keeps the capability probe from false-positiving on a
    device that does not actually speak 0x86.
    """

    pairs_start = 8
    needed = pairs_start + SENSITIVITY_ANCHOR_COUNT_8POINT * 2
    if len(response) < needed:
        logger.warning(
            "8-point sensitivity response too short: %d bytes (need >= %d)",
            len(response),
            needed,
        )
        return None

    anchors: list[SensitivityAnchor] = []
    for i in range(SENSITIVITY_ANCHOR_COUNT_8POINT):
        x = response[pairs_start + i * 2]
        y = response[pairs_start + i * 2 + 1]
        if not (SENSITIVITY_VALUE_MIN <= x <= SENSITIVITY_VALUE_MAX):
            logger.warning("8-point sensitivity x out of range at anchor %d: %d", i, x)
            return None
        if not (SENSITIVITY_VALUE_MIN <= y <= SENSITIVITY_VALUE_MAX):
            logger.warning("8-point sensitivity y out of range at anchor %d: %d", i, y)
            return None
        if anchors and (x < anchors[-1].x or y < anchors[-1].y):
            logger.warning(
                "8-point sensitivity not monotonic at anchor %d: (%d, %d) < (%d, %d)",
                i,
                x,
                y,
                anchors[-1].x,
                anchors[-1].y,
            )
            return None
        anchors.append(SensitivityAnchor(x=x, y=y))
    return tuple(anchors)  # type: ignore[return-value]


def _validate_axis_inversion(inversion: object) -> AxisInversion:
    if not isinstance(inversion, AxisInversion):
        raise TypeError(f"inversion must be an AxisInversion instance, got {inversion!r}")
    return inversion


def build_axis_inversion_payload(
    stick_selector: int,
    inversion: AxisInversion,
) -> bytes:
    """Build the captured per-stick axis-inversion feature-report frame."""

    if not isinstance(stick_selector, int) or isinstance(stick_selector, bool):
        raise TypeError(f"stick selector must be an int, got {stick_selector!r}")
    if stick_selector not in (INVERSION_STICK_LEFT, INVERSION_STICK_RIGHT):
        raise NotImplementedError(f"Unsupported inversion stick selector: {stick_selector!r}")
    validated = _validate_axis_inversion(inversion)
    return bytes(
        _new_feature_frame(
            MAGIC_WRITE_PREFIX,
            CATEGORY_STICK_INVERSION,
            INVERSION_SUBCOMMAND,
            stick_selector,
            0x01 if validated.x_inverted else 0x00,
            0x01 if validated.y_inverted else 0x00,
        )
    )


def _validate_trigger_settings(settings: object) -> TriggerSettings:
    if not isinstance(settings, TriggerSettings):
        raise TypeError(f"settings must be a TriggerSettings instance, got {settings!r}")
    range_min = _validate_percent_int(settings.range_min, name="range_min")
    range_max = _validate_percent_int(settings.range_max, name="range_max")
    if range_min > range_max:
        raise ValueError(
            f"range_min must be less than or equal to range_max, got {range_min} > {range_max}"
        )
    if not isinstance(settings.mode, TriggerMode):
        raise TypeError(f"mode must be a TriggerMode value, got {settings.mode!r}")
    return settings


def build_trigger_settings_payload(
    trigger_selector: int,
    settings: TriggerSettings,
) -> bytes:
    """Build the captured per-trigger settings feature-report frame."""

    if not isinstance(trigger_selector, int) or isinstance(trigger_selector, bool):
        raise TypeError(f"trigger selector must be an int, got {trigger_selector!r}")
    if trigger_selector not in (TRIGGER_SELECTOR_LEFT, TRIGGER_SELECTOR_RIGHT):
        raise NotImplementedError(f"Unsupported trigger selector: {trigger_selector!r}")
    validated = _validate_trigger_settings(settings)
    return bytes(
        _new_feature_frame(
            MAGIC_WRITE_PREFIX,
            CATEGORY_TRIGGER_SETTINGS,
            TRIGGER_SUBCOMMAND,
            trigger_selector,
            validated.range_min,
            validated.range_max,
            validated.mode.value,
        )
    )


def _validate_vibration_settings(settings: object) -> VibrationSettings:
    if not isinstance(settings, VibrationSettings):
        raise TypeError(f"settings must be a VibrationSettings instance, got {settings!r}")
    _validate_percent_int(settings.left_grip_strength, name="left_grip_strength")
    _validate_percent_int(settings.right_grip_strength, name="right_grip_strength")
    _validate_percent_int(
        settings.left_trigger_motor_strength,
        name="left_trigger_motor_strength",
    )
    _validate_percent_int(
        settings.right_trigger_motor_strength,
        name="right_trigger_motor_strength",
    )
    if not isinstance(settings.mode, TriggerVibrationMode):
        raise TypeError(f"mode must be a TriggerVibrationMode value, got {settings.mode!r}")
    return settings


def build_vibration_payload(settings: VibrationSettings) -> bytes:
    """Build the captured all-vibration-settings feature-report frame."""

    validated = _validate_vibration_settings(settings)
    return bytes(
        _new_feature_frame(
            MAGIC_WRITE_PREFIX,
            CATEGORY_VIBRATION,
            VIBRATION_SUBCOMMAND,
            validated.left_grip_strength,
            validated.right_grip_strength,
            validated.left_trigger_motor_strength,
            validated.right_trigger_motor_strength,
            validated.mode.value,
        )
    )


def _validate_byte_int(value: object, *, name: str) -> int:
    return _validate_bounded_int(value, name=name, lo=0, hi=255)


def _validate_lighting_settings(settings: object) -> LightingSettings:
    if not isinstance(settings, LightingSettings):
        raise TypeError(f"settings must be a LightingSettings instance, got {settings!r}")
    if type(settings.light_on) is not bool:
        raise TypeError(f"light_on must be a bool, got {settings.light_on!r}")
    if not isinstance(settings.mode, LightingMode):
        raise TypeError(f"mode must be a LightingMode value, got {settings.mode!r}")
    _validate_byte_int(settings.brightness_byte, name="brightness_byte")
    if not isinstance(settings.color, RgbColor):
        raise TypeError(f"color must be an RgbColor instance, got {settings.color!r}")
    _validate_byte_int(settings.color.r, name="r")
    _validate_byte_int(settings.color.g, name="g")
    _validate_byte_int(settings.color.b, name="b")
    return settings


def build_lighting_payload(zone: LightingZone, settings: LightingSettings) -> bytes:
    """Build the captured per-zone lighting feature-report frame.

    ``brightness_byte`` is the raw 0-255 byte captured on the wire. UI percent
    conversion is intentionally left to callers because vendor rounding is not
    fully characterized.
    """

    if not isinstance(zone, LightingZone):
        raise TypeError(f"zone must be a LightingZone value, got {zone!r}")
    validated = _validate_lighting_settings(settings)
    return bytes(
        _new_feature_frame(
            MAGIC_WRITE_PREFIX,
            CATEGORY_LIGHTING,
            LIGHTING_SUBCOMMAND,
            zone.value,
            0x01 if validated.light_on else 0x00,
            validated.mode.value,
            validated.brightness_byte,
            validated.color.r,
            validated.color.g,
            validated.color.b,
        )
    )


class SettingsService:
    """One-shot settings writer for the stock VID_413D MI_02 HID interface."""

    def __init__(
        self,
        *,
        enumerate_paths: Callable[[], list[str]] = enumerate_mi02_hid_paths,
        open_write_handle: Callable[[str], tuple[Optional[int], int]] = (
            _default_open_write_handle
        ),
        open_read_write_handle: Callable[[str], tuple[Optional[int], int]] = (
            _default_open_read_write_handle
        ),
        write_file: Callable[[int, bytes], tuple[bool, int, int]] = _default_write_file,
        read_file: Callable[[int, int, int], bytes] = _default_read_file,
        close_handle: Callable[[int], bool] = _default_close_handle,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        batch_read_budget_s: float = 8.0,
        flush_input: Optional[Callable[[int], bool]] = None,
    ):
        self._enumerate_paths = enumerate_paths
        self._open_write_handle = open_write_handle
        self._open_read_write_handle = open_read_write_handle
        self._write_file = write_file
        self._read_file = read_file
        # Goes with the real reader. A stand-in's handles aren't Windows handles.
        self._flush_input = flush_input or (
            _default_flush_input if read_file is _default_read_file else lambda _handle: True
        )
        self._close_handle = close_handle
        self._clock = clock
        self._sleep = sleep
        # Asked each time something was just opened, before it's used for anything,
        # and again before each later use of that connection: whether that path is
        # the controller the app is showing. The app notices a swap by polling, so
        # what it shows can be seconds behind.
        self.confirm_controller: Optional[Callable[[str], bool]] = None
        # Wall-clock cap for one full get_all_settings batch. Per-read timeouts
        # only bound each getter (~READ_RESPONSE_TIMEOUT_MS); a device that
        # keeps answering with mismatched frames makes every getter burn its
        # full deadline, and the ~30-getter batch (button slots retry up to
        # 3x each) runs synchronously on the UI thread — minutes of freeze
        # without a batch-level cap. 0 or negative disables the budget.
        self._batch_read_budget_s = batch_read_budget_s
        self.last_read_skipped_fields = 0

        self._write_handle: Optional[int] = None
        self._read_write_handle: Optional[int] = None
        self._target_path: Optional[str] = None
        # Latched whenever continuity with the admitted controller can no
        # longer be proved (a disconnect-class I/O failure or a retry that
        # observes another path). While set, this service refuses to bind to
        # ANY controller until stop()/restart explicitly re-admits one.
        self._identity_change_latched: bool = False
        self._last_open_error: Optional[int] = None
        # One lock owns cached-handle swaps and the current synchronous-reader
        # registry. Never hold it around CreateFileW, ReadFile, WriteFile, or a
        # join: those operations may block indefinitely on real hardware.
        self._handle_lock = threading.Lock()
        self._lifecycle_lock = threading.RLock()
        self._operation_local = threading.local()
        self._session_owner = object()
        self._session_generation = 0
        # When it was asked about itself, for each answer that can still come.
        self._info_asked: list[float] = []
        self._active_io_leases: dict[int, int] = {}
        self._retired_io_handles: set[int] = set()
        # A synchronous reader that survives CancelIoEx may require CloseHandle
        # itself to break the kernel wait. Keep its raw value quarantined until
        # the worker exits, but do not close it twice when the lease releases.
        self._forced_closed_io_handles: set[int] = set()
        self._active_reader: threading.Thread | None = None
        # Workers currently inside WriteFile, with the handle each one uses. Each
        # holds its own I/O lease, so its handle is closed only after the kernel
        # call returns. See _has_orphaned_writer_locked for the admission rule.
        self._active_writers: dict[threading.Thread, int] = {}
        # The subset whose deadline passed; the rest are merely in progress.
        self._stuck_writers: set[threading.Thread] = set()
        # The session ended because a write timed out, not because the
        # controller was seen to change. Cleared with the latch by stop().
        self._write_timed_out = False
        # The same for a read that couldn't be cancelled.
        self._read_stranded = False
        self._read_write_generation = 0
        # Cached 8-point (cat 0x86) capability verdict for the current HID
        # connection. None = not yet probed; reset whenever handles are
        # dropped (stop / disconnect) so a different controller re-probes.
        self._supports_8point: Optional[bool] = None
        # The two bytes read after the USB polling rate on the current HID
        # connection, so a write can send them back. None = not read yet.
        self._polling_rate_suffix: Optional[bytes] = None
        # What each button was last read as on the current HID connection, for
        # when a later read fails. Forgotten once this app writes the button.
        self._button_bindings_seen: dict[ButtonSlot, ButtonMapping] = {}
        # Successful writes of each button so far. A read of it that one of them
        # overlapped may have the older value, so it isn't remembered.
        self._button_writes: dict[ButtonSlot, int] = {}
        # The same two for the extra buttons.
        self._paddle_bindings_seen: dict[MacroSlot, BackPaddleBinding] = {}
        self._paddle_writes: dict[MacroSlot, int] = {}
        # When the last setting finished sending. Kept across connections: a
        # quick restart can reach the same controller.
        self._last_setting_sent_at: Optional[float] = None
        # How many times sending part of a setting was begun.
        self._setting_writes_begun = 0
        # The profile every read and write is about. Changing it ends the session,
        # so nothing that began in one profile goes on in another.
        self._profile = 0
        # What each question was last answered with, and how often an answer was
        # a different one than before.
        self._answers: dict[bytes, bytes] = {}
        self._answers_changed = 0
        # Held for one whole setting, including its wait, its retry and every
        # frame of a paddle pair, so two threads can't share one quiet interval.
        # Taken before the lifecycle lock, never while holding it.
        self._setting_send_lock = threading.RLock()

    @property
    def last_setting_sent_at(self) -> Optional[float]:
        """When a setting last went out, to tell whether an earlier read is outdated."""

        return self._last_setting_sent_at

    @property
    def setting_writes_begun(self) -> int:
        """How many times sending part of a setting was begun, finished or not."""

        return self._setting_writes_begun

    @property
    def answers_changed(self) -> int:
        """How many times a setting was read as something else than the time before.

        Once this goes up, something read earlier can be outdated.
        """

        return self._answers_changed

    @property
    def profile(self) -> int:
        """The controller's profile that is being read and changed, from 0."""

        with self._handle_lock:
            return self._profile

    def select_profile(self, profile: int) -> bool:
        """Read and change that profile from here on. Sends nothing.

        The controller goes on using the one it uses; see :meth:`use_profile`.
        Refused, with False, in the middle of an operation.
        """

        _validate_profile(profile)
        if hasattr(self._operation_local, "session_admission"):
            return False
        with self._setting_send_lock, self._lifecycle_lock, self._handle_lock:
            if profile != self._profile:
                self._profile = profile
                self._forget_values_locked()
                self._session_generation += 1
        return True

    @property
    def target_path(self) -> Optional[str]:
        with self._handle_lock:
            return self._target_path

    @property
    def connection_requires_readmission(self) -> bool:
        """Whether continuity was lost and explicit stop/restart is required."""
        with self._handle_lock:
            return self._identity_change_latched

    @property
    def is_started(self) -> bool:
        with self._handle_lock:
            return self._write_handle is not None or self._read_write_handle is not None

    def _admission_is_current_locked(self, admission: _HandleAdmission) -> bool:
        current_handle = (
            self._read_write_handle if admission.read_write else self._write_handle
        )
        return (
            not self._identity_change_latched
            and self._session_generation == admission.generation
            and _mi02_paths_match(self._target_path, admission.target_path)
            and current_handle == admission.handle
        )

    def _current_admission_locked(self, *, read_write: bool) -> Optional[_HandleAdmission]:
        handle = self._read_write_handle if read_write else self._write_handle
        if handle is None or self._target_path is None:
            return None
        return _HandleAdmission(
            handle=handle,
            generation=self._session_generation,
            target_path=self._target_path,
            read_write=read_write,
            profile=self._profile,
        )

    def _admission_is_current(self, admission: _HandleAdmission) -> bool:
        with self._handle_lock:
            return self._admission_is_current_locked(admission)

    def _session_admission_from_handle(
        self,
        admission: _HandleAdmission,
    ) -> ControllerSessionAdmission:
        return ControllerSessionAdmission(
            generation=admission.generation,
            target_path=admission.target_path,
            _owner=self._session_owner,
        )

    def _session_admission_matches_locked(
        self, admission: ControllerSessionAdmission,
    ) -> bool:
        return (
            isinstance(admission, ControllerSessionAdmission)
            and admission._owner is self._session_owner
            and not self._identity_change_latched
            and self._session_generation == admission.generation
            and _mi02_paths_match(self._target_path, admission.target_path)
        )

    def _bound_session_matches_locked(self) -> bool:
        return (
            not hasattr(self._operation_local, "session_admission")
            or self._session_admission_matches_locked(self._operation_local.session_admission)
        )

    def session_admission_matches_cached(
        self, admission: ControllerSessionAdmission,
    ) -> bool:
        """Cheap epoch/owner check for display invalidation, without enumeration."""
        with self._handle_lock:
            return self._session_admission_matches_locked(admission)

    def current_session_admission(self) -> Optional[ControllerSessionAdmission]:
        """The connection that is open now, without opening one or any device I/O."""
        with self._handle_lock:
            admission = self._current_admission_locked(
                read_write=self._read_write_handle is not None
            )
            if admission is None or self._identity_change_latched:
                return None
            return self._session_admission_from_handle(admission)

    def _enumerate_current_target(
        self, target_path: Optional[str], generation: int,
    ) -> Optional[list[str]]:
        """Prove an admitted endpoint is still unique, present and the one on screen.

        Caller holds the lifecycle lock, never the handle lock. A failed fresh
        observation invalidates the session, even if cached handles still work.
        """
        try:
            paths = self._enumerate_paths()
        except Exception:
            logger.warning("Could not enumerate current MI_02 endpoints", exc_info=True)
            paths = []
        with self._handle_lock:
            if (
                self._identity_change_latched
                or self._session_generation != generation
                or not _mi02_paths_match(self._target_path, target_path)
            ):
                return None
        if target_path is not None and (
            _mi02_paths_are_ambiguous(paths)
            or not any(_mi02_paths_match(path, target_path) for path in _unique_mi02_paths(paths))
            or not self._is_expected_controller(target_path)
        ):
            self._latch_identity_change(
                None, expected_generation=generation, expected_target_path=target_path,
            )
            return None
        return paths

    def session_admission_is_current(
        self,
        admission: ControllerSessionAdmission,
    ) -> bool:
        with self._lifecycle_lock:
            with self._handle_lock:
                if not self._session_admission_matches_locked(admission):
                    return False
            if self._enumerate_current_target(admission.target_path, admission.generation) is None:
                return False
            return self.session_admission_matches_cached(admission)

    def admit_read_batch(self) -> Optional[ControllerSessionAdmission]:
        admission = self._ensure_read_write_admission()
        if admission is None:
            return None
        return self._session_admission_from_handle(admission)

    def admit_write_operation(self) -> Optional[ControllerSessionAdmission]:
        result = self._ensure_handle()
        if result.admission is None:
            return None
        return self._session_admission_from_handle(result.admission)

    def run_session_operation(
        self,
        admission: ControllerSessionAdmission,
        callback: Callable[[], _R],
    ) -> _R:
        """Bind every read/write admission to one service-owned session token.

        Preserve an outer binding when a coordinator nests another operation.
        A stale outer operation must never admit a replacement in that gap.
        """
        missing = object()
        previous = getattr(self._operation_local, "session_admission", missing)
        if previous is missing:
            self._operation_local.session_admission = admission
        try:
            return callback()
        finally:
            if previous is missing:
                del self._operation_local.session_admission

    def run_write_operation(
        self,
        admission: ControllerSessionAdmission,
        callback: Callable[[], _R],
    ) -> _R:
        """Compatibility entrypoint; write coordinators honor outer read bindings."""
        return self.run_session_operation(admission, callback)

    def _acquire_io_lease(self, admission: _HandleAdmission) -> bool:
        # Serialize admission with stop/latch invalidation. The lock is held
        # through fresh endpoint validation and bookkeeping, never native I/O.
        with self._lifecycle_lock:
            with self._handle_lock:
                if not self._admission_is_current_locked(admission):
                    return False
                if not self._bound_session_matches_locked():
                    return False
            if self._enumerate_current_target(admission.target_path, admission.generation) is None:
                return False
            with self._handle_lock:
                if not self._admission_is_current_locked(admission):
                    return False
                self._active_io_leases[admission.handle] = (
                    self._active_io_leases.get(admission.handle, 0) + 1
                )
                return True

    def _release_io_lease(self, handle: int) -> None:
        close_retired = False
        with self._handle_lock:
            leases = self._active_io_leases.get(handle, 0)
            if leases <= 1:
                self._active_io_leases.pop(handle, None)
                if handle in self._retired_io_handles:
                    self._retired_io_handles.remove(handle)
                    if handle in self._forced_closed_io_handles:
                        self._forced_closed_io_handles.remove(handle)
                    else:
                        close_retired = True
            else:
                self._active_io_leases[handle] = leases - 1
        if close_retired:
            self._close_handles([handle], self._close_handle)

    def _retire_or_close_handles(
        self,
        handles: list[int],
        *,
        force_close: set[int] | None = None,
    ) -> None:
        force_close = force_close or set()
        close_now: list[int] = []
        with self._handle_lock:
            for handle in handles:
                if self._active_io_leases.get(handle, 0) > 0:
                    self._retired_io_handles.add(handle)
                    if handle in force_close:
                        self._forced_closed_io_handles.add(handle)
                        close_now.append(handle)
                else:
                    close_now.append(handle)
        self._close_handles(close_now, self._close_handle)

    def _writer_started(
        self, writer: threading.Thread, admission: _HandleAdmission
    ) -> bool:
        """Register a write, or refuse it if its session has already ended.

        stop() can run after the caller took its lease. Checking and registering
        under one lock leaves no gap: either the write is refused here, or the
        admission rule below sees it and keeps a replacement handle from opening.
        """

        handle = admission.handle
        with self._handle_lock:
            if not self._admission_is_current_locked(admission):
                return False
            self._active_io_leases[handle] = self._active_io_leases.get(handle, 0) + 1
            self._active_writers[writer] = handle
            self._setting_writes_begun += not admission.read_write
            return True

    def _writer_finished(
        self, writer: threading.Thread, admission: _HandleAdmission
    ) -> None:
        handle = admission.handle
        # First: a write can finish after its caller gave up or the session was
        # stopped, and the next session must still keep its distance from it.
        self._note_setting_sent(admission)
        # Release (which may close the retired handle) before unregistering, so a
        # replacement handle never overlaps the old one.
        self._release_io_lease(handle)
        with self._handle_lock:
            self._active_writers.pop(writer, None)
            self._stuck_writers.discard(writer)

    def _note_setting_sent(self, admission: _HandleAdmission) -> None:
        """Start the quiet interval. Read queries use the read/write handle."""

        if not admission.read_write:
            self._last_setting_sent_at = self._clock()

    def _has_orphaned_writer_locked(self) -> bool:
        """Whether a write is still pending on a handle already retired.

        Its report could still land, after newer traffic, so no replacement
        handle may open until it returns.
        """

        cached = (self._write_handle, self._read_write_handle)
        return any(handle not in cached for handle in self._active_writers.values())

    @property
    def write_timed_out(self) -> bool:
        """Whether a write the controller never took ended or still blocks the session."""

        with self._handle_lock:
            return self._write_timed_out_locked()

    @property
    def stopped_answering(self) -> bool:
        """Whether the session ended because the controller went silent, not because it changed."""

        with self._handle_lock:
            return self._write_timed_out_locked() or self._read_stranded

    def _write_timed_out_locked(self) -> bool:
        return self._write_timed_out or bool(self._stuck_writers)

    def _refused_admission_locked(self, outcome: WriteOutcome) -> _EnsureHandleResult:
        """Refuse a handle, keeping a write timeout as the reported reason."""

        return _EnsureHandleResult(
            outcome=outcome,
            error_code=ERROR_WRITE_TIMEOUT if self._write_timed_out_locked() else None,
        )

    def _dispatch_write(
        self, admission: _HandleAdmission, payload: bytes
    ) -> tuple[bool, int, int]:
        handle = admission.handle
        if self._write_file is not _default_write_file:
            self._setting_writes_begun += not admission.read_write
            try:
                return self._write_file(handle, payload)
            finally:
                self._note_setting_sent(admission)
        return _default_write_file(
            handle,
            payload,
            on_writer_started=lambda writer: self._writer_started(writer, admission),
            on_writer_finished=lambda writer: self._writer_finished(writer, admission),
        )

    def _register_active_reader(
        self,
        reader: threading.Thread,
        handle: int,
        generation: int | None,
    ) -> bool:
        """Record the default reader only while it belongs to this handle generation."""

        if generation is None or not reader.is_alive():
            return False
        with self._handle_lock:
            if (
                self._read_write_handle == handle
                and self._read_write_generation == generation
            ):
                # Keep the generation on the thread, rather than another service
                # field, so the registry remains one ref + one counter + one lock.
                setattr(reader, "_settings_service_generation", generation)
                self._active_reader = reader
                return True
        return False

    def _clear_active_reader(self, reader: threading.Thread) -> None:
        with self._handle_lock:
            if self._active_reader is reader:
                self._active_reader = None

    def _read_generation_for_handle(self, handle: int) -> int | None:
        with self._handle_lock:
            if self._read_write_handle != handle:
                return None
            return self._read_write_generation

    def _current_reader_locked(self) -> tuple[int, threading.Thread] | None:
        reader = self._active_reader
        handle = self._read_write_handle
        if reader is None or handle is None:
            return None
        if getattr(reader, "_settings_service_generation", None) != self._read_write_generation:
            return None
        return handle, reader

    @staticmethod
    def _close_handles(handles: list[int], close_handle: Callable[[int], bool]) -> None:
        for handle in handles:
            try:
                close_handle(handle)
            except Exception:  # pragma: no cover - best-effort cleanup
                logger.debug("close_handle(%s) raised", handle, exc_info=True)

    def _reap_reader_before_close(
        self,
        current: tuple[int, threading.Thread] | None,
    ) -> set[int]:
        if current is None:
            return set()
        handle, reader = current
        if not reader.is_alive():
            return set()

        deadline = time.monotonic() + STOP_READER_REAP_TIMEOUT_S
        try:
            kernel32 = _Win32.kernel32()
        except (OSError, AttributeError):  # pragma: no cover - non-Windows fallback
            logger.warning("SettingsService could not bind CancelIoEx while stopping active reader")
        else:
            cancel_succeeded, cancel_error = _cancel_io_ex_with_error(kernel32, handle)
            logger.debug(
                "SettingsService stop CancelIoEx(handle=%s) returned %s (Win32 err %s)",
                handle,
                cancel_succeeded,
                cancel_error,
            )

        remaining_s = max(0.0, deadline - time.monotonic())
        try:
            reader.join(timeout=remaining_s)
        except RuntimeError:  # pragma: no cover - reader registration follows start()
            logger.debug("SettingsService reader was not joinable during stop", exc_info=True)
        if reader.is_alive():
            logger.warning(
                "SettingsService reader for handle %s survived %.0fms stop reap; closing handle",
                handle,
                STOP_READER_REAP_TIMEOUT_S * 1000,
            )
            return {handle}
        return set()

    def _forget_values_locked(self) -> None:
        """Drop what was read, which is about one connection and one profile."""

        self._polling_rate_suffix = None
        self._button_bindings_seen = {}
        self._paddle_bindings_seen = {}
        self._doubt_missing_8point_locked()

    def doubt_missing_8point(self) -> None:
        """Let a controller that showed no 8-point curve be asked again.

        It can also have missed the questions. One that did show a curve has them.
        Whatever reads all settings calls this first.
        """

        with self._handle_lock:
            self._doubt_missing_8point_locked()

    def _doubt_missing_8point_locked(self) -> None:
        if not self._supports_8point:
            self._supports_8point = None

    def _clear_all_cached_handles_locked(self) -> list[int]:
        """Null cached handles while holding ``_handle_lock`` and return close work."""

        handles: list[int] = []
        if self._write_handle is not None:
            handles.append(self._write_handle)
        if (
            self._read_write_handle is not None
            and self._read_write_handle not in handles
        ):
            handles.append(self._read_write_handle)
        self._write_handle = None
        self._read_write_handle = None
        self._target_path = None
        self._last_open_error = None
        self._supports_8point = None
        self._forget_values_locked()
        # Also advance when no handle is cached: an opener that already released
        # the lock must see stop/invalidation and discard its candidate instead
        # of resurrecting a field after shutdown.
        self._read_write_generation += 1
        self._session_generation += 1
        return handles

    def start(self) -> SetPollingRateOutcome:
        """Open and cache the MI_02 write handle if needed."""

        return self._ensure_handle().outcome

    def stop(self) -> None:
        """Reap a current reader, then null and close cached MI_02 handles."""

        with self._lifecycle_lock:
            with self._handle_lock:
                # Invalidate first, in the same critical section as the reader
                # snapshot. A newly dispatched reader now fails registration;
                # an already registered one is exactly the snapshot reaped
                # below. No reader can appear in a reap-then-clear gap.
                self._identity_change_latched = False
                self._write_timed_out = False
                self._read_stranded = False
                current_reader = self._current_reader_locked()
                handles = self._clear_all_cached_handles_locked()
            force_close = self._reap_reader_before_close(current_reader)
            self._retire_or_close_handles(handles, force_close=force_close)

    def _latch_identity_change(
        self,
        replacement_handle: Optional[int],
        *,
        expected_generation: Optional[int] = None,
        expected_target_path: Optional[str] = None,
        expected_handle: Optional[int] = None,
        require_write_handle_absent: bool = False,
        write_timed_out: bool = False,
    ) -> bool:
        """Discard untrusted handles and stop binding after identity continuity is lost.

        Called immediately on a disconnect-class I/O failure, before any retry
        or re-enumeration, and defensively if a concurrent retry observes a
        different target path. Two things must happen and neither is sufficient
        alone: cached/replacement handles are dropped so no later field finds
        one, and the latch is set so no later field can enumerate a replacement.

        Deliberately cleared ONLY by :meth:`stop`; disconnect handling must keep
        it set until the application admits a fresh controller-presence session.
        The production presence lifecycle calls ``stop()`` on an observed
        reconnect (or after an in-flight HID job drains), so recovery re-admits
        the controller without weakening the current write burst's boundary.
        """

        def _preconditions_hold_locked() -> bool:
            return expected_generation is None or not (
                self._session_generation != expected_generation
                or not _mi02_paths_match(self._target_path, expected_target_path)
                or (
                    expected_handle is not None
                    and expected_handle
                    not in (self._write_handle, self._read_write_handle)
                )
                or (require_write_handle_absent and self._write_handle is not None)
            )

        with self._lifecycle_lock:
            with self._handle_lock:
                if not _preconditions_hold_locked():
                    return False
                self._identity_change_latched = True
                self._write_timed_out = write_timed_out
                current_reader = self._current_reader_locked()
                handles = self._clear_all_cached_handles_locked()
                if replacement_handle is not None and replacement_handle not in handles:
                    handles.append(replacement_handle)
            force_close = self._reap_reader_before_close(current_reader)
            self._retire_or_close_handles(handles, force_close=force_close)
            return True

    def _poison_read_write_handle(
        self,
        admission: _HandleAdmission,
        *,
        cancel_error: int | None,
    ) -> None:
        """Drop the timed-out read handle before attempting its final close."""

        with self._lifecycle_lock:
            with self._handle_lock:
                if not self._admission_is_current_locked(admission):
                    return
                # A reader that survived cancellation must both invalidate the
                # session and break the kernel wait. Latching prevents refresh
                # from accumulating replacements; forced close breaks the
                # circular wait while the raw value remains quarantined by its
                # outstanding lease until the worker actually exits.
                self._identity_change_latched = True
                self._read_stranded = True
                handles = self._clear_all_cached_handles_locked()
            self._retire_or_close_handles(
                handles,
                force_close={admission.handle},
            )

        logger.warning(
            "poisoning SettingsService read+write handle after unreaped HID read "
            "(CancelIoEx Win32 err %s)",
            cancel_error,
        )
        logger.warning("SettingsService latched until explicit stop after unreaped HID read")

    def _write_payload(
        self,
        admission: _HandleAdmission,
        payload: bytes,
        *,
        context: str = "payload",
        asks: bool = False,
    ) -> tuple[bool, int, int]:
        """Send ``payload``. ``asks`` means that it's a question, and the answer is read next."""

        if not self._acquire_io_lease(admission):
            return False, ERROR_DEVICE_NOT_CONNECTED, 0

        payload = _addressed(payload, admission.profile)
        try:
            # An answer that came too late looks the same as the one to the next
            # question, and can be from before a change. So forget it first.
            if asks and not self._flush_input(admission.handle):
                logger.debug("could not drop old input reports before a read query")
            ok, err, bytes_written = self._dispatch_write(admission, payload)
            if err == ERROR_WRITE_TIMEOUT:
                with self._handle_lock:
                    self._stuck_writers.update(
                        writer
                        for writer, handle in self._active_writers.items()
                        if handle == admission.handle
                    )
            if not self._admission_is_current(admission):
                # The leased handle could not be reused, so any bytes stayed on
                # the originally admitted controller. Still abstain from an OK:
                # the lifecycle reset means this caller can no longer attribute
                # completion to its current session. A timeout stays one: that
                # write may still finish.
                stale = err if err == ERROR_WRITE_TIMEOUT else ERROR_DEVICE_NOT_CONNECTED
                return False, stale, bytes_written
            if ok and bytes_written != len(payload):
                logger.warning(
                    "SettingsService short write for %s: wrote %s of %s bytes",
                    context,
                    bytes_written,
                    len(payload),
                )
                ok = False
                err = SHORT_WRITE_ERROR_CODE
            if not ok and _is_disconnect_win32_error(err):
                # A disconnect destroys the identity proof for this user operation.
                # Latch before returning so neither the built-in retry nor a later
                # field in an Apply/Restore/Safe Import burst can enumerate a
                # replacement controller and replay the admitted payload there.
                latched = self._latch_identity_change(
                    None,
                    expected_generation=admission.generation,
                    expected_target_path=admission.target_path,
                    expected_handle=admission.handle,
                    write_timed_out=err == ERROR_WRITE_TIMEOUT,
                )
                if latched:
                    logger.info(
                        "latched SettingsService after WriteFile %s for %s "
                        "(Win32 err %s)",
                        "timeout" if err == ERROR_WRITE_TIMEOUT else "disconnect",
                        context,
                        err,
                    )
            return ok, err, bytes_written
        finally:
            self._release_io_lease(admission.handle)

    def _write_payload_with_retry(
        self,
        admission: _HandleAdmission,
        payload: bytes,
        *,
        context: str,
        same_setting: bool = False,
    ) -> _WritePayloadResult:
        """Send one setting frame, retrying once if ``WriteFile`` fails.

        Waits out ``WRITE_QUIET_S`` since the previous setting first.
        ``same_setting`` marks a later frame of a multi-frame setting, which
        follows directly.
        """

        with self._setting_send_lock:
            begun = self._setting_writes_begun
            result = self._write_payload_with_retry_locked(
                admission, payload, context=context, same_setting=same_setting
            )
            sent = self._setting_writes_begun != begun
            return replace(
                result,
                sent=sent,
                unknown=sent
                and not result.ok
                and (
                    result.err == ERROR_WRITE_TIMEOUT
                    # All of it went out, but the connection ended meanwhile.
                    or result.bytes_written == len(payload)
                ),
            )

    def _write_payload_with_retry_locked(
        self,
        admission: _HandleAdmission,
        payload: bytes,
        *,
        context: str,
        same_setting: bool,
    ) -> _WritePayloadResult:
        if not same_setting and self._last_setting_sent_at is not None:
            wait_s = WRITE_QUIET_S - (self._clock() - self._last_setting_sent_at)
            if wait_s > 0:
                self._sleep(wait_s)
        # After the wait, so a controller swapped meanwhile is still refused.
        if admission.read_write or not self._admission_is_current(admission):
            return _WritePayloadResult(
                ok=False,
                err=ERROR_DEVICE_NOT_CONNECTED,
                bytes_written=0,
                retried=False,
            )

        ok, err, bytes_written = self._write_payload(
            admission,
            payload,
            context=context,
        )
        if ok:
            return _WritePayloadResult(
                ok=True,
                err=err,
                bytes_written=bytes_written,
                retried=False,
            )

        if _is_disconnect_win32_error(err):
            logger.warning(
                "SettingsService refusing to retry %s after %s "
                "(Win32 err %s); a fresh controller-presence binding is required.",
                context,
                "timeout" if err == ERROR_WRITE_TIMEOUT else "disconnect",
                err,
            )
            return _WritePayloadResult(
                ok=False,
                err=err,
                bytes_written=bytes_written,
                retried=False,
            )

        if not self._admission_is_current(admission):
            logger.warning(
                "SettingsService refusing to retry %s after controller lifecycle "
                "or target transition (Win32 err %s)",
                context,
                err,
            )
            return _WritePayloadResult(
                ok=False,
                err=err,
                bytes_written=bytes_written,
                retried=False,
            )

        logger.info(
            "SettingsService write failed for %s (Win32 err %s); retrying once",
            context,
            err,
        )
        self._sleep(WRITE_RETRY_DELAY_S)

        if not self._admission_is_current(admission):
            return _WritePayloadResult(
                ok=False,
                err=err,
                bytes_written=bytes_written,
                retried=False,
            )

        retry_ok, retry_err, retry_bytes_written = self._write_payload(
            admission,
            payload,
            context=context,
        )
        return _WritePayloadResult(
            ok=retry_ok,
            err=retry_err,
            bytes_written=retry_bytes_written,
            retried=True,
        )

    def _execute_write_admitted(
        self,
        payload: bytes,
        *,
        context: str,
        make_result: Callable[..., _R],
        required_admission: Optional[_HandleAdmission] = None,
    ) -> tuple[_R, Optional[_HandleAdmission]]:
        """Shared ensure-handle -> write-with-retry scaffold for ``set_*`` writers.

        ``make_result`` (typically a ``functools.partial`` of the feature's result
        dataclass) receives keyword arguments ``outcome``, ``error_code``,
        ``bytes_written``, ``payload_hex`` and ``elapsed_ms``. Feature-specific
        validation and payload building run in the caller, before any Win32 seam.
        """

        start_ts = self._clock()
        if required_admission is None:
            handle_result = self._ensure_handle()
        else:
            handle_result = _EnsureHandleResult(
                outcome=WriteOutcome.OK,
                handle=required_admission.handle,
                target_path=required_admission.target_path,
                admission=required_admission,
            )
        if (
            handle_result.outcome != WriteOutcome.OK
            or handle_result.handle is None
            or handle_result.admission is None
        ):
            outcome = handle_result.outcome
            if outcome not in (
                WriteOutcome.DEVICE_NOT_FOUND,
                WriteOutcome.AMBIGUOUS_DEVICE,
            ):
                outcome = WriteOutcome.OPEN_FAILED
            error_code: Optional[int] = handle_result.error_code
            bytes_written: Optional[int] = None
        else:
            payload = _addressed(payload, handle_result.admission.profile)
            write_result = self._write_payload_with_retry(
                handle_result.admission,
                payload,
                context=context,
            )
            if not write_result.ok:
                outcome = _unsuccessful(write_result.sent, write_result.unknown)
                error_code = write_result.err
            else:
                outcome = WriteOutcome.OK_WITH_RETRY if write_result.retried else WriteOutcome.OK
                error_code = None
            bytes_written = write_result.bytes_written

        result = make_result(
            outcome=outcome,
            error_code=error_code,
            bytes_written=bytes_written,
            payload_hex=payload.hex(),
            elapsed_ms=round((self._clock() - start_ts) * 1000),
        )
        return result, handle_result.admission

    def _execute_write(
        self,
        payload: bytes,
        *,
        context: str,
        make_result: Callable[..., _R],
    ) -> _R:
        result, _admission = self._execute_write_admitted(
            payload,
            context=context,
            make_result=make_result,
        )
        return result

    def read_info(self, *, quick: bool = False) -> Optional[ControllerInfo]:
        """Ask the controller for its firmware version and the profile in use.

        ``quick`` asks once and doesn't wait long, for a look in the background.
        """

        query = build_read_query_payload(CATEGORY_INFO)
        for attempt in range(1 if quick else INFO_READ_ATTEMPTS):
            if attempt:
                self._sleep(BUTTON_BINDING_READ_RETRY_DELAY_S)
            try:
                info = self._ask_for_info(
                    query, QUICK_INFO_TIMEOUT_MS if quick else READ_RESPONSE_TIMEOUT_MS
                )
            except ControllerNotAcceptingWritesError:
                raise
            except (OSError, SettingsServiceError) as exc:  # OSError: no reply in time.
                logger.warning("read_info: %s", exc)
                continue
            if info is not None:
                return info
        return None

    def _ask_for_info(self, query: bytes, timeout_ms: int) -> Optional[ControllerInfo]:
        """One answer, or the one that enough answers agree on.

        An answer doesn't say which question it belongs to. Those that didn't come
        in time can still turn up instead of the next one, and be from before a
        switch. So with n of them about, it takes n + 1 that say the same.
        """

        if self._ensure_read_write_admission() is None:
            raise SettingsServiceError("could not open read+write MI_02 handle")
        self._info_asked = [
            asked for asked in self._info_asked if self._clock() - asked < INFO_ANSWER_MAY_COME_S
        ]
        stale = len(self._info_asked)
        answers: list[ControllerInfo] = []
        for _ in range(2 * stale + 1):
            self._info_asked.append(self._clock())
            response = self._read_response(
                query, expected_cat=CATEGORY_INFO, timeout_ms=timeout_ms, min_length=11
            )
            # If it's the answer to the first of them, the one to the last still comes.
            self._info_asked.pop(0)
            answers.append(
                ControllerInfo(
                    firmware_version=f"{response[8]}.{response[9] * 10 + response[10]:02d}",
                    profile_in_use=response[6] if response[6] < CONTROLLER_PROFILES else None,
                )
            )
            if answers.count(answers[-1]) > stale:
                return answers[-1]
        return None

    def use_profile(self, profile: int) -> UseProfileResult:
        """Make the controller use that profile, and ask it whether it does."""

        payload = bytes(
            _new_feature_frame(MAGIC_WRITE_PREFIX, CATEGORY_INFO, _validate_profile(profile))
        )
        result, admission = self._execute_write_admitted(
            payload,
            context=f"use_profile:{profile}",
            make_result=partial(UseProfileResult, profile=profile),
        )
        if admission is None or result.outcome not in (WriteOutcome.OK, WriteOutcome.OK_WITH_RETRY):
            return result

        def _asked() -> Optional[int]:
            # Only the last answer counts: an earlier one can be from before it switched.
            in_use = None
            for _ in range(PROFILE_SWITCH_READ_ATTEMPTS):
                self._sleep(WRITE_QUIET_S)
                try:
                    info = self.read_info()
                except ControllerNotAcceptingWritesError:
                    return None
                in_use = None if info is None else info.profile_in_use
                if in_use == profile:
                    break
            return in_use

        in_use = self.run_session_operation(
            self._session_admission_from_handle(admission), _asked
        )
        return replace(
            result,
            in_use=in_use,
            outcome=result.outcome if in_use in (profile, None) else WriteOutcome.VERIFY_FAILED,
        )

    def set_polling_rate(self, rate: PollingRate) -> SetPollingRateResult:
        """Write the USB polling rate and leave the two bytes stored after it alone.

        One message sets all three, so the other two are sent back as this
        connection last read them, reading them first if it hasn't yet. If they
        can't be read, nothing is sent: guessing would silently change them.
        """

        build_polling_rate_payload(rate)  # Refuse a bad rate before any I/O.
        start_ts = self._clock()
        handle_result = self._ensure_handle()
        outcome, error_code = handle_result.outcome, handle_result.error_code
        admission, suffix = handle_result.admission, None
        if admission is not None:
            outcome = WriteOutcome.NOT_SENT
            suffix, error_code = self._polling_rate_suffix_for(admission)
        if suffix is None:
            logger.warning("polling_rate:%s not sent: %s", rate.name, outcome.value)
            return SetPollingRateResult(
                outcome=outcome,
                rate=rate,
                error_code=error_code,
                bytes_written=None,
                payload_hex=None,
                elapsed_ms=round((self._clock() - start_ts) * 1000),
            )
        # The same admission the bytes were checked against: if the controller is
        # swapped from here on, the write is refused instead of reaching the new one.
        result, _admission = self._execute_write_admitted(
            build_polling_rate_payload(rate, suffix),
            context=f"polling_rate:{rate.name}",
            make_result=partial(SetPollingRateResult, rate=rate),
            required_admission=admission,
        )
        return replace(result, elapsed_ms=round((self._clock() - start_ts) * 1000))

    def _polling_rate_suffix_for(
        self, admission: _HandleAdmission
    ) -> tuple[Optional[bytes], Optional[int]]:
        """The bytes stored after the USB rate on this very connection, or an error code."""

        for may_read in (True, False):
            with self._handle_lock:
                if not self._admission_is_current_locked(admission):
                    return None, (
                        ERROR_WRITE_TIMEOUT
                        if self._write_timed_out_locked()
                        else ERROR_DEVICE_NOT_CONNECTED
                    )
                if self._polling_rate_suffix is not None:
                    return self._polling_rate_suffix, None
            if may_read:
                try:
                    self.get_polling_rate()
                except OSError as exc:  # Includes TimeoutError: no reply in time.
                    logger.warning("could not read the polling rate first: %s", exc)
        return None, None

    def glance(self, profile: int) -> ControllerSnapshot:
        """The few settings that tell profiles apart, of any of them. Selects nothing.

        It stops at the first one that can't be read.
        """

        seen = empty_controller_snapshot()
        for name, read in (
            ("step_size", self.get_step_size),
            ("deadzones", self.get_deadzones),
            ("polling_rate", self.get_polling_rate),
        ):
            value = read(profile=profile)
            if value is None:
                break
            seen = replace(seen, **{name: value})
        return seen

    def get_polling_rate(self, *, profile: Optional[int] = None) -> Optional[PollingRate]:
        """Read the controller's current polling-rate selector."""

        try:
            query = build_read_query_payload(CATEGORY_POLLING_RATE, POLLING_RATE_SUBCOMMAND)
            with self._handle_lock:
                session = self._session_generation
            response = self._read_response(
                query, expected_cat=CATEGORY_POLLING_RATE, min_length=10, profile=profile
            )
            with self._handle_lock:
                # A reply from an ended connection must not reach the next one, and
                # neither may one about another profile.
                if session == self._session_generation and profile is None:
                    self._polling_rate_suffix = bytes(response[8:10])
            rate_byte = response[7]
            try:
                return PollingRate(rate_byte)
            except ValueError:
                logger.warning("unknown polling rate byte: 0x%02x", rate_byte)
                return None
        except SettingsServiceError as exc:
            logger.warning("get_polling_rate failed: %s", exc)
            return None

    def set_step_size(self, value: int) -> SetStepSizeResult:
        """Write the joystick step-size feature report (cat 0x0D byte 7 + LE16 echo)."""

        return self._execute_write(
            build_step_size_payload(value),
            context=f"step_size:{value}",
            make_result=partial(SetStepSizeResult, value=value),
        )

    def _write_and_verify(
        self,
        payload: bytes,
        *,
        context: str,
        make_result: Callable[..., _R],
        read_back: Callable[[], object],
        expected: object,
        log_target: str,
        exhausted_label: str,
        read_method_name: str,
        attempts: int,
        settle_s: float,
    ) -> _R:
        """Shared write -> settle -> read-back -> retry loop for verified setters.

        Preserves controller-session admission continuity across every attempt,
        treats read-back errors/``None`` as inconclusive (degrading to
        ``verify_inconclusive=True`` rather than a false ``VERIFY_FAILED``), and
        stamps ``WriteOutcome.VERIFY_FAILED`` only on a confirmed read-back
        mismatch once ``attempts`` are exhausted.
        """

        attempts = max(1, int(attempts))
        last_result: Optional[_R] = None
        operation_admission: Optional[_HandleAdmission] = None
        saw_confirmed_mismatch = False

        for attempt in range(attempts):
            if (
                last_result is not None
                and (
                    operation_admission is None
                    or not self._admission_is_current(operation_admission)
                )
            ):
                logger.warning(
                    "%s verify stopped before rewrite: controller target "
                    "continuity was lost; returning the successful write as unverified",
                    log_target,
                )
                return replace(last_result, verify_inconclusive=True)
            result, write_admission = self._execute_write_admitted(
                payload,
                context=context,
                make_result=make_result,
                required_admission=operation_admission,
            )
            if result.outcome == WriteOutcome.NOT_SENT and last_result is not None:
                # The earlier attempt did go out, and nobody knows what came of it.
                return replace(last_result, verify_inconclusive=True)
            last_result = result
            # What was read back before is about an earlier attempt, not this one.
            saw_confirmed_mismatch = False
            # There is nothing to read back after a write that didn't succeed.
            if result.outcome not in (WriteOutcome.OK, WriteOutcome.OK_WITH_RETRY):
                return result
            if operation_admission is None:
                operation_admission = write_admission
            if (
                operation_admission is None
                or not self._admission_is_current(operation_admission)
            ):
                return replace(result, verify_inconclusive=True)

            # Settle so the firmware leaves its post-write quiet window before we
            # read back; rides the injected sleep seam (no real sleep in tests).
            self._sleep(settle_s)
            if not self._admission_is_current(operation_admission):
                return replace(result, verify_inconclusive=True)

            try:
                readback = read_back()
            except (SettingsServiceError, OSError) as exc:
                logger.warning(
                    "%s verify read-back failed (attempt %d/%d): %s; "
                    "write succeeded -- will degrade to unverified if unresolved",
                    log_target,
                    attempt + 1,
                    attempts,
                    exc,
                )
                if not self._admission_is_current(operation_admission):
                    return replace(result, verify_inconclusive=True)
                continue

            if not self._admission_is_current(operation_admission):
                return replace(result, verify_inconclusive=True)
            if readback == expected:
                # Committed. Preserve the real write outcome (OK / OK_WITH_RETRY).
                return result
            if readback is None:
                # No usable read-back (a graceful read failure that collapsed to
                # ``None``, or an out-of-range/unknown byte). Inconclusive -- NOT
                # a confirmed wrong value -- so degrade rather than paint a false
                # VERIFY_FAILED.
                logger.warning(
                    "%s verify read-back inconclusive (attempt %d/%d): "
                    "%s returned None; write succeeded",
                    log_target,
                    attempt + 1,
                    attempts,
                    read_method_name,
                )
                if not self._admission_is_current(operation_admission):
                    return replace(result, verify_inconclusive=True)
                continue

            # CONFIRMED mismatch: the read SUCCEEDED and returned a different
            # value. Retry, and if it's still so after the last one, surface
            # VERIFY_FAILED.
            saw_confirmed_mismatch = True
            logger.warning(
                "%s verify mismatch (attempt %d/%d): wrote %r, device read %r",
                log_target,
                attempt + 1,
                attempts,
                expected,
                readback,
            )

        # Budget exhausted. ``last_result`` is always set (attempts >= 1) and its
        # outcome was a write success on the final pass.
        if saw_confirmed_mismatch:
            logger.error(
                "%s never committed after %d verified write attempts",
                exhausted_label,
                attempts,
            )
            return replace(last_result, outcome=WriteOutcome.VERIFY_FAILED)

        logger.warning(
            "%s written but could not be read back to verify after %d "
            "attempt(s); returning the unverified write result (%s)",
            exhausted_label,
            attempts,
            getattr(last_result.outcome, "name", last_result.outcome),
        )
        return replace(last_result, verify_inconclusive=True)

    def set_step_size_verified(
        self,
        value: int,
        attempts: int = STEP_SIZE_VERIFY_ATTEMPTS,
        settle_s: float = STEP_SIZE_VERIFY_SETTLE_S,
    ) -> SetStepSizeResult:
        """Write step_size and confirm the device actually committed it.

        Sometimes ``WriteFile`` returns OK and a later read still gives another
        value, such as the lowest one (1). ``set_step_size`` alone cannot tell
        that from a write the controller kept. This setter writes via
        ``set_step_size``, settles, reads back with ``get_step_size``, and
        re-writes on a mismatch up to ``attempts`` times. It returns the
        verified-success ``SetStepSizeResult`` (outcome ``OK`` / ``OK_WITH_RETRY``
        from the committing write) or, once the budget is exhausted, the last
        write result re-stamped with ``WriteOutcome.VERIFY_FAILED`` so the apply /
        live-write plumbing surfaces "not committed" instead of a false success.

        The read-back itself can FAIL on real hardware -- a HID read timeout
        (``TimeoutError``) or a raw ``ReadFile`` ``OSError``. That is never
        allowed to escape (it once crashed the app from the live slider path),
        and it is NOT treated as a failed verify: the write succeeded, the read
        just could not be read. Such an attempt logs a warning and retries; if
        the whole budget is exhausted with ONLY read-back failures (the device
        never once read back a *different* value), the setter DEGRADES to the
        underlying write's ``OK`` / ``OK_WITH_RETRY`` result with
        ``verify_inconclusive=True`` so a verified write is never worse than a
        plain one. ``VERIFY_FAILED`` is reserved for a CONFIRMED mismatch -- a
        successful read after the last attempt that returned a different value.

        Mirrors the read-side retry precedent in ``get_button_binding`` and the
        write-side ``_write_payload_with_retry``: the verify loop only costs a
        re-write when the readback disagrees. A write-layer failure (device gone,
        open/write error) is returned immediately and unwrapped -- there is
        nothing to verify, and it carries its own actionable outcome.
        """

        payload = build_step_size_payload(value)
        return self._write_and_verify(
            payload,
            context=f"step_size:{value}",
            make_result=partial(SetStepSizeResult, value=value),
            read_back=self.get_step_size,
            expected=value,
            log_target="step_size",
            exhausted_label=f"step_size {value}",
            read_method_name="get_step_size",
            attempts=attempts,
            settle_s=settle_s,
        )

    def get_step_size(self, *, profile: Optional[int] = None) -> Optional[int]:
        """Read the controller's current joystick step-size byte (1-255)."""

        try:
            query = build_read_query_payload(CATEGORY_STEP_SIZE, STEP_SIZE_SUBCOMMAND)
            response = self._read_response(
                query, expected_cat=CATEGORY_STEP_SIZE, profile=profile
            )
            value = response[7]
            if STEP_SIZE_VALUE_MIN <= value <= STEP_SIZE_VALUE_MAX:
                return value
            logger.warning("step_size byte out of range: 0x%02x", value)
            return None
        except SettingsServiceError as exc:
            logger.warning("get_step_size failed: %s", exc)
            return None

    def _decode_button_binding_response(
        self,
        response: bytes,
        slot: ButtonSlot,
    ) -> Optional[ButtonMapping]:
        """Decode one button-binding read response into a ``ButtonMapping``.

        Returns ``None`` when the response is unusable in a way that is worth
        re-reading rather than trusting: a slot/selector mismatch (a stale or
        interleaved response). ``get_button_binding`` also reads again if it's a
        code this app can't set, which a garbled partial read can fabricate.
        """

        if response[7] != slot.value:
            logger.warning(
                "slot mismatch in response: queried 0x%02x, got 0x%02x",
                slot.value,
                response[7],
            )
            return None

        target_kind = response[8]
        target_low = response[9]
        target_value = response[10]
        # A nonzero low byte is a second button: both are pressed together. That
        # stays raw, so it's never mistaken for the one in target_value.
        return ButtonMapping(
            target_kind=target_kind,
            target_low=target_low,
            target_value=target_value,
        )

    def get_button_binding(self, slot: ButtonSlot) -> Optional[ButtonMapping]:
        """Read one captured button-binding slot from the controller.

        The 16 sequential per-slot reads can intermittently drop or mis-read a
        single slot when they run inside the big capture / post-restore verify
        read burst, yielding a false "mismatch after restore" even though every
        write landed (seen in local testing). Retry a transient read failure
        a few times before giving up so one flaky readback can't masquerade as a
        real change. A clean first read still issues exactly one read; only a
        failure costs a retry. Mirrors the write-side
        ``_write_payload_with_retry`` precedent and is centralized here so
        capture, the post-restore verify read-back, and the normal "Read" button
        all benefit.
        """

        if not isinstance(slot, ButtonSlot):
            raise TypeError(f"slot must be a ButtonSlot, got {slot!r}")

        read_session = self.admit_read_batch()
        if read_session is None:
            return None
        last_error: Optional[str] = None
        doubtful: list[ButtonMapping] = []
        for attempt in range(BUTTON_BINDING_READ_ATTEMPTS):
            if attempt:
                # Only sleep after a failure -- no added latency on the happy
                # path. self._sleep is the injected seam (tests stub it to a
                # no-op), so the suite never really sleeps here.
                self._sleep(BUTTON_BINDING_READ_RETRY_DELAY_S)
                deadline = getattr(self._operation_local, "read_deadline", None)
                if deadline is not None and self._clock() >= deadline:
                    return None
            with self._handle_lock:
                writes = self._button_writes.get(slot, 0)
            if not self.session_admission_is_current(read_session):
                return None
            try:
                query = build_read_query_payload(
                    CATEGORY_BUTTON_BINDING, selector=slot.value
                )
                response = self._read_response(
                    query,
                    expected_cat=CATEGORY_BUTTON_BINDING,
                    expected_selector=slot.value,
                    min_length=11,
                )
            except SettingsServiceError as exc:
                last_error = str(exc)
                logger.warning("get_button_binding(slot=%r) failed: %s", slot, exc)
                if not self.session_admission_is_current(read_session):
                    return None
                continue

            if not self.session_admission_is_current(read_session):
                return None
            mapping = self._decode_button_binding_response(response, slot)
            if (
                mapping is not None
                and (mapping.target_kind, mapping.target_low) == (0x01, 0x00)
                and not mapping.is_plain
            ):
                # A stick direction, another code this app doesn't set, or a garbled
                # answer. That's unlikely to be the same each time.
                logger.warning("unknown controller-button target: 0x%02x", mapping.target_value)
                doubtful.append(mapping)
                if doubtful != [mapping] * BUTTON_BINDING_READ_ATTEMPTS:
                    mapping = None
            if mapping is not None:
                with self._handle_lock:
                    if (
                        writes == self._button_writes.get(slot, 0)
                        and self._session_admission_matches_locked(read_session)
                    ):
                        self._button_bindings_seen[slot] = mapping
                return mapping
            # Slot/selector mismatch or unknown target: the specific reason was
            # logged; re-read within budget before giving up.
            last_error = "unusable button-binding response"

        if BUTTON_BINDING_READ_ATTEMPTS > 1 and last_error is not None:
            logger.warning(
                "get_button_binding(slot=%r) gave up after %d attempts (%s)",
                slot,
                BUTTON_BINDING_READ_ATTEMPTS,
                last_error,
            )
        return None

    def last_seen_button_binding(self, slot: ButtonSlot) -> Optional[ButtonMapping]:
        """The newest successful read of ``slot`` on this connection, if any.

        Reads nothing. ``None`` too once this app has written the button, since
        a write outcome doesn't tell what the controller has there.
        """

        with self._handle_lock:
            return self._button_bindings_seen.get(slot)

    def set_button_binding(
        self,
        slot: ButtonSlot,
        mapping: ButtonMapping,
    ) -> SetButtonBindingResult:
        """Write the captured button-binding frame.

        Supports controller buttons, combos of two, and keyboard keys. Anything else
        raises ``NotImplementedError`` before any Win32 seam.
        """

        with self._handle_lock:
            session = self._session_generation
        result = self._execute_write(
            build_button_binding_payload(slot, mapping),
            context=f"button_binding:{slot.name}",
            make_result=partial(SetButtonBindingResult, slot=slot, mapping=mapping),
        )
        if result.outcome in (
            SetPollingRateOutcome.OK,
            SetPollingRateOutcome.OK_WITH_RETRY,
        ):
            with self._handle_lock:
                self._button_writes[slot] = self._button_writes.get(slot, 0) + 1
                # A write from an ended connection says nothing about the next.
                if session == self._session_generation:
                    self._button_bindings_seen.pop(slot, None)
        return result

    def _read_about_paddle(self, category: int, slot: MacroSlot, part: int = 0) -> bytes:
        """One answer about an extra button. A spoiled one is asked for again."""

        query = bytearray(build_read_query_payload(category, selector=slot.value))
        query[8] = part
        for left in reversed(range(BUTTON_BINDING_READ_ATTEMPTS)):
            try:
                return self._read_response(
                    bytes(query),
                    expected_cat=category,
                    expected_selector=slot.value,
                    expected_part=part if category == CATEGORY_BACK_PADDLE_BINDING else None,
                    min_length=16,
                )
            except SettingsServiceError as exc:
                deadline = getattr(self._operation_local, "read_deadline", None)
                if (
                    not left
                    or self.connection_requires_readmission
                    or (deadline is not None and self._clock() >= deadline)
                ):
                    raise
                logger.warning("reading extra button %s failed: %s", slot.name, exc)
                self._sleep(BUTTON_BINDING_READ_RETRY_DELAY_S)
        raise AssertionError("unreachable")

    def get_back_paddle_binding(self, slot: MacroSlot) -> Optional[BackPaddleBinding]:
        """What an extra button does, or None if the controller didn't say clearly."""

        if not isinstance(slot, MacroSlot):
            raise TypeError(f"slot must be a MacroSlot, got {slot!r}")
        session = self.admit_read_batch()
        if session is None:
            return None
        with self._handle_lock:
            writes = self._paddle_writes.get(slot, 0)
        steps: list[PaddleStep] = []
        try:
            while True:
                if len(steps) == PADDLE_MAX_STEPS:
                    # Putting back only a part of it would lose the rest.
                    logger.warning("extra button %s has more steps than can be kept", slot.name)
                    return None
                answer = self._read_about_paddle(
                    CATEGORY_BACK_PADDLE_BINDING, slot, len(steps)
                )
                if answer[14] > 1:
                    logger.warning("extra button %s: unknown step %s", slot.name, answer[:17].hex())
                    return None
                if not answer[9]:
                    break
                steps.append(
                    PaddleStep(
                        key=answer[9],
                        hold_ms=answer[10] << 8 | answer[11],
                        cycle_ms=answer[12] << 8 | answer[13],
                        keyboard=bool(answer[14]),
                    )
                )
                if answer[15]:
                    break
            click = loop = 0
            if steps:
                click, loop = self._read_about_paddle(CATEGORY_BACK_PADDLE_MODE, slot)[8:10]
        except SettingsServiceError as exc:
            logger.warning("get_back_paddle_binding(%s) failed: %s", slot.name, exc)
            return None
        if max(click, loop) > 1 or not self.session_admission_is_current(session):
            return None
        binding = BackPaddleBinding.from_steps(tuple(steps), click=bool(click), loop=bool(loop))
        with self._handle_lock:
            if (
                writes == self._paddle_writes.get(slot, 0)
                and self._session_admission_matches_locked(session)
            ):
                self._paddle_bindings_seen[slot] = binding
        return binding

    def last_seen_back_paddle_binding(self, slot: MacroSlot) -> Optional[BackPaddleBinding]:
        """Like :meth:`last_seen_button_binding`, for an extra button."""

        with self._handle_lock:
            return self._paddle_bindings_seen.get(slot)

    def set_back_paddle_binding(
        self,
        slot: MacroSlot,
        binding: BackPaddleBinding,
    ) -> SetBackPaddleBindingResult:
        """Set what one extra button does. It takes more than one message."""

        start_ts = self._clock()
        payloads = [
            _addressed(payload, self.profile)
            for payload in build_back_paddle_binding_payloads(slot, binding)
        ]
        payload_hex = ";".join(payload.hex() for payload in payloads)

        handle_result = self._ensure_handle()
        if (
            handle_result.outcome != SetPollingRateOutcome.OK
            or handle_result.handle is None
            or handle_result.admission is None
        ):
            outcome = handle_result.outcome
            if outcome not in (
                WriteOutcome.DEVICE_NOT_FOUND,
                WriteOutcome.AMBIGUOUS_DEVICE,
            ):
                outcome = WriteOutcome.OPEN_FAILED
            return SetBackPaddleBindingResult(
                outcome=outcome,
                slot=slot,
                binding=binding,
                error_code=handle_result.error_code,
                bytes_written=None,
                payload_hex=payload_hex,
                elapsed_ms=round((self._clock() - start_ts) * 1000),
            )

        def _write_all() -> tuple[bool, int, bool, Optional[int], bool]:
            """Write every message once.

            Returns ``(ok, bytes_written, retried, last_error, unknown)``. ``ok``
            is False as soon as a frame permanently fails.
            """

            written = 0
            retried_any = False
            for index, payload in enumerate(payloads):
                write_result = self._write_payload_with_retry(
                    handle_result.admission,
                    payload,
                    context=f"back_paddle:{slot.name}",
                    same_setting=index > 0,
                )
                written += write_result.bytes_written or 0
                retried_any = retried_any or write_result.retried
                if not write_result.ok:
                    return False, written, retried_any, write_result.err, write_result.unknown
            return True, written, retried_any, None, False

        admitted_target_path = handle_result.target_path
        # Stopping partway would leave half of it on the controller, so all of it is
        # tried once more before giving up. OK only means that every message went
        # out, not that the controller kept them.
        with self._setting_send_lock:
            begun = self._setting_writes_begun
            ok, total_written, retried, last_err, unknown = _write_all()
            if (
                not ok
                and not _is_disconnect_win32_error(last_err)
                and self.target_path == admitted_target_path
            ):
                retried = True
                ok, retry_written, _, last_err, unknown = _write_all()
                total_written += retry_written
            sent = self._setting_writes_begun != begun

        if sent:
            # Also if it failed: some of its messages can have arrived.
            with self._handle_lock:
                self._paddle_writes[slot] = self._paddle_writes.get(slot, 0) + 1
                if handle_result.admission.generation == self._session_generation:
                    self._paddle_bindings_seen.pop(slot, None)

        if not ok:
            return SetBackPaddleBindingResult(
                outcome=_unsuccessful(sent, unknown),
                slot=slot,
                binding=binding,
                error_code=last_err,
                bytes_written=total_written,
                payload_hex=payload_hex,
                elapsed_ms=round((self._clock() - start_ts) * 1000),
            )

        return SetBackPaddleBindingResult(
            outcome=(
                SetBackPaddleBindingOutcome.OK_WITH_RETRY
                if retried
                else SetBackPaddleBindingOutcome.OK
            ),
            slot=slot,
            binding=binding,
            error_code=None,
            bytes_written=total_written,
            payload_hex=payload_hex,
            elapsed_ms=round((self._clock() - start_ts) * 1000),
        )

    def set_back_paddle_unbound(self, slot: MacroSlot) -> SetBackPaddleBindingResult:
        """Clear one back-paddle slot."""

        return self.set_back_paddle_binding(slot, BackPaddleBinding(target=None))

    def set_all_deadzones(self, deadzones: StickDeadzones) -> SetDeadzoneResult:
        """Write the captured all-stick-deadzones frame."""

        validated = _validate_stick_deadzones(deadzones)
        return self._execute_write(
            build_all_deadzones_payload(deadzones),
            context="deadzones",
            make_result=partial(SetDeadzoneResult, deadzones=validated),
        )

    def get_deadzones(self, *, profile: Optional[int] = None) -> Optional[StickDeadzones]:
        """Read all stick deadzone values from the controller."""

        try:
            query = build_read_query_payload(CATEGORY_STICK_DEADZONE, DEADZONE_SUBCOMMAND)
            response = self._read_response(
                query, expected_cat=CATEGORY_STICK_DEADZONE, min_length=11, profile=profile
            )
            deadzones = StickDeadzones(
                left_center=response[7],
                right_center=response[8],
                left_outer=response[9],
                right_outer=response[10],
            )
            try:
                return _validate_stick_deadzones(deadzones)
            except (TypeError, ValueError):
                logger.warning("invalid deadzones readback; omitting category")
                return None
        except SettingsServiceError as exc:
            logger.warning("get_deadzones failed: %s", exc)
            return None

    def set_left_stick_sensitivity_curve(
        self,
        anchors: SensitivityAnchorTuple,
    ) -> SetSensitivityCurveResult:
        """Write the captured left-stick sensitivity-curve frame."""

        validated = _validate_sensitivity_anchors(anchors)
        return self._execute_write(
            build_left_stick_sensitivity_curve_payload(anchors),
            context="sensitivity:left",
            make_result=partial(SetSensitivityCurveResult, anchors=validated),
        )

    def set_right_stick_sensitivity_curve(
        self,
        anchors: SensitivityAnchorTuple,
    ) -> SetSensitivityCurveResult:
        """Write the captured right-stick sensitivity-curve frame."""

        validated = _validate_sensitivity_anchors(anchors)
        return self._execute_write(
            build_right_stick_sensitivity_curve_payload(anchors),
            context="sensitivity:right",
            make_result=partial(SetSensitivityCurveResult, anchors=validated),
        )

    def set_left_stick_sensitivity_curve_8point(
        self,
        anchors: SensitivityAnchorTuple8,
    ) -> SetSensitivityCurveResult:
        """Write the 1.2.9 left-stick 8-point (cat 0x86) sensitivity-curve frame."""

        return self._set_sensitivity_curve_8point(
            "left", SENSITIVITY_STICK_LEFT, anchors
        )

    def set_right_stick_sensitivity_curve_8point(
        self,
        anchors: SensitivityAnchorTuple8,
    ) -> SetSensitivityCurveResult:
        """Write the 1.2.9 right-stick 8-point (cat 0x86) sensitivity-curve frame."""

        return self._set_sensitivity_curve_8point(
            "right", SENSITIVITY_STICK_RIGHT, anchors
        )

    def _set_sensitivity_curve_8point(
        self,
        stick: str,
        stick_selector: int,
        anchors: SensitivityAnchorTuple8,
    ) -> SetSensitivityCurveResult:
        # 1.2.9 cat-0x86 8-point variant of the 3-point writers (same scaffold;
        # only the builder/validator and HID category differ). Callers gate on
        # supports_8point_sensitivity(); this method does not re-check capability.
        validated = _validate_sensitivity_anchors_8point(anchors)
        return self._execute_write(
            build_sensitivity_curve_payload_8point(stick_selector, anchors),
            context=f"sensitivity_8point:{stick}",
            make_result=partial(SetSensitivityCurveResult, anchors=validated),
        )

    def get_sensitivity_curve_8point(
        self,
        stick: int,
        *,
        timeout_ms: int = READ_RESPONSE_TIMEOUT_MS,
    ) -> Optional[SensitivityAnchorTuple8]:
        """Read + decode one stick's 1.2.9 8-point (cat 0x86) sensitivity curve.

        Issues a per-stick 0x86 read query (read magic, cat 0x86, sub 0x00,
        stick selector at b7 — the same selector shape the 0x86 *write* uses),
        then hands the response to :func:`_decode_sensitivity_curve_8point`.
        Unlike the legacy 3-point :meth:`get_sensitivity_curves` (which returns
        both sticks from a single selector-less frame), the 0x86 read is
        per-stick and the response echoes the queried selector at b7, so we
        pass ``expected_selector`` and let ``_read_response`` reject a frame
        for the wrong stick.

        Returns ``None`` on any failure — unsupported device (no/garbled/timed-
        out 0x86 answer), wrong stick, or a curve that fails strict decode — so
        callers degrade to the 3-point path. Never raises.
        """

        if stick not in (SENSITIVITY_STICK_LEFT, SENSITIVITY_STICK_RIGHT):
            logger.warning(
                "get_sensitivity_curve_8point: invalid stick selector %r", stick
            )
            return None
        try:
            query = build_read_query_payload(
                CATEGORY_STICK_SENSITIVITY_8POINT,
                SENSITIVITY_SUBCOMMAND,
                selector=stick,
            )
            response = self._read_response(
                query,
                expected_cat=CATEGORY_STICK_SENSITIVITY_8POINT,
                expected_selector=stick,
                timeout_ms=timeout_ms,
            )
        except (SettingsServiceError, TimeoutError) as exc:
            # TimeoutError is the canonical non-capable signal: an fw-1.18 device
            # never answers 0x86, so the read times out. _read_response lets it
            # propagate (only SettingsServiceError is retried there), hence the
            # explicit catch — without it the probe below would raise instead of
            # returning a safe False.
            logger.info(
                "get_sensitivity_curve_8point(stick=0x%02x) failed: %s", stick, exc
            )
            return None
        return _decode_sensitivity_curve_8point(response)

    @property
    def has_8point_sensitivity(self) -> Optional[bool]:
        """What :meth:`supports_8point_sensitivity` found on this connection, if it asked."""

        return self._supports_8point

    def supports_8point_sensitivity(self) -> bool:
        """Return whether this controller speaks the 1.2.9 cat-0x86 8-point curve.

        Probes by reading the LEFT stick's 8-point curve with a short timeout, retrying exactly once only when that read returns
        no decoded curve; the device is deemed capable iff a fully valid
        8-point curve decodes. The verdict is cached in ``self._supports_8point``
        and reset when handles drop (see ``stop`` / the target-loss latch),
        so a freshly connected controller re-probes. A "no" is only kept until
        the next full read or until another profile is selected.

        Defaults to ``False`` on any failure. The asymmetry is deliberate: a
        false negative merely keeps the safe legacy 3-point path, whereas a
        false positive would write 0x86 frames to a device that does not
        understand them — so the underlying decode is strict (valid range +
        monotonic) rather than lenient.
        """

        with self._handle_lock:
            cached_support = self._supports_8point
        if cached_support is not None:
            return cached_support
        probe_admission = self._ensure_read_write_admission()
        if probe_admission is None:
            return False
        curve = self.get_sensitivity_curve_8point(
            SENSITIVITY_STICK_LEFT,
            timeout_ms=SENSITIVITY_8POINT_PROBE_TIMEOUT_MS,
        )
        if curve is None:
            deadline = getattr(self._operation_local, "read_deadline", None)
            if deadline is not None and self._clock() >= deadline:
                return False  # Not known, so the next read asks again.
            curve = self.get_sensitivity_curve_8point(
                SENSITIVITY_STICK_LEFT,
                timeout_ms=SENSITIVITY_8POINT_PROBE_TIMEOUT_MS,
            )
        with self._handle_lock:
            if not self._admission_is_current_locked(probe_admission):
                # A stale A probe must never publish capability into B's epoch.
                return False
            self._supports_8point = curve is not None
            return self._supports_8point

    def get_sensitivity_curves(
        self,
    ) -> Optional[tuple[SensitivityAnchorTuple, SensitivityAnchorTuple]]:
        """Read the hypothesized left/right sensitivity curves from the controller."""

        try:
            query = build_read_query_payload(
                CATEGORY_STICK_SENSITIVITY,
                SENSITIVITY_SUBCOMMAND,
            )
            response = self._read_response(
                query,
                expected_cat=CATEGORY_STICK_SENSITIVITY,
                min_length=19,
            )
            left: SensitivityAnchorTuple = (
                SensitivityAnchor(x=response[7], y=response[8]),
                SensitivityAnchor(x=response[9], y=response[10]),
                SensitivityAnchor(x=response[11], y=response[12]),
            )
            right: SensitivityAnchorTuple = (
                SensitivityAnchor(x=response[13], y=response[14]),
                SensitivityAnchor(x=response[15], y=response[16]),
                SensitivityAnchor(x=response[17], y=response[18]),
            )
            try:
                return (
                    _validate_sensitivity_anchors(left),
                    _validate_sensitivity_anchors(right),
                )
            except (TypeError, ValueError):
                logger.warning("invalid sensitivity readback; omitting category")
                return None
        except SettingsServiceError as exc:
            logger.warning("get_sensitivity_curves failed: %s", exc)
            return None

    def set_left_stick_inversion(
        self,
        inversion: AxisInversion,
    ) -> SetAxisInversionResult:
        """Write the captured left-stick axis-inversion frame."""

        return self._set_axis_inversion("left", INVERSION_STICK_LEFT, inversion)

    def set_right_stick_inversion(
        self,
        inversion: AxisInversion,
    ) -> SetAxisInversionResult:
        """Write the captured right-stick axis-inversion frame."""

        return self._set_axis_inversion("right", INVERSION_STICK_RIGHT, inversion)

    def get_axis_inversion(self) -> Optional[tuple[AxisInversion, AxisInversion]]:
        """Read both sticks' axis inversion values from a single cat 0x07 query.

        Response layout (verified on hardware via the
        axis-inversion read-offset investigation):

            byte 5  = 0x07 (category)
            byte 6  = 0x00 (sub-cmd)
            byte 7  = LEFT  X-axis inversion flag (0/1)
            byte 8  = LEFT  Y-axis inversion flag (0/1)
            byte 9  = RIGHT X-axis inversion flag (0/1)
            byte 10 = RIGHT Y-axis inversion flag (0/1)
            byte 11+ = zeros

        The selector byte in the query (byte 7) does not affect the response —
        the firmware returns both sticks regardless of the queried selector.
        """

        try:
            query = build_read_query_payload(CATEGORY_STICK_INVERSION, INVERSION_SUBCOMMAND)
            response = self._read_response(
                query, expected_cat=CATEGORY_STICK_INVERSION, min_length=11
            )
            if any(flag not in (0, 1) for flag in response[7:11]):
                logger.warning("invalid axis inversion readback; omitting category")
                return None
            left = AxisInversion(
                x_inverted=bool(response[7]),
                y_inverted=bool(response[8]),
            )
            right = AxisInversion(
                x_inverted=bool(response[9]),
                y_inverted=bool(response[10]),
            )
            return (left, right)
        except SettingsServiceError as exc:
            logger.warning("get_axis_inversion failed: %s", exc)
            return None

    def _set_axis_inversion(
        self,
        stick: str,
        stick_selector: int,
        inversion: AxisInversion,
    ) -> SetAxisInversionResult:
        validated = _validate_axis_inversion(inversion)
        return self._execute_write(
            build_axis_inversion_payload(stick_selector, inversion),
            context=f"axis_inversion:{stick}",
            make_result=partial(SetAxisInversionResult, stick=stick, inversion=validated),
        )

    def set_left_trigger_settings(
        self,
        settings: TriggerSettings,
    ) -> SetTriggerSettingsResult:
        """Write the captured left-trigger settings frame."""

        return self._set_trigger_settings("left", TRIGGER_SELECTOR_LEFT, settings)

    def set_right_trigger_settings(
        self,
        settings: TriggerSettings,
    ) -> SetTriggerSettingsResult:
        """Write the captured right-trigger settings frame."""

        return self._set_trigger_settings("right", TRIGGER_SELECTOR_RIGHT, settings)

    def _set_trigger_settings(
        self,
        trigger: str,
        trigger_selector: int,
        settings: TriggerSettings,
    ) -> SetTriggerSettingsResult:
        validated = _validate_trigger_settings(settings)
        return self._execute_write(
            build_trigger_settings_payload(trigger_selector, settings),
            context=f"trigger:{trigger}",
            make_result=partial(SetTriggerSettingsResult, trigger=trigger, settings=validated),
        )

    def get_trigger_settings(self) -> Optional[tuple[TriggerSettings, TriggerSettings]]:
        """Read the hypothesized left/right trigger settings."""

        try:
            query = build_read_query_payload(CATEGORY_TRIGGER_SETTINGS, TRIGGER_SUBCOMMAND)
            response = self._read_response(
                query, expected_cat=CATEGORY_TRIGGER_SETTINGS, min_length=13
            )
            try:
                left_mode = TriggerMode(response[11])
                right_mode = TriggerMode(response[12])
                left = TriggerSettings(
                    range_min=response[7],
                    range_max=response[10],
                    mode=left_mode,
                )
                right = TriggerSettings(
                    range_min=response[8],
                    range_max=response[9],
                    mode=right_mode,
                )
                return (
                    _validate_trigger_settings(left),
                    _validate_trigger_settings(right),
                )
            except (TypeError, ValueError):
                logger.warning("invalid trigger settings readback; omitting category")
                return None
        except SettingsServiceError as exc:
            logger.warning("get_trigger_settings failed: %s", exc)
            return None

    def set_vibration(self, settings: VibrationSettings) -> SetVibrationResult:
        """Write the captured all-vibration-settings frame."""

        validated = _validate_vibration_settings(settings)
        return self._execute_write(
            build_vibration_payload(settings),
            context="vibration",
            make_result=partial(SetVibrationResult, settings=validated),
        )

    def get_vibration(self) -> Optional[VibrationSettings]:
        """Read the controller's current vibration settings."""

        try:
            query = build_read_query_payload(CATEGORY_VIBRATION, VIBRATION_SUBCOMMAND)
            response = self._read_response(
                query, expected_cat=CATEGORY_VIBRATION, min_length=12
            )
            try:
                mode = TriggerVibrationMode(response[11])
                vibration = VibrationSettings(
                    left_grip_strength=response[7],
                    right_grip_strength=response[8],
                    left_trigger_motor_strength=response[9],
                    right_trigger_motor_strength=response[10],
                    mode=mode,
                )
                return _validate_vibration_settings(vibration)
            except (TypeError, ValueError):
                logger.warning("invalid vibration readback; omitting category")
                return None
        except SettingsServiceError as exc:
            logger.warning("get_vibration failed: %s", exc)
            return None

    def get_motion_settings(self) -> Optional[MotionSettings]:
        """Read the controller's current motion-tab settings.

        The wrapper does not expose a writer for this category. D0 confirmed
        enough read shape for profile completeness, not enough product value
        for a visible edit surface.
        """

        try:
            query = build_read_query_payload(CATEGORY_MOTION, MOTION_SUBCOMMAND)
            response = self._read_response(
                query, expected_cat=CATEGORY_MOTION, min_length=12
            )
            try:
                target = MotionMappingTarget(response[7])
            except ValueError:
                logger.warning("unknown motion target byte: 0x%02x", response[7])
                return None
            try:
                mode = MotionMappingMode(response[10])
            except ValueError:
                logger.warning("unknown motion mode byte: 0x%02x", response[10])
                return None
            return MotionSettings(
                target=target,
                trigger_key=response[9],
                mode=mode,
                sensitivity=response[11],
            )
        except SettingsServiceError as exc:
            logger.warning("get_motion_settings failed: %s", exc)
            return None

    def set_zone_lighting(
        self,
        zone: LightingZone,
        settings: LightingSettings,
    ) -> SetLightingResult:
        """Write the captured per-zone lighting frame for confirmed zones."""

        # build_lighting_payload type-checks the zone before the settings validator.
        payload = build_lighting_payload(zone, settings)
        validated = _validate_lighting_settings(settings)
        return self._execute_write(
            payload,
            context=f"lighting:{zone.name}",
            make_result=partial(SetLightingResult, zone=zone.name.lower(), settings=validated),
        )

    def set_zone_lighting_verified(
        self,
        zone: LightingZone,
        settings: LightingSettings,
        attempts: int = LIGHTING_VERIFY_ATTEMPTS,
        settle_s: float = LIGHTING_VERIFY_SETTLE_S,
    ) -> SetLightingResult:
        """Write a lighting zone and confirm the device actually committed it.

        Lighting zones (cat 0x10) share the silent-reject quirk that step_size
        (cat 0x0d) does: ``WriteFile`` returns OK but the firmware never commits.
        It bites the LAST same-category zone write in a profile-apply burst
        hardest -- the 2026-06-27 hardware repro (fw 1.24) had RIGHT_LIGHT stay at
        its pre-apply ``on/FADE`` while the LEFT_LIGHT write just before it
        committed ``off/FLOW``, converging only on a second apply.
        ``set_zone_lighting`` alone cannot tell a committed write from a silently-
        rejected one, so this setter writes via ``set_zone_lighting``, settles,
        reads back with ``get_zone_lighting``, and re-writes on a confirmed
        mismatch up to ``attempts`` times. It returns the verified-success result
        (outcome ``OK`` / ``OK_WITH_RETRY`` from the committing write) or, once the
        budget is exhausted on a confirmed mismatch, the last write result
        re-stamped ``WriteOutcome.VERIFY_FAILED`` so the apply plumbing surfaces
        "not committed" instead of a false success.

        A read-back can FAIL on real hardware -- a HID read timeout
        (``TimeoutError``) or a raw ``ReadFile`` ``OSError`` -- or collapse to
        ``None`` (a ``SettingsServiceError`` ``get_zone_lighting`` swallowed, or an
        unknown mode byte). That is NOT treated as a failed verify: the write
        succeeded, the read just could not be read. Such an attempt logs a warning
        and retries; if the whole budget is exhausted with ONLY read-back failures
        (never a confirmed wrong value), the setter DEGRADES to the underlying
        write's ``OK`` / ``OK_WITH_RETRY`` result with
        ``verify_inconclusive=True`` so a verified write is never worse than a
        plain one. ``VERIFY_FAILED`` is reserved for a CONFIRMED mismatch -- a
        successful read that returned a different
        ``LightingSettings``. Mirrors ``set_step_size_verified`` exactly.
        """

        payload = build_lighting_payload(zone, settings)
        validated = _validate_lighting_settings(settings)
        return self._write_and_verify(
            payload,
            context=f"lighting:{zone.name}",
            make_result=partial(
                SetLightingResult,
                zone=zone.name.lower(),
                settings=validated,
            ),
            read_back=lambda: self.get_zone_lighting(zone),
            expected=settings,
            log_target=f"lighting {zone.name}",
            exhausted_label=f"lighting {zone.name}",
            read_method_name="get_zone_lighting",
            attempts=attempts,
            settle_s=settle_s,
        )

    def get_zone_lighting(self, zone: LightingZone) -> Optional[LightingSettings]:
        """Read one lighting zone from the controller."""

        if not isinstance(zone, LightingZone):
            raise TypeError(f"zone must be a LightingZone, got {zone!r}")
        try:
            query = build_read_query_payload(CATEGORY_LIGHTING, selector=zone.value)
            response = self._read_response(
                query,
                expected_cat=CATEGORY_LIGHTING,
                expected_selector=zone.value,
                min_length=14,
            )
            if response[7] != zone.value:
                logger.warning(
                    "zone mismatch in response: queried 0x%02x, got 0x%02x",
                    zone.value,
                    response[7],
                )
                return None
            try:
                mode = LightingMode(response[9])
            except ValueError:
                logger.warning("unknown lighting mode byte: 0x%02x", response[9])
                return None
            return LightingSettings(
                light_on=bool(response[8]),
                mode=mode,
                brightness_byte=response[10],
                color=RgbColor(r=response[11], g=response[12], b=response[13]),
            )
        except SettingsServiceError as exc:
            logger.warning("get_zone_lighting(zone=%r) failed: %s", zone, exc)
            return None

    def get_all_settings(self) -> ControllerSnapshot:
        """Read all decoded settings from the controller in one synchronous batch.

        The batch shares one wall-clock budget (``batch_read_budget_s``
        constructor keyword; 0 or negative disables it). Per-read timeouts
        still bound each getter; the budget caps their sum. Once the deadline
        passes, every remaining getter is skipped — its snapshot field stays
        ``None`` (collection entries absent) — and a single warning summarizes
        how many getter calls were issued vs planned.

        A setting that gets no reply is asked for once more, then left ``None``
        so the others can still be read. A second one in a row ends the batch,
        and raises when nothing was read at all, as the controller is silent.
        """

        # Before admission: a refused batch must not inherit the last one's count.
        self.last_read_skipped_fields = 0
        batch_admission = self.admit_read_batch()
        if batch_admission is None:
            if self.write_timed_out:
                raise ControllerNotAcceptingWritesError(
                    "an earlier HID write timed out; the controller must be re-admitted"
                )
            return empty_controller_snapshot()

        budget_s = self._batch_read_budget_s
        deadline = (self._clock() + budget_s) if budget_s > 0 else None
        # A getter that asks again by itself keeps to this connection and time too.
        self._operation_local.read_deadline = deadline
        try:
            return self.run_session_operation(
                batch_admission, lambda: self._read_all_settings(batch_admission, budget_s, deadline)
            )
        finally:
            del self._operation_local.read_deadline

    def _read_all_settings(
        self,
        batch_admission: ControllerSessionAdmission,
        budget_s: float,
        deadline: Optional[float],
    ) -> ControllerSnapshot:
        self.doubt_missing_8point()
        issued = 0
        skipped = 0
        exhausted = False
        identity_lost = False

        def _may_ask() -> bool:
            # Once the deadline passes, stay exhausted without consulting the
            # clock again so the whole tail of the batch is skipped uniformly.
            nonlocal exhausted, identity_lost
            if (
                not identity_lost
                and not self.session_admission_is_current(batch_admission)
            ):
                identity_lost = True
                exhausted = True
            if not exhausted and deadline is not None and self._clock() >= deadline:
                exhausted = True
            return not exhausted

        def _within_budget() -> bool:
            # One guard per getter call (the 8-point capability probe included).
            nonlocal issued, skipped
            if _may_ask():
                issued += 1
                return True
            skipped += 1
            return False

        def _time_left(after_s: float) -> bool:
            return deadline is None or self._clock() + after_s < deadline

        answered = False
        silent = 0
        unanswered = 0

        def _read(getter: Callable[..., Any], *args: object, tries: int = 2) -> Any:
            nonlocal answered, silent, unanswered, exhausted
            if not _within_budget():
                return None
            for left in reversed(range(tries)):
                try:
                    value = getter(*args)
                    if value is None and getter == self.get_sensitivity_curve_8point:
                        raise TimeoutError("no answer")  # It doesn't raise its own.
                except ControllerNotAcceptingWritesError:
                    raise
                except OSError as exc:  # TimeoutError is one.
                    logger.warning("%s: %s", getattr(getter, "__name__", getter), exc)
                    if answered and left and _time_left(BUTTON_BINDING_READ_RETRY_DELAY_S):
                        self._sleep(BUTTON_BINDING_READ_RETRY_DELAY_S)
                        # Another controller may have been plugged in meanwhile.
                        if _may_ask():
                            continue
                    silent += 1
                    unanswered += 1
                    if silent >= 2:
                        if not answered:
                            raise
                        exhausted = True
                    return None
                answered = answered or value is not None
                silent = 0
                if value is None:
                    unanswered += 1  # No answer, or one that makes no sense.
                return value

        polling_rate = _read(self.get_polling_rate)
        vibration = _read(self.get_vibration)
        if unanswered == 1 and vibration is not None:
            # Only now is it clear that the first question was missed.
            unanswered = 0
            polling_rate = _read(self.get_polling_rate, tries=1)
        deadzones = _read(self.get_deadzones)

        axis_inv = _read(self.get_axis_inversion)
        axis_left = axis_inv[0] if axis_inv else None
        axis_right = axis_inv[1] if axis_inv else None

        sens = _read(self.get_sensitivity_curves)
        sens_left = sens[0] if sens else None
        sens_right = sens[1] if sens else None

        # 8-point (cat 0x86) curves are carried alongside the 3-point fields,
        # not in place of them, so the apply path always keeps a 3-point
        # fallback. Ask for capability unless it is known; only read the richer
        # per-stick curves on a device that passes. A non-capable device pays
        # the short-timeout probe and its retry here and nothing more. The
        # probe and both per-stick reads each count against the batch budget;
        # when the probe itself is skipped, the per-stick reads are not planned
        # (nor counted), exactly like a not-capable verdict.
        sens_left_8point: Optional[SensitivityAnchorTuple8] = None
        sens_right_8point: Optional[SensitivityAnchorTuple8] = None
        if _within_budget() and self.supports_8point_sensitivity():
            sens_left_8point = _read(
                self.get_sensitivity_curve_8point, SENSITIVITY_STICK_LEFT
            )
            sens_right_8point = _read(
                self.get_sensitivity_curve_8point, SENSITIVITY_STICK_RIGHT
            )
        elif not exhausted and self._supports_8point is None:
            unanswered += 1  # The time was up before the controller had said.
        # Where there are 8-point curves, the 3-point one is a rough copy of the same
        # curve. On its own it would be saved, and sent over the real one later.
        if self._supports_8point is not False:
            sens_left = sens_left if sens_left_8point is not None else None
            sens_right = sens_right if sens_right_8point is not None else None

        trig = _read(self.get_trigger_settings)
        trig_left = trig[0] if trig else None
        trig_right = trig[1] if trig else None

        bindings: dict[ButtonSlot, ButtonMapping] = {}
        for slot in ButtonSlot:
            mapping = _read(self.get_button_binding, slot)
            if mapping is not None:
                bindings[slot] = mapping

        lighting: dict[LightingZone, LightingSettings] = {}
        for zone in LightingZone:
            zone_settings = _read(self.get_zone_lighting, zone)
            if zone_settings is not None:
                lighting[zone] = zone_settings

        motion = _read(self.get_motion_settings)
        step_size = _read(self.get_step_size)
        paddles: dict[MacroSlot, BackPaddleBinding] = {}
        for macro_slot in MacroSlot:
            binding = _read(self.get_back_paddle_binding, macro_slot)
            if binding is not None:
                paddles[macro_slot] = binding

        if (
            identity_lost
            or not self.session_admission_is_current(batch_admission)
        ):
            logger.warning(
                "get_all_settings: controller %s during batch; "
                "discarding all mixed or stale values",
                "stopped responding" if self.stopped_answering else "identity changed",
            )
            self.last_read_skipped_fields = skipped
            return empty_controller_snapshot()

        self.last_read_skipped_fields = skipped + unanswered
        if skipped:
            logger.warning(
                "get_all_settings: stopped after %d of %d reads (budget %.1fs); "
                "remaining fields unread",
                issued,
                issued + skipped,
                budget_s,
            )

        return ControllerSnapshot(
            polling_rate=polling_rate,
            vibration=vibration,
            deadzones=deadzones,
            axis_inversion_left=axis_left,
            axis_inversion_right=axis_right,
            sensitivity_left=sens_left,
            sensitivity_right=sens_right,
            trigger_left=trig_left,
            trigger_right=trig_right,
            button_bindings=bindings,
            lighting_zones=lighting,
            motion_settings=motion,
            back_paddle_bindings=paddles,
            step_size=step_size,
            sensitivity_left_8point=sens_left_8point,
            sensitivity_right_8point=sens_right_8point,
        )

    def _ensure_handle(self) -> _EnsureHandleResult:
        # Serialize the pre-open quarantine check through candidate commit with
        # stop/latch/poison. Otherwise a forced-close can occur between a
        # precheck and CreateFile, recreating the same numeric raw handle while
        # the old reader is still able to resume.
        with self._lifecycle_lock:
            return self._ensure_handle_under_lifecycle()

    def _ensure_channel_handle_under_lifecycle(
        self,
        *,
        read_write: bool,
    ) -> _EnsureHandleResult:
        """Ensure either the write-only or read/write MI_02 handle under ``_lifecycle_lock``."""

        def _cached_handle_locked() -> Optional[int]:
            return self._read_write_handle if read_write else self._write_handle

        with self._handle_lock:
            if self._has_orphaned_writer_locked():
                return self._refused_admission_locked(SetPollingRateOutcome.OPEN_FAILED)
            if self._forced_closed_io_handles:
                # A force-closed synchronous reader has not left user space yet.
                # Refuse before enumeration/CreateFile so no replacement OS
                # object can reuse a quarantined raw value under that reader.
                return _EnsureHandleResult(outcome=SetPollingRateOutcome.OPEN_FAILED)
            if not self._bound_session_matches_locked():
                return _EnsureHandleResult(outcome=SetPollingRateOutcome.DEVICE_NOT_FOUND)
            if self._identity_change_latched:
                # A transaction already lost continuity with its admitted
                # controller. Rebinding would let writes or verification reads
                # land on a replacement unit, so fail closed until stop().
                return self._refused_admission_locked(
                    SetPollingRateOutcome.DEVICE_NOT_FOUND
                )
            generation = self._read_write_generation
            session_generation = self._session_generation
            cached_target_path = self._target_path

        enumerated_paths = self._enumerate_current_target(cached_target_path, session_generation)
        if enumerated_paths is None:
            return _EnsureHandleResult(outcome=SetPollingRateOutcome.DEVICE_NOT_FOUND)
        with self._handle_lock:
            existing = _cached_handle_locked()
            if existing is not None:
                return _EnsureHandleResult(
                    outcome=SetPollingRateOutcome.OK,
                    handle=existing,
                    target_path=self._target_path,
                    admission=self._current_admission_locked(read_write=read_write),
                )

        # Keep the exact admitted collection even when enumeration order changes.
        target_path = cached_target_path or _choose_mi02_path(enumerated_paths)
        if target_path is None:
            no_target_outcome = (
                SetPollingRateOutcome.AMBIGUOUS_DEVICE
                if _mi02_paths_are_ambiguous(enumerated_paths)
                else SetPollingRateOutcome.DEVICE_NOT_FOUND
            )
            with self._handle_lock:
                existing = _cached_handle_locked()
                if existing is not None:
                    return _EnsureHandleResult(
                        outcome=SetPollingRateOutcome.OK,
                        handle=existing,
                        target_path=self._target_path,
                        admission=self._current_admission_locked(read_write=read_write),
                    )
                if (
                    self._read_write_generation == generation
                    and _mi02_paths_match(self._target_path, cached_target_path)
                ):
                    self._target_path = None
                    self._last_open_error = None
            return _EnsureHandleResult(outcome=no_target_outcome)

        open_fn = self._open_read_write_handle if read_write else self._open_write_handle
        handle, err = open_fn(target_path)
        if handle is not None and not self._is_expected_controller(target_path):
            self._close_handles([handle], self._close_handle)
            return _EnsureHandleResult(outcome=SetPollingRateOutcome.DEVICE_NOT_FOUND)
        if not read_write and cached_target_path is not None and handle is None:
            self._latch_identity_change(
                None,
                expected_generation=session_generation,
                expected_target_path=cached_target_path,
                require_write_handle_absent=True,
            )
            return _EnsureHandleResult(
                outcome=SetPollingRateOutcome.OPEN_FAILED,
                target_path=target_path,
                error_code=err,
            )

        close_candidate: int | None = None
        with self._handle_lock:
            existing = _cached_handle_locked()
            if self._session_generation != session_generation or not self._bound_session_matches_locked():
                close_candidate = handle
                result = _EnsureHandleResult(outcome=SetPollingRateOutcome.OPEN_FAILED)
            elif existing is not None:
                if handle is not None and handle != existing:
                    close_candidate = handle
                result = _EnsureHandleResult(
                    outcome=SetPollingRateOutcome.OK,
                    handle=existing,
                    target_path=self._target_path,
                    admission=self._current_admission_locked(read_write=read_write),
                )
            elif handle is not None and (
                self._active_io_leases.get(handle, 0) > 0
                or handle in self._retired_io_handles
            ):
                # Real Win32 cannot reuse an open leased HANDLE. Treat an
                # injected/raw collision as unavailable without closing the
                # still-owned old handle. A force-closed stranded handle is
                # different: the same numeric value now names a new OS object,
                # so refusing it must also close that new candidate exactly
                # once rather than leak it untracked.
                if handle in self._forced_closed_io_handles:
                    close_candidate = handle
                result = _EnsureHandleResult(outcome=SetPollingRateOutcome.OPEN_FAILED)
            elif (
                self._read_write_generation != generation
                or (
                    self._target_path is not None
                    and not _mi02_paths_match(self._target_path, target_path)
                )
            ):
                # A lifecycle transition or the other handle direction won
                # while CreateFileW was outside the lock. Never split A/B.
                close_candidate = handle
                result = _EnsureHandleResult(outcome=SetPollingRateOutcome.OPEN_FAILED)
            else:
                if handle is None:
                    # Nothing was opened, so this isn't the controller it's bound to.
                    self._last_open_error = err
                    result = _EnsureHandleResult(
                        outcome=SetPollingRateOutcome.OPEN_FAILED,
                        target_path=target_path,
                        error_code=err,
                    )
                else:
                    if self._target_path is None:
                        self._target_path = target_path
                    if read_write:
                        self._read_write_handle = handle
                        self._read_write_generation += 1
                    else:
                        self._write_handle = handle
                    self._last_open_error = None
                    result = _EnsureHandleResult(
                        outcome=SetPollingRateOutcome.OK,
                        handle=handle,
                        target_path=self._target_path,
                        admission=self._current_admission_locked(read_write=read_write),
                    )
        if close_candidate is not None:
            self._close_handles([close_candidate], self._close_handle)
        return result

    def _is_expected_controller(self, path: str) -> bool:
        if self.confirm_controller is None:
            return True
        try:
            if self.confirm_controller(path):
                return True
        except Exception:  # noqa: BLE001 - not confirmed, whatever the reason
            logger.warning("Couldn't confirm which controller this is", exc_info=True)
        logger.warning("Not connecting: this isn't the controller the app is showing")
        return False

    def let_go_of_another_controller(self) -> None:
        """Close a connection from before the app knew which controller to show.

        One that was refused for that reason meanwhile is forgotten too, so the
        controller on screen can be connected to. Only while nothing is using it.
        """

        with self._lifecycle_lock:
            path = self.target_path
            refused = self.connection_requires_readmission and not self.stopped_answering
            if refused or (path is not None and not self._is_expected_controller(path)):
                self.stop()

    def _ensure_handle_under_lifecycle(self) -> _EnsureHandleResult:
        return self._ensure_channel_handle_under_lifecycle(read_write=False)

    def _ensure_read_write_admission(self) -> Optional[_HandleAdmission]:
        with self._lifecycle_lock:
            return self._ensure_read_write_admission_under_lifecycle()

    def _ensure_read_write_admission_under_lifecycle(
        self,
    ) -> Optional[_HandleAdmission]:
        result = self._ensure_channel_handle_under_lifecycle(read_write=True)
        return result.admission if result.outcome == SetPollingRateOutcome.OK else None

    def _ensure_read_write_handle(self) -> Optional[int]:
        admission = self._ensure_read_write_admission()
        return admission.handle if admission is not None else None

    def _read_payload(
        self,
        admission: _HandleAdmission,
        length: int,
        timeout_ms: int,
    ) -> bytes:
        if not admission.read_write or not self._acquire_io_lease(admission):
            raise SettingsServiceError(
                "controller lifecycle changed before ReadFile",
                win32_error=ERROR_DEVICE_NOT_CONNECTED,
            )
        handle = admission.handle
        if self._read_file is _default_read_file:
            generation = self._read_generation_for_handle(handle)
            worker_started = False

            def _reader_started(reader: threading.Thread) -> bool:
                nonlocal worker_started
                worker_started = True
                return self._register_active_reader(reader, handle, generation)

            def _reader_finished(reader: threading.Thread) -> None:
                self._clear_active_reader(reader)
                self._release_io_lease(handle)

            try:
                return _default_read_file(
                    handle,
                    length,
                    timeout_ms,
                    on_reader_started=_reader_started,
                    on_reader_finished=_reader_finished,
                )
            finally:
                if not worker_started:
                    self._release_io_lease(handle)
        try:
            return self._read_file(handle, length, timeout_ms)
        finally:
            self._release_io_lease(handle)

    def _read_response(
        self,
        query_payload: bytes,
        *,
        expected_cat: int,
        expected_selector: Optional[int] = None,
        expected_part: Optional[int] = None,
        timeout_ms: int = READ_RESPONSE_TIMEOUT_MS,
        min_length: int = 8,
        profile: Optional[int] = None,
    ) -> bytes:
        """One answer. ``profile`` asks about another one than the one that's selected."""

        if len(query_payload) != HID_FEATURE_REPORT_SIZE:
            raise SettingsServiceError(
                f"read query must be {HID_FEATURE_REPORT_SIZE} bytes, "
                f"got {len(query_payload)}"
            )
        expected_cat = _validate_byte_int(expected_cat, name="expected_cat")
        if expected_selector is not None:
            expected_selector = _validate_byte_int(
                expected_selector,
                name="expected_selector",
            )

        admission = self._ensure_read_write_admission()
        if admission is None:
            raise SettingsServiceError("could not open read+write MI_02 handle")
        if profile is not None:
            admission = replace(admission, profile=_validate_profile(profile))
        handle = admission.handle

        ok, err, bytes_written = self._write_payload(
            admission,
            query_payload,
            context="read query",
            asks=True,
        )
        if not ok and err == ERROR_WRITE_TIMEOUT:
            raise ControllerNotAcceptingWritesError(
                "HID write timed out: the controller is not accepting commands"
            )
        if not ok:
            raise SettingsServiceError(
                f"read query WriteFile failed (Win32 err {err})",
                win32_error=err,
            )
        if bytes_written != len(query_payload):
            raise SettingsServiceError(
                f"read query WriteFile wrote {bytes_written} of {len(query_payload)} bytes"
            )

        if not self._admission_is_current(admission):
            raise SettingsServiceError(
                "controller lifecycle changed before read response",
                win32_error=ERROR_DEVICE_NOT_CONNECTED,
            )

        deadline = self._clock() + (timeout_ms / 1000.0)
        last_mismatch: str | None = None
        for attempt in range(READ_STALE_RESPONSE_MAX_DISCARDS + 1):
            if attempt == 0:
                remaining_ms = timeout_ms
            else:
                remaining_ms = max(1, int((deadline - self._clock()) * 1000))
            try:
                response = self._read_payload(
                    admission,
                    HID_FEATURE_REPORT_SIZE,
                    remaining_ms,
                )
            except StrandedReadTimeout as exc:
                # Null the cached field before CloseHandle so a retry cannot
                # start another reader on the same handle while this one lives.
                self._poison_read_write_handle(
                    admission,
                    cancel_error=exc.cancel_error,
                )
                raise
            except SettingsServiceError as exc:
                error_code = _win32_error_from_exception(exc)
                # 1460 from ReadFile is an ordinary missed reply; only a timed-out
                # write ends the session.
                if (
                    error_code != ERROR_WRITE_TIMEOUT
                    and _is_disconnect_win32_error(error_code)
                ):
                    latched = self._latch_identity_change(
                        None,
                        expected_generation=admission.generation,
                        expected_target_path=admission.target_path,
                        expected_handle=handle,
                    )
                    if latched:
                        logger.info(
                            "latched SettingsService after ReadFile disconnect "
                            "(Win32 err %s)",
                            error_code,
                        )
                if last_mismatch is not None:
                    raise SettingsServiceError(
                        f"{last_mismatch}; no matching response before timeout"
                    ) from exc
                raise
            if not self._admission_is_current(admission):
                raise SettingsServiceError(
                    "controller lifecycle changed during read response",
                    win32_error=ERROR_DEVICE_NOT_CONNECTED,
                )
            if len(response) < 8:
                raise SettingsServiceError(f"read response too short: {len(response)} bytes")
            if response[0] != HID_REPORT_ID:
                raise SettingsServiceError(
                    f"unexpected response magic: {response[:5].hex()}"
                )
            if response[1:5] == MAGIC_WRITE_ACK_PREFIX:
                last_mismatch = "write ACK received before read response"
                logger.debug(
                    "discarding write ACK for category 0x%02x while waiting for read response",
                    response[5],
                )
                if self._clock() >= deadline:
                    break
                continue
            if response[1:5] != MAGIC_READ_RESPONSE_PREFIX:
                raise SettingsServiceError(
                    f"unexpected response magic: {response[:5].hex()}"
                )
            if response[5] != expected_cat:
                last_mismatch = (
                    f"category mismatch: expected 0x{expected_cat:02x}, "
                    f"got 0x{response[5]:02x}"
                )
            elif expected_cat != CATEGORY_INFO and response[6] != admission.profile:
                last_mismatch = (
                    f"profile mismatch: expected {admission.profile}, got {response[6]}"
                )
            elif expected_selector is not None and response[7] != expected_selector:
                last_mismatch = (
                    f"selector mismatch: expected 0x{expected_selector:02x}, "
                    f"got 0x{response[7]:02x}"
                )
            elif expected_part is not None and response[8:9] != bytes([expected_part]):
                last_mismatch = f"expected part {expected_part}, got {response[8:9].hex()}"
            else:
                # Keep ACK/stale-frame filtering independent of the requested
                # category's payload size. Only matching replies reach decode.
                if len(response) < min_length:
                    raise SettingsServiceError(
                        f"read response too short: {len(response)} bytes "
                        f"(need >= {min_length})"
                    )
                question = _addressed(query_payload, admission.profile)
                if expected_cat != CATEGORY_INFO:  # Nothing in there is a setting.
                    self._answers_changed += self._answers.get(question, response) != response
                self._answers[question] = response
                return response
            if self._clock() >= deadline:
                break

        if last_mismatch is None:
            last_mismatch = "no matching read response"
        raise SettingsServiceError(f"{last_mismatch}; no matching response before timeout")
