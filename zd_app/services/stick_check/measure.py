"""Turns the readings of one Stick Check step into figures.

Each function returns ``None`` when the readings can't support an answer, and the
page then offers the step again.
"""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from itertools import pairwise, product
from statistics import fmean, linear_regression, median, pstdev
from typing import Optional, Sequence

from zd_app.services.circularity import CircularitySweep
from zd_app.services.stick_check.sampling import Sample
from zd_app.storage.stick_check_models import DIRECTIONS, Circle, Releases, Rest, Trigger


Place = tuple[float, float]  # In percent of full travel, from the true center.
Point = tuple[int, float, float]  # When, and where.

# A spike goes at least this far from where the stick rests, in any direction, and
# is less than half of that away again within that time.
SPIKE_MIN = 1.0
SPIKE_MAX_NS = 10_000_000
JITTER_BLOCK_NS = 250_000_000
# Where the stick rests is worked out this often, from a block of readings around it.
BASE_EVERY_NS = 25_000_000
# Not at rest: it wandered, was touched, or was held somewhere else. A quick touch is
# over soon, so that's looked at in short times.
TOUCH_NS = 10_000_000
REST_MAX_WANDER = 3.0
REST_MAX_OFFSET = 25.0

# A release starts beyond the first and ends within the second.
PUSHED = 50.0
LET_GO = 25.0
SETTLE_BLOCK_NS = 50_000_000
SETTLE_BLOCKS = 5
SHORTEST_STAY_NS = SETTLE_BLOCKS * SETTLE_BLOCK_NS
SETTLE_WITHIN = 0.6
# In percent a second. A stick that creeps on faster than that hasn't settled.
SETTLE_CREEP = 1.2
CREEP_EVERY_NS = 10_000_000
# Without readings for longer than this, nobody knows how long the stick stayed where.
RELEASE_MAX_GAP_NS = 25_000_000
MIN_IN_BLOCK = 10
MIN_RELEASES = 3
# So many of the readings are exactly 0 if a deadzone hides where it settled. The rest
# can be from the start of the next push.
HIDDEN_SHARE = 0.9

# Closer in than this is on the way to the edge, not at it.
EDGE = 0.70
MIN_DIRECTIONS = 65
MIN_TRIGGER_TRAVEL = 25.0


def points_of(samples: Sequence[Sample], side: str) -> list[Point]:
    if side == "left":
        return [(s.time_ns, s.left_x / 327.67, s.left_y / 327.67) for s in samples]
    return [(s.time_ns, s.right_x / 327.67, s.right_y / 327.67) for s in samples]


def measure_rest(samples: Sequence[Sample], side: str) -> Optional[Rest]:
    """How much the untouched stick moves by itself, or ``None`` if it was touched.

    Jitter is measured inside short blocks of time, so a slow drift doesn't count
    as jitter. Small moves do, because sticks also make them by themselves. But not
    at the very start and end, where a hand may just be leaving or coming back.
    Nothing is carried across a gap too long to time a spike in.
    """

    points = points_of(samples, side)
    runs = _runs(points, SPIKE_MAX_NS)
    spikes = 0
    largest = 0.0
    squares = [0.0, 0.0]
    used = used_blocks = 0
    seconds = 0.0
    hidden = True
    centers: list[Place] = []
    briefly: list[Place] = []
    for run in runs:
        seconds += (run[-1][0] - run[0][0]) / 1e9
        bases = _bases(run)
        in_spike = [False] * len(run)
        for start, end, size in _spikes(run, bases):
            in_spike[start:end] = [True] * (end - start)
            spikes += 1
            largest = max(largest, size)
        calm = []
        for point, base, hit in zip(run, bases, in_spike):
            if hit:
                continue
            if _apart(point[1:], base) > REST_MAX_WANDER:
                return None
            calm.append(point)
        briefly += [_middle(part) for part in _blocks(calm, TOUCH_NS).values() if len(part) > 2]
        for block in _blocks(calm, JITTER_BLOCK_NS).values():
            if len(block) < MIN_IN_BLOCK:
                continue
            # Shorter times, so that a quick move can't hide in the middle of a block.
            short = _blocks(block, BASE_EVERY_NS).values()
            centers += [_middle(part) for part in short if len(part) > 2]
            if (
                block[0][0] - points[0][0] < JITTER_BLOCK_NS
                or points[-1][0] - block[-1][0] < JITTER_BLOCK_NS
            ):
                continue
            used += len(block)
            used_blocks += 1
            hidden = hidden and not any(x or y for _, x, y in block)
            for axis in (1, 2):
                mean = fmean(p[axis] for p in block)
                squares[axis - 1] += sum((p[axis] - mean) ** 2 for p in block)
    if (
        seconds < 1.0
        or used_blocks < 4
        or not centers
        or _spread(centers) > REST_MAX_WANDER
        or max(math.hypot(*center) for center in centers) > REST_MAX_OFFSET
        or _farthest([*centers, *briefly]) > REST_MAX_WANDER
    ):
        return None
    return Rest(
        jitter=round(math.sqrt(max(squares) / used), 3),
        spikes_per_second=round(spikes / seconds, 2),
        largest_spike=round(largest, 2),
        hidden=hidden and not spikes,
    )


