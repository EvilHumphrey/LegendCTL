"""What the user changed on the pages and hasn't applied yet.

One :class:`Draft` belongs to one of the controller's profiles. The pages show
its values and put edits in it, so leaving a page, or another profile being
looked at, loses nothing. Apply sends :meth:`Draft.to_send`.
"""

from __future__ import annotations

from collections.abc import Collection, Iterator
from dataclasses import fields, replace
from typing import Any, NamedTuple

from zd_app.services.settings_service import ControllerSnapshot, empty_controller_snapshot

# These hold one value per button, light or extra button.
_SEVERAL = ("button_bindings", "lighting_zones", "back_paddle_bindings")
# These hold parts that are edited one by one.
_IN_PARTS = (
    "vibration", "trigger_left", "trigger_right", "deadzones", "axis_inversion_left",
    "axis_inversion_right", "lighting_zones",
)
# LegendCTL never sends motion settings.
_FIELDS = tuple(f.name for f in fields(ControllerSnapshot) if f.name != "motion_settings")


class Change(NamedTuple):
    field: str
    slot: Any = None


class Draft:
    """The settings of one profile as last read, and what they should become."""

    def __init__(self, read: ControllerSnapshot) -> None:
        self.read = read
        self._edits: dict[Change, Any] = {}
        # Until the next read: what went out, what the page showed since sending began,
        # and for an edit to something the last read missed, what it was before.
        self._sent: dict[Change, tuple] = {}
        self._shown: dict[Change, tuple] = {}
        self._before: dict[Change, Any] = {}
        # The edits that are as a saved profile put them, and not the user.
        self._taken: set[Change] = set()
        self._about: tuple[Any, ...] = ()

    @property
    def about(self) -> tuple[Any, ...]:
        """What the user should know about these edits, as long as there are any."""

        return self._about

    @about.setter
    def about(self, notes: tuple[Any, ...]) -> None:
        self._about = notes if self._edits else ()

    def was(self, field: str, slot: Any = None) -> Any:
        """What the controller had when it was last read. None if that didn't work."""

        value = getattr(self.read, field)
        return (value or {}).get(slot) if field in _SEVERAL else value

    def get(self, field: str, slot: Any = None) -> Any:
        """What the page shows."""

        return self._edits.get(Change(field, slot), self.was(field, slot))

    def put(self, field: str, value: Any, slot: Any = None) -> None:
        """Change a setting. One that couldn't be read can't be changed.

        Back to what it was is no change, unless something else is on its way.
        """

        change = Change(field, slot)
        now, shown = self.get(*change), self._shown.get(change, ())
        if now is None:
            return
        if value != now:
            self._taken.discard(change)
        if shown and now not in shown:
            self._shown[change] = shown = (*shown, now)
        if all(value == known for known in (self.was(*change), *shown)):
            self._edits.pop(change, None)
            self.about = self._about
        else:
            self._edits[change] = value

    def edits(self) -> dict[Change, Any]:
        """A copy of them, to see later which ones are still the same."""

        return dict(self._edits)

    def changes(self) -> list[Change]:
        """What was edited, in the order of the settings."""

        return sorted(
            self._edits,
            key=lambda c: (_FIELDS.index(c.field), c.slot.value if c.slot is not None else 0),
        )

    def shape(self) -> tuple:
        """What the pages' layout depends on: what there is, and any macros and keys."""

        slots = {
            name: {
                slot: value if _special(value) else None
                for slot, value in (getattr(self.read, name) or {}).items()
            }
            for name in _SEVERAL
        }
        for field, slot in self._edits:
            if field in _SEVERAL:
                slots[field].setdefault(slot, None)
        return tuple(slots.get(name, self.get(name) is not None) for name in _FIELDS)

    def discard(self) -> None:
        self._edits.clear()
        self._before.clear()
        self._taken.clear()
        self.about = ()

    def read_again(self, read: ControllerSnapshot, *, wrote: bool = False) -> None:
        """Keep the edits on top of what the controller has now.

        Of a setting with parts, only the parts that were edited are kept.
        An edit to a setting that couldn't be read this time stays, with the older
        value below it. Nothing else may be lost because of one missed answer.
        After something was sent (``wrote``) that value may be gone, so then
        nothing is below it.
        """

        edits, before, sent, shown = self._edits, self._before, self._sent, self._shown
        known = {change: self.was(*change) for change in edits}
        taken = set(self._taken)
        self.read = read
        self._edits, self._before, self._sent, self._shown = {}, {}, {}, {}
        for change, value in edits.items():
            was, now = known[change], self.was(*change)
            base = before.get(change) if was is None else was
            if now is None and (wrote or was is None):
                self._edits[change], self._before[change] = value, base
                if change in sent:
                    self._sent[change] = sent[change]
                if change in shown:
                    self._shown[change] = shown[change]
                continue
            if now is None:
                self._put_read(change, was)
            elif change.field in _IN_PARTS and base is not None:
                value = _merged(now, value, base, *shown.get(change, ())) or value
            self.put(change.field, value, change.slot)
        self._taken = taken & set(self._edits)
        self.about = self._about

    def clashes(self, read: ControllerSnapshot) -> list[Change]:
        """The edits to something that ``read`` says was changed elsewhere meanwhile."""

        found = []
        for change in self.changes():
            whole = getattr(read, change.field)
            now = (whole or {}).get(change.slot) if change.field in _SEVERAL else whole
            was, edited = self.was(*change), self._edits[change]
            if was is None:
                was = self._before.get(change)
            ours = (was, *self._sent.get(change, ()), edited)
            if None in (was, now) or now in ours:
                continue
            shown = (was, *self._shown.get(change, ()))
            # The parts that weren't edited aren't sent as they were, so they can't clash,
            # unless the edited ones don't fit with them any more.
            if (
                change.field not in _IN_PARTS
                or _merged(now, edited, *shown) is None
                or any(
                    getattr(now, name) not in [getattr(known, name) for known in ours]
                    for name in _edited_parts(edited, *shown)
                )
            ):
                found.append(change)
        return found

    def update(self, read: ControllerSnapshot) -> None:
        """:meth:`read_again`, but what's missing in ``read`` stays as it was."""

        both = {}
        for name in _FIELDS:
            was, now = getattr(self.read, name), getattr(read, name)
            if name in _SEVERAL:
                both[name] = {**(was or {}), **(now or {})}
            else:
                both[name] = was if now is None else now
        self.read_again(replace(read, **both))

    def take(self, saved: ControllerSnapshot) -> list[str]:
        """Change everything to what was saved. Returns what had to be left out.

        The user's own edits to something that isn't in there stay. Those from the
        profile that was taken before don't, so that two never mix.
        """

        for change in [c for c in self._edits if c in self._taken or is_in(saved, c)]:
            del self._edits[change]
            self._before.pop(change, None)
        self.about = ()
        own = set(self._edits)
        left = []
        for name in _FIELDS:
            value = getattr(saved, name)
            if value is None:
                continue
            if name in _SEVERAL:
                for slot, one in value.items():
                    was = self.was(name, slot)
                    # A macro on a front button couldn't be put back.
                    if was is None or not _writable(one) or (one != was and not _writable(was)):
                        left.append(f"{name}[{slot.name}]")
                    else:
                        self.put(name, one, slot)
                continue
            # A controller uses one kind of curve. The other one is only a rough copy.
            rich = name if name.endswith("_8point") else f"{name}_8point"
            if name.startswith("sensitivity"):
                has_rich = getattr(self.read, rich) is not None
                if has_rich != (name == rich):
                    if getattr(saved, rich.removesuffix("_8point") if name == rich else rich) is None:
                        left.append(name)
                    continue
            was = self.was(name)
            if was is None or (name.startswith("sensitivity") and len(value) != len(was)):
                left.append(name)
            else:
                self.put(name, value)
        self._taken = set(self._edits) - own
        return left

    def sending(self, snapshot: ControllerSnapshot) -> None:
        """This is about to be sent. Call :meth:`sent` with what then went out.

        Whatever is changed on the page after this is a change, also back to what it was.
        """

        for change, _value in _values(snapshot):
            shown = self.get(*change)
            if shown is not None:
                self._shown[change] = (*self._shown.get(change, ()), shown)

    def sent(self, snapshot: ControllerSnapshot) -> None:
        """The controller may have this now, instead of what it had."""

        for change, value in _values(snapshot):
            self._sent[change] = (*self._sent.get(change, ()), value)

    def _put_read(self, change: Change, value: Any) -> None:
        if change.field in _SEVERAL:
            value = {**(getattr(self.read, change.field) or {}), change.slot: value}
        self.read = replace(self.read, **{change.field: value})

    def to_send(self, only: Collection[Change] | None = None) -> ControllerSnapshot:
        """Only what was edited, or of that ``only`` those."""

        sending: dict[str, Any] = {}
        for change in self.changes():
            if only is not None and change not in only:
                continue
            value = self._edits[change]
            if change.field in _SEVERAL:
                sending.setdefault(change.field, {})[change.slot] = value
            else:
                sending[change.field] = value
        return replace(empty_controller_snapshot(), **sending)

    def whole(self) -> ControllerSnapshot:
        """Everything as the pages show it, for saving as a profile.

        A controller with 8-point curves also gives a rough copy of each in three
        points. Next to a curve that was edited that's outdated, so it's left out.
        """

        together = self.read
        for change in self.changes():
            value = self._edits[change]
            if change.field in _SEVERAL:
                value = {**(getattr(together, change.field) or {}), change.slot: value}
            together = replace(together, **{change.field: value})
            if change.field.endswith("_8point"):
                together = replace(together, **{change.field.removesuffix("_8point"): None})
        return together


