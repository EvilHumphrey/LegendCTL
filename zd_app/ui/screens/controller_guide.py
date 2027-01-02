"""Controller Guide: what people do on the controller itself, from ZD's manual.

Only text. Nothing here reads or changes the controller.
"""

from __future__ import annotations

import dearpygui.dearpygui as dpg

from zd_app.i18n import t
from zd_app.ui.components import card
from zd_app.ui.themes import SPACE_MD
from zd_app.ui.typography import helper_text, screen_title, section_title


TAG_ROOT = "controller_guide_root"

# In the order they're shown.
CALIBRATION = ("sticks", "triggers", "motion")
SHORTCUTS = ("profile", "map", "clear", "turbo", "mode", "reset")
FIRMWARE = ("version", "targets", "after")

_NAME_WIDTH = 180


def build(shell, parent: str) -> None:
    with dpg.child_window(
        parent=parent, tag=TAG_ROOT, autosize_x=True, autosize_y=True, border=False
    ):
        screen_title(t("nav.controller_guide"))
        helper_text(t("controller_guide.subtitle"), wrap=0)
        dpg.add_spacer(height=SPACE_MD)
        with card(fit=True):
            section_title(t("controller_guide.calibration.title"))
            dpg.add_text(t("controller_guide.calibration.intro"), wrap=0)
            _steps(shell, "calibration", CALIBRATION)
        dpg.add_spacer(height=SPACE_MD)
        with card(fit=True):
            section_title(t("controller_guide.shortcuts.title"))
            _steps(shell, "shortcuts", SHORTCUTS)
        dpg.add_spacer(height=SPACE_MD)
        with card(fit=True):
            section_title(t("controller_guide.firmware.title"))
            for name in FIRMWARE:
                dpg.add_text(t(f"controller_guide.firmware.{name}"), wrap=0)


def _steps(shell, group: str, names: tuple[str, ...]) -> None:
    with dpg.table(header_row=False, policy=dpg.mvTable_SizingFixedFit):
        dpg.add_table_column(width_fixed=True, init_width_or_weight=_NAME_WIDTH)
        dpg.add_table_column(width_stretch=True)
        for name in names:
            with dpg.table_row():
                dpg.add_text(
                    t(f"controller_guide.{group}.{name}"),
                    color=shell.COLORS["muted"],
                    wrap=_NAME_WIDTH,
                )
                dpg.add_text(t(f"controller_guide.{group}.{name}.how"), wrap=0)