def measure_releases(samples: Sequence[Sample], side: str) -> Optional[Releases]:
    """Where the stick settles after each push, measured from the true center."""

    points = points_of(samples, side)
    step = _step(points)
    rests: list[Place] = []
    hidden = True
    coming_back: list[Point] = []
    pushed = missed = False
    before = points[0][0] if points else 0
    for point in [*points, (0, 100.0, 0.0)]:  # Ends the last one.
        radius = math.hypot(point[1], point[2])
        missed = missed or point[0] - before > RELEASE_MAX_GAP_NS
        before = point[0]
        if radius < LET_GO:
            if pushed:
                coming_back.append(point)
            continue
        if coming_back:
            settled = [] if missed else _settled(coming_back, step)
            if settled:
                rests.append(_middle(settled))
                zeros = sum(1 for _, x, y in settled if not (x or y))
                hidden = hidden and zeros >= HIDDEN_SHARE * len(settled)
            # Only if it just passed through is it still on its way back from that push.
            pushed = coming_back[-1][0] - coming_back[0][0] < SHORTEST_STAY_NS
            coming_back = []
        # It can have been let go during a pause.
        pushed = pushed and not missed or radius > PUSHED
        missed = False
    if len(rests) < MIN_RELEASES:
        return None
    offsets = [math.hypot(x, y) for x, y in rests]
    return Releases(
        count=len(rests),
        average_offset=round(fmean(offsets), 2),
        farthest_offset=round(max(offsets), 2),
        hidden=hidden,
    )


def measure_circle(samples: Sequence[Sample], side: str) -> Optional[Circle]:
    """How far the stick got in each direction while it went around the edge.

    A direction where it never got as far as ``EDGE`` stays open, whether the stick
    doesn't reach it or the person skipped it. The page says so if there are any.
    """

    sweep = CircularitySweep(bin_count=DIRECTIONS, min_radius=EDGE)
    for _, x, y in points_of(samples, side):
        sweep.add_sample(x / 100, y / 100)
    outline = tuple(round(r, 3) if r else None for r in sweep.reach)
    reached = [r for r in outline if r is not None]
    if len(reached) < MIN_DIRECTIONS:
        return None
    return Circle(
        average_error=round(sweep.avg_error_pct, 2),
        shortest_reach=round(min(reached) * 100, 1),
        farthest_reach=round(max(reached) * 100, 1),
        outline=outline,
    )


def measure_trigger(samples: Sequence[Sample], side: str) -> Optional[Trigger]:
    values = [s.left_trigger if side == "left" else s.right_trigger for s in samples]
    if not values or (max(values) - min(values)) / 2.55 < MIN_TRIGGER_TRAVEL:
        return None
    return Trigger(lowest=round(min(values) / 2.55, 1), highest=round(max(values) / 2.55, 1))


