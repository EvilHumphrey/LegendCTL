"""The app's pictures, each loaded when it's first shown."""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import dearpygui.dearpygui as dpg

logger = logging.getLogger(__name__)

_REGISTRY = "pictures"


def folder() -> Path:
    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    else:
        base = Path(__file__).resolve().parents[2]
    return base / "assets" / "pictures"


def picture(name: str) -> str | None:
    """The tag to draw ``name``.png with, or None if it can't be loaded."""

    tag = f"picture.{name}"
    if dpg.does_item_exist(tag):
        return tag
    path = folder() / f"{name}.png"
    loaded = dpg.load_image(str(path)) if path.exists() else None
    if loaded is None:
        logger.warning("Picture missing: %s", path.name)
        return None
    if not dpg.does_item_exist(_REGISTRY):
        dpg.add_texture_registry(tag=_REGISTRY)
    width, height, _channels, data = loaded
    dpg.add_static_texture(width, height, data, tag=tag, parent=_REGISTRY)
    return tag
