"""The stick curves: the shapes that can be picked, and moving one point."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from zd_app.services.settings_service import SensitivityAnchor


def _curve(xs: Sequence[int], ys: Sequence[int]) -> tuple[SensitivityAnchor, ...]:
    return tuple(SensitivityAnchor(x, y) for x, y in zip(xs, ys))


# For firmware that only knows three points.
PRESETS = {
    "Default": _curve((0, 50, 100), (0, 50, 100)),
    "Instant": _curve((25, 26, 100), (25, 42, 100)),
    "Balanced": _curve((54, 86, 100), (54, 61, 100)),
    "Delayed": _curve((24, 86, 100), (24, 58, 100)),
    "High Performance": _curve((24, 54, 100), (24, 80, 100)),
}
_EIGHT = (0, 14, 28, 42, 57, 71, 85, 100)
PRESETS_8POINT = {
    "Linear": _curve(_EIGHT, _EIGHT),
    "Smooth": _curve(_EIGHT, (0, 7, 15, 25, 38, 54, 74, 100)),
    "Balanced": _curve(_EIGHT, (0, 10, 22, 38, 58, 74, 88, 100)),
    "Aggressive": _curve(_EIGHT, (0, 26, 46, 62, 75, 85, 93, 100)),
}


def move_point(
    points: Sequence[SensitivityAnchor], i: int, x: int, y: int
) -> tuple[SensitivityAnchor, ...]:
    """Put one point somewhere else. It stops at its neighbours, so the curve never falls."""

    low = points[i - 1] if i else SensitivityAnchor(0, 0)
    high = points[i + 1] if i + 1 < len(points) else SensitivityAnchor(100, 100)
    moved = replace(
        points[i], x=max(low.x, min(high.x, x)), y=max(low.y, min(high.y, y))
    )
    return (*points[:i], moved, *points[i + 1:])