def _runs(points: Sequence[Point], max_gap_ns: int) -> list[list[Point]]:
    """The readings, split wherever there was a longer pause."""

    runs: list[list[Point]] = []
    for point in points:
        if not runs or point[0] - runs[-1][-1][0] > max_gap_ns:
            runs.append([])
        runs[-1].append(point)
    return runs


def _blocks(points: Sequence[Point], length_ns: int) -> dict[int, list[Point]]:
    """The readings of each stretch of that length, by its number from the first one."""

    blocks: dict[int, list[Point]] = {}
    for point in points:
        blocks.setdefault((point[0] - points[0][0]) // length_ns, []).append(point)
    return blocks


def _middle(points: Sequence[Point]) -> Place:
    return median(p[1] for p in points), median(p[2] for p in points)


def _apart(a: Sequence[float], b: Sequence[float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _spread(centers: Sequence[Place]) -> float:
    return max(_apart(a, b) for a in centers for b in centers)


def _farthest(places: Sequence[Place]) -> float:
    """How far it got from where it mostly was."""

    middle = median(x for x, _ in places), median(y for _, y in places)
    return max(_apart(place, middle) for place in places)


def _step(points: Sequence[Point]) -> float:
    """The smallest move the stick can report. It can go that far without a sign of it."""

    gaps = []
    for axis in (1, 2):
        places = sorted({point[axis] for point in points})
        gaps.append(min((b - a for a, b in pairwise(places)), default=0.0))
    return math.hypot(*gaps)


def _still(places: Sequence[tuple[int, Place]], step: float, *, surely: bool = True) -> bool:
    """Whether it stayed there, without creeping on. Turning around isn't staying.

    ``places`` is where it was in each 10 ms, with their numbers. Without ``surely``,
    whether it can have stayed there, as far as jitter lets anyone tell.
    """

    middle = median(x for _, (x, _) in places), median(y for _, (_, y) in places)
    line = [
        (number * CREEP_EVERY_NS / 1e9, *place)
        for number, place in places
        if _apart(place, middle) < SPIKE_MIN + step
    ]
    half = len(line) // 2
    if half < 3 or len(line) < len(places) / 2:
        return False  # Most of it was somewhere else.
    speed, error = _speed(line)
    # It can look slower or faster by one step in that time than it was.
    unseen = step / (len(places) * CREEP_EVERY_NS / 1e9)
    halves = (_speed(line[:half]), _speed(line[half:]))
    if not surely:
        return speed - 3 * error - unseen <= SETTLE_CREEP and all(
            s - 3 * e - 2 * unseen <= SETTLE_CREEP for s, e in halves
        )
    return speed + error + unseen <= SETTLE_CREEP and all(
        s - e <= SETTLE_CREEP for s, e in halves
    )


def _speed(line: Sequence[tuple[float, float, float]]) -> tuple[float, float]:
    """How fast it moved on in percent a second, and how far jitter can have bent that.

    It's the slope of a straight line through where it was in equal short times. So it
    doesn't matter when there were more readings, or that it goes in small steps.
    """

    times = [time for time, _, _ in line]
    slopes, off = [], 0.0
    for axis in (1, 2):
        places = [point[axis] for point in line]
        slope, start = linear_regression(times, places)
        slopes.append(slope)
        off += fmean((y - start - slope * time) ** 2 for time, y in zip(times, places))
    return math.hypot(*slopes), math.sqrt(off / len(times)) / pstdev(times)


def _bases(run: Sequence[Point]) -> list[Place]:
    """Where the stick rested around each reading. A spike is too short to move that."""

    times = [point[0] for point in run]
    bases: list[Place] = []
    for number, block in _blocks(run, BASE_EVERY_NS).items():
        around = times[0] + number * BASE_EVERY_NS + BASE_EVERY_NS // 2
        first = bisect_left(times, around - JITTER_BLOCK_NS // 2)
        last = bisect_right(times, around + JITTER_BLOCK_NS // 2)
        bases += [_middle(run[first:last])] * len(block)
    return bases


def _spikes(run: Sequence[Point], bases: Sequence[Place]) -> list[tuple[int, int, float]]:
    """Each spike: its first reading, the first one after it, and how far it went."""

    away = [_apart(point[1:], base) for point, base in zip(run, bases)]
    found = []
    end = 0
    for start in range(1, len(run)):
        if start < end or away[start] < SPIKE_MIN / 2:
            continue
        end = start
        while end < len(run) and away[end] >= SPIKE_MIN / 2:
            end += 1
        if (
            end < len(run)
            and away[start - 1] < SPIKE_MIN / 2
            and run[end][0] - run[start][0] <= SPIKE_MAX_NS
            and max(away[start:end]) >= SPIKE_MIN
            # Back where it came from. Otherwise it moved, and that's not a spike.
            and _apart(run[start - 1][1:], run[end][1:]) < SPIKE_MIN / 2
        ):
            found.append((start, end, max(away[start:end])))
    return found


def _settled(points: Sequence[Point], step: float) -> list[Point]:
    """The readings of the longest time it stayed in one place, or none if it didn't.

    On its way there, and when it's pushed again, the stick can look still for a
    while. That's shorter than the time it rests. If jitter hides whether it rested
    somewhere else for longer, nobody knows where it settled.
    """

    longest: list[Point] = []
    size = SETTLE_BLOCKS + 1
    per_block = SETTLE_BLOCK_NS // CREEP_EVERY_NS
    blocks = _blocks(points, SETTLE_BLOCK_NS)
    blocks.popitem()  # The last one ends early.
    places = {n: _middle(block) for n, block in blocks.items() if len(block) >= MIN_IN_BLOCK}
    parts = {n: _middle(part) for n, part in _blocks(points, CREEP_EVERY_NS).items()}
    for count, first in product(range(len(places), size, -1), places):
        if not _in_one_place([places.get(n) for n in range(first, first + count)]):
            continue
        # It came or left in the first and the last one, so they don't count.
        stay = range(first + 1, first + count - 1)
        if _still([(n, where) for n, where in parts.items() if n // per_block in stay], step):
            size = count
            longest = [point for n in stay for point in blocks[n]]
            break
    # How the blocks fall can make a stay look up to one longer or shorter.
    if not longest or _maybe_elsewhere(points, _middle(longest), size - 1, step):
        return []
    return longest


def _maybe_elsewhere(points: Sequence[Point], settled: Place, count: int, step: float) -> bool:
    """Whether it may have stayed for ``count`` blocks in another place than ``settled``."""

    near = 2 * SETTLE_WITHIN
    per_block = SETTLE_BLOCK_NS // CREEP_EVERY_NS
    places = {n: _middle(block) for n, block in _blocks(points, SETTLE_BLOCK_NS).items()}
    parts = {n: _middle(part) for n, part in _blocks(points, CREEP_EVERY_NS).items()}
    for first in places:
        seen = [places[n] for n in range(first, first + count) if n in places]
        if first + count - 1 not in places or not _in_one_place(seen, near):
            continue
        stay = range(first + 1, first + count - 1)
        maybe = [(n, where) for n, where in parts.items() if n // per_block in stay]
        where = median(x for _, (x, _) in maybe), median(y for _, (_, y) in maybe)
        if _apart(where, settled) > near and _still(maybe, step, surely=False):
            return True
    return False


def _in_one_place(places: Sequence[Optional[Place]], within: float = SETTLE_WITHIN) -> bool:
    if None in places:
        return False
    middle = median(x for x, _ in places), median(y for _, y in places)
    return all(_apart(place, middle) <= within for place in places)


__all__ = ["measure_circle", "measure_releases", "measure_rest", "measure_trigger"]
