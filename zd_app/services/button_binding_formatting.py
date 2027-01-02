"""Honest display formatting for cached controller button bindings.

Several screens show the same cached ``button_bindings``. Keep the
mapping-to-text decision here so the H1 honest-abstention guard (unmodeled kinds render as raw bytes, never a
fabricated button name) cannot drift between screens.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from zd_app.i18n import listed, t
from zd_app.services.restore_field_formatting import format_field_value
from zd_app.services.settings_service import (
    ButtonMapping,
    ButtonSlot,
    ControllerButtonTarget,
)


UNKNOWN_BINDING_GLYPH = "—"

_WORD_SLOTS = frozenset({"UP", "RIGHT", "DOWN", "LEFT", "BACK", "START"})


@dataclass(frozen=True)
class ButtonBindingDisplay:
    text: str
    color_role: str
    show_unknown_tooltip: bool = False
    remapped_tag: str = ""


def format_slot_names(names: Iterable[str]) -> str:
    """Slot names as they're labelled in the button editor."""

    return listed(
        name.capitalize() if name in _WORD_SLOTS else name for name in names
    )


def kept_notes(names: Iterable[str]) -> list[tuple[str, str]]:
    """What to say about buttons that were left alone: text keys and the buttons."""

    names = list(names)
    return [("apply.result.macros_kept", format_slot_names(names))] if names else []


def button_says(mapping: ButtonMapping) -> str:
    """What a front button does, when it isn't one controller button."""

    if mapping.is_writable or (mapping.target_kind, mapping.target_low) == (0x01, 0x00):
        return format_field_value("", mapping)
    return t("controller.back_paddles.macro" if mapping.target_kind == 0x03 else "page.buttons.other")


def slot_identity_target(slot: ButtonSlot) -> ControllerButtonTarget | None:
    """Return the target that means ``slot`` is unremapped, if modeled."""

    return ControllerButtonTarget.__members__.get(slot.name)


def format_button_binding(
    slot: ButtonSlot, mapping: ButtonMapping | None
) -> ButtonBindingDisplay:
    """Format one cached button binding for display, without DPG access."""

    if mapping is None:
        return ButtonBindingDisplay(
            text=UNKNOWN_BINDING_GLYPH,
            color_role="muted",
            show_unknown_tooltip=True,
        )

    if mapping.target_kind != 0x01 or mapping.target_low != 0x00:
        return ButtonBindingDisplay(
            text=(
                f"kind=0x{mapping.target_kind:02X} "
                f"low=0x{mapping.target_low:02X} "
                f"val=0x{mapping.target_value:02X}"
            ),
            color_role="accent",
        )

    try:
        target = ControllerButtonTarget(mapping.target_value)
    except ValueError:
        return ButtonBindingDisplay(
            text=f"0x{mapping.target_value:02X}",
            color_role="accent",
        )

    identity = slot_identity_target(slot)
    is_remap = identity is None or target.value != identity.value
    if is_remap:
        return ButtonBindingDisplay(
            text=target.name,
            color_role="accent",
            remapped_tag=t("controller.buttons.current.remapped_tag"),
        )
    return ButtonBindingDisplay(text=target.name, color_role="muted")


__all__ = [
    "ButtonBindingDisplay",
    "UNKNOWN_BINDING_GLYPH",
    "format_button_binding",
    "slot_identity_target",
]