def is_in(saved: ControllerSnapshot, change: Change) -> bool:
    """Whether ``saved`` says what this should be. A curve counts with either number of points."""

    field, slot = change
    if field in _SEVERAL:
        return slot in (getattr(saved, field) or {})
    fields_ = (field,)
    if field.startswith("sensitivity"):
        three = field.removesuffix("_8point")
        fields_ = (three, f"{three}_8point")
    return any(getattr(saved, name) is not None for name in fields_)


def _values(snapshot: ControllerSnapshot) -> Iterator[tuple[Change, Any]]:
    """Everything that's in there."""

    for name in _FIELDS:
        value = getattr(snapshot, name)
        for slot, one in ((value or {}) if name in _SEVERAL else {None: value}).items():
            if one is not None:
                yield Change(name, slot), one


def _writable(value: Any) -> bool:
    return getattr(value, "is_writable", True)


def _special(value: Any) -> bool:
    """Whether it's something that can be kept, but not made here."""

    return not getattr(value, "is_plain", True) or getattr(value, "macro", None) is not None


def _edited_parts(edited: Any, *known: Any) -> dict[str, Any]:
    """The parts of ``edited`` that aren't as in all of ``known``."""

    return {
        f.name: getattr(edited, f.name)
        for f in fields(edited)
        if any(getattr(edited, f.name) != getattr(one, f.name) for one in known)
    }


def _merged(now: Any, edited: Any, *known: Any) -> Any:
    """``now``, with the :func:`_edited_parts`.

    None if that can't be: a trigger that would end before it starts.
    """

    both = replace(now, **_edited_parts(edited, *known))
    if getattr(both, "range_min", 0) > getattr(both, "range_max", 0):
        return None
    return both
