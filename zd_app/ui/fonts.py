"""Font registry for Inter, Noto Sans SC, and JetBrains Mono."""

from __future__ import annotations

import logging
import warnings
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Callable, Optional

import dearpygui.dearpygui as dpg

from zd_app.ui.themes import FONT_SIZE


logger = logging.getLogger(__name__)

FONT_HANDLES: dict[tuple[str, str], int] = {}

# What a font is for, and its size in themes.FONT_SIZE. That one is the size on the
# website. Dear PyGui takes the height of a line, which is more: 1.21 times the size
# for Inter and 1.448 times for both Noto fonts.
_SIZES = {
    "title": "title", "header": "header.h1", "h2": "header.h2", "body": "body", "helper": "helper",
}


def _font_dir() -> Path:
    import sys

    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
        return base / "assets" / "fonts"
    return Path(__file__).resolve().parents[2] / "assets" / "fonts"


def _safe_add_font(path: Path, size: int, label: str) -> Optional[int]:
    if not path.exists():
        logger.warning("Font missing: %s (%s)", label, path)
        return None
    try:
        return dpg.add_font(str(path), size)
    except Exception as exc:
        logger.warning("Failed to load font %s: %s", path.name, exc)
        return None


def _add_font_with_ranges(
    path: Path,
    size: int,
    label: str,
    *range_hints: Callable[[], int],
    force_ranges: bool = False,
) -> Optional[int]:
    if not path.exists():
        logger.warning("CJK font missing: %s (%s)", label, path)
        return None
    try:
        font_id = dpg.add_font(str(path), size)
        # ``force_ranges`` registers the glyph ranges regardless of DPG version.
        # Measured on dpg 2.2 (2026-07-18 ko wiring): WITHOUT an explicit range
        # hint, Hangul renders as the fallback/tofu box (get_text_size for a
        # Hangul string equals a same-length private-use control), and WITH the
        # Korean range hint it rasterizes at real advances. The
        # ``_needs_explicit_cjk_range`` gate (skip on dpg>=2) assumes 2.x
        # auto-loads CJK, which holds only on ImGui-1.92+ dynamic-atlas builds;
        # the Korean and zh-CN paths therefore force their declared ranges so
        # neither depends on version-specific CJK auto-load behavior.
        if force_ranges or _needs_explicit_cjk_range():
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                for range_hint in range_hints:
                    dpg.add_font_range_hint(range_hint(), parent=font_id)
        return font_id
    except Exception as exc:
        logger.warning("Failed to load CJK font %s: %s", path.name, exc)
        return None


def _add_font_with_cjk(path: Path, size: int, label: str) -> Optional[int]:
    """Load Noto Sans SC for Chinese UI and the Korean picker autonym."""

    return _add_font_with_ranges(
        path,
        size,
        label,
        lambda: dpg.mvFontRangeHint_Chinese_Full,
        lambda: dpg.mvFontRangeHint_Korean,
        force_ranges=True,
    )


def _add_font_with_korean(path: Path, size: int, label: str) -> Optional[int]:
    # force_ranges: Korean must render on every dpg 2.x, not only where 2.x
    # auto-loads CJK glyphs (see _add_font_with_ranges). Chinese_Full is also
    # forced here (not just Korean) because it is the range hint that carries
    # General Punctuation (U+2000-U+206F): without it, em dash/en dash/ellipsis
    # in ko strings render as tofu even though Hangul itself is fine.
    return _add_font_with_ranges(
        path,
        size,
        label,
        lambda: dpg.mvFontRangeHint_Chinese_Full,
        lambda: dpg.mvFontRangeHint_Korean,
        force_ranges=True,
    )


def _record_font(key: tuple[str, str], font_id: Optional[int]) -> None:
    if font_id is not None:
        FONT_HANDLES[key] = font_id


def _needs_explicit_cjk_range() -> bool:
    try:
        major = int(version("dearpygui").split(".", 1)[0])
    except (PackageNotFoundError, ValueError):
        return True
    return major < 2


def register_fonts() -> dict[tuple[str, str], int]:
    """Load bundled fonts into Dear PyGui and return registered handles."""

    FONT_HANDLES.clear()
    fdir = _font_dir()
    logger.info("Loading fonts from %s", fdir)

    with dpg.font_registry():
        inter_regular = fdir / "Inter-Regular.ttf"
        inter_semibold = fdir / "Inter-SemiBold.ttf"
        jb_mono = fdir / "JetBrainsMono-Regular.ttf"
        noto_sc_regular = fdir / "NotoSansSC-Regular.otf"
        noto_sc_semibold = fdir / "NotoSansSC-SemiBold.otf"
        noto_kr_regular = fdir / "NotoSansKR-Regular.ttf"
        noto_kr_semibold = fdir / "NotoSansKR-SemiBold.ttf"

        for purpose, role in _SIZES.items():
            weight = "Regular" if purpose in ("body", "helper") else "SemiBold"
            for locale, (family, line, add) in {
                "en": ({"Regular": inter_regular, "SemiBold": inter_semibold}, 1.21, _safe_add_font),
                "zh-CN": (
                    {"Regular": noto_sc_regular, "SemiBold": noto_sc_semibold}, 1.448,
                    _add_font_with_cjk,
                ),
                "ko": (
                    {"Regular": noto_kr_regular, "SemiBold": noto_kr_semibold}, 1.448,
                    _add_font_with_korean,
                ),
            }.items():
                size = round(FONT_SIZE[role] * line)
                _record_font(
                    (purpose, locale), add(family[weight], size, f"{purpose} {locale} {size}")
                )
        mono = _safe_add_font(jb_mono, FONT_SIZE["mono"], "JetBrains Mono Regular 13")
        _record_font(("mono", "en"), mono)
        _record_font(("mono", "zh-CN"), mono)

    return FONT_HANDLES


def bind_default_font(locale: str = "en") -> None:
    """Bind the body font for the given locale as the global default."""

    handle = font_for("body", locale)
    if handle is None:
        logger.warning("Body font for locale %s not loaded; using Dear PyGui default", locale)
        return
    dpg.bind_font(handle)


def font_for(purpose: str, locale: str) -> Optional[int]:
    """Look up a font handle by purpose and locale, falling back to English."""

    return FONT_HANDLES.get((purpose, locale)) or FONT_HANDLES.get((purpose, "en"))
