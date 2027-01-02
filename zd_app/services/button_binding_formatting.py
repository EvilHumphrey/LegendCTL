"""What to call the buttons, and what a front button does."""

from __future__ import annotations

from collections.abc import Iterable

from zd_app.i18n import listed, t
from zd_app.services.restore_field_formatting import format_field_value
from zd_app.services.settings_service import ButtonMapping, ButtonSlot


def format_slot_names(names: Iterable[str]) -> str:
    """Buttons as the pages call them. The extra buttons are called what they are."""

    return listed(
        t(f"controller.back_paddles.target.{name}") if name in ButtonSlot.__members__ else name
        for name in names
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
