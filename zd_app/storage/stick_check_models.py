"""What one Stick Check found for one side of the controller.

Every figure is a percentage of full travel unless its name says otherwise. A part
that was skipped, or didn't have enough to go by, is ``None``. Nothing here is a
verdict: what's good depends on the stick, its settings and the person.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any, Mapping, Optional


DIRECTIONS = 72  # Five degrees each, counted anticlockwise from the right.


@dataclass(frozen=True)
class Rest:
    """The stick untouched. ``hidden`` is when what jitter comes from is all exactly zero."""

    jitter: float  # Standard deviation on the worse axis, without the spikes.
    spikes_per_second: float
    largest_spike: float
    hidden: bool


@dataclass(frozen=True)
class Releases:
    """Where the stick came to rest each time it was let go."""

    count: int
    average_offset: float
    farthest_offset: float
    hidden: bool


@dataclass(frozen=True)
class Circle:
    """The edge. ``outline`` is how far it got in each direction, 1.0 being full."""

    average_error: float
    shortest_reach: float
    farthest_reach: float
    outline: tuple[Optional[float], ...]

    @property
    def missing(self) -> int:
        """Directions it never got far enough in, or wasn't moved in."""

        return self.outline.count(None)


@dataclass(frozen=True)
class Trigger:
    lowest: float
    highest: float


@dataclass(frozen=True)
class CheckSettings:
    """The controller settings that change what the check finds, if they were read."""

    polling_hz: Optional[int] = None
    step_size: Optional[int] = None
    center_deadzone: Optional[int] = None
    outer_deadzone: Optional[int] = None


@dataclass(frozen=True)
class StickRecord:
    measured_at_utc: str
    rest: Optional[Rest] = None
    releases: Optional[Releases] = None
    circle: Optional[Circle] = None
    trigger: Optional[Trigger] = None
    settings: CheckSettings = CheckSettings()

    @property
    def empty(self) -> bool:
        return not any((self.rest, self.releases, self.circle, self.trigger))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "StickRecord":
        """Raises ``ValueError`` for anything :meth:`to_dict` couldn't have written."""

        measured_at = payload.get("measured_at_utc")
        if not isinstance(measured_at, str):
            raise ValueError("StickRecord requires str measured_at_utc")
        parts: dict[str, Any] = {}
        for name, kind in _PARTS.items():
            part = payload.get(name)
            if part is None:
                continue
            if not isinstance(part, Mapping):
                raise ValueError(f"StickRecord.{name} must be a mapping")
            parts[name] = kind(
                **{
                    key: _checked(f"{name}.{key}", part.get(key), declared)
                    for key, declared in kind.__annotations__.items()
                }
            )
        return cls(measured_at_utc=measured_at, **parts)


_PARTS = {
    "rest": Rest,
    "releases": Releases,
    "circle": Circle,
    "trigger": Trigger,
    "settings": CheckSettings,
}


def _checked(name: str, value: Any, declared: str) -> Any:
    if value is None and declared.startswith("Optional["):
        return None
    if declared == "bool":
        if isinstance(value, bool):
            return value
    elif declared.startswith("tuple["):
        if isinstance(value, (list, tuple)) and len(value) == DIRECTIONS:
            return tuple(_checked(name, v, "Optional[float]") for v in value)
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if "int" in declared:
            if int(value) == value:
                return int(value)
        elif math.isfinite(value):
            return float(value)
    raise ValueError(f"StickRecord.{name} can't be {value!r}")


__all__ = [
    "CheckSettings",
    "Circle",
    "DIRECTIONS",
    "Releases",
    "Rest",
    "StickRecord",
    "Trigger",
]
