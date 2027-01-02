"""Visual theme: colors, font sizes, and Dear PyGui theme primitives."""

from __future__ import annotations

import dearpygui.dearpygui as dpg


# The same colors as the website's, in web/app.css. Two roles may only share a color
# in one palette if they share it in the other one too: see repaint().
PALETTES = {
    "dark": {
        "bg.base": (21, 22, 25, 255),
        "bg.surface": (21, 22, 25, 255),
        "bg.card": (29, 30, 34, 255),
        "bg.raised": (42, 43, 48, 255),
        "bg.hover": (54, 56, 62, 255),
        "bg.lift": (75, 77, 85, 255),
        "border.subtle": (43, 44, 49, 255),
        "border.strong": (74, 76, 84, 255),
        "text.primary": (236, 236, 239, 255),
        "text.secondary": (168, 171, 179, 255),
        "text.muted": (140, 143, 152, 255),
        # What's filled with the accent, and what's written or drawn in it.
        "accent.primary": (27, 104, 245, 255),
        "accent.text": (110, 165, 255, 255),
        "accent.hover": (143, 185, 255, 255),
        "accent.muted": (32, 52, 92, 255),
        "on.accent": (255, 255, 254, 255),
        "success": (74, 222, 128, 255),
        "warning": (251, 191, 36, 255),
        "error": (248, 113, 113, 255),
        "danger": (79, 36, 36, 255),
        "danger.hover": (128, 58, 58, 255),
        "danger.active": (178, 81, 81, 255),
        "danger.text": (250, 224, 224, 255),
        # The drawn controller, always see-through.
        "glass": (240, 247, 255, 255),
    },
    "light": {
        "bg.base": (255, 255, 255, 255),
        "bg.surface": (255, 255, 255, 255),
        "bg.card": (243, 243, 245, 255),
        "bg.raised": (236, 236, 239, 255),
        "bg.hover": (226, 226, 230, 255),
        "bg.lift": (254, 254, 254, 255),
        "border.subtle": (228, 229, 232, 255),
        "border.strong": (201, 203, 209, 255),
        "text.primary": (26, 27, 30, 255),
        "text.secondary": (92, 95, 102, 255),
        "text.muted": (112, 115, 123, 255),
        "accent.primary": (10, 108, 255, 255),
        "accent.text": (10, 95, 224, 255),
        "accent.hover": (8, 80, 192, 255),
        "accent.muted": (211, 228, 255, 255),
        "on.accent": (255, 255, 254, 255),
        "success": (21, 122, 58, 255),
        "warning": (143, 86, 0, 255),
        "error": (196, 43, 43, 255),
        "danger": (250, 224, 224, 255),
        "danger.hover": (245, 200, 200, 255),
        "danger.active": (238, 172, 172, 255),
        "danger.text": (150, 26, 26, 255),
        "glass": (52, 60, 74, 255),
    },
}

# The colors on screen. use_palette() changes what's in here, so look a color up
# when it's used and don't keep a copy.
COLORS = dict(PALETTES["dark"])

# Text sizes, the same as the website's. fonts.py loads one font for each, so only
# use a size that's in here.
FONT_SIZE = {
    "title": 30,
    "header.h1": 22,
    "header.h2": 16,
    "body": 15,
    "helper": 14,
    "mono": 13,
}

# Spacing scale (pixels). Use these instead of ad-hoc add_spacer magic numbers
# so vertical rhythm stays consistent across screens. SPACE_LG is the standard
# gap between sections (see section_gap()).
SPACE_MD = 8
SPACE_LG = 16

_LEGACY_NAMES = {
    "bg": "bg.base",
    "panel": "bg.surface",
    "panel_alt": "bg.raised",
    "accent": "accent.text",
    "accent_hover": "accent.hover",
    "muted": "text.secondary",
    "warn": "warning",
    "bad": "error",
    "good": "success",
    "error": "error",
    "success": "success",
    "text": "text.primary",
}
LEGACY_COLOR_ALIASES = {old: COLORS[name] for old, name in _LEGACY_NAMES.items()}


def is_dark() -> bool:
    return COLORS["bg.base"] == PALETTES["dark"]["bg.base"]


def use_palette(name: str) -> None:
    """Make ``COLORS`` the light or the dark ones, for what's built from now on."""

    COLORS.update(PALETTES[name])
    LEGACY_COLOR_ALIASES.update({old: COLORS[new] for old, new in _LEGACY_NAMES.items()})


def faded(name: str, alpha: int) -> tuple[int, int, int, int]:
    """That color, see-through."""

    return (*COLORS[name][:3], alpha)


def repaint(name: str) -> None:
    """Switch to the light or the dark colors, and change what's on screen in place.

    Nothing is built again, so the page stays where it is and edits that aren't
    applied yet stay too. A color that's in neither palette stays as it is.
    """

    before = dict(COLORS)
    use_palette(name)
    change = {before[role][:3]: COLORS[role][:3] for role in before}
    for item in dpg.get_all_items():
        if dpg.get_item_type(item) == "mvAppItemType::mvThemeColor":
            red, green, blue, alpha = (round(part) for part in dpg.get_value(item))
            if (red, green, blue) in change:
                dpg.set_value(item, (*change[red, green, blue], alpha))
            continue
        config = dpg.get_item_configuration(item)
        for key in ("color", "fill"):
            if not isinstance(config.get(key), (list, tuple)) or len(config[key]) != 4:
                continue
            red, green, blue, alpha = (round(part * 255) for part in config[key])
            if alpha > 0 and (red, green, blue) in change:
                dpg.configure_item(item, **{key: (*change[red, green, blue], alpha)})


def section_gap() -> None:
    """Add the standard vertical gap between two sections of a screen."""

    dpg.add_spacer(height=SPACE_LG)


def register_global_theme() -> int:
    """Build and bind the global Dear PyGui theme."""

    with dpg.theme() as theme_id:
        with dpg.theme_component(dpg.mvAll):
            dpg.add_theme_color(dpg.mvThemeCol_WindowBg, COLORS["bg.base"])
            dpg.add_theme_color(dpg.mvThemeCol_PopupBg, COLORS["bg.base"])
            dpg.add_theme_color(dpg.mvThemeCol_TitleBg, COLORS["bg.card"])
            dpg.add_theme_color(dpg.mvThemeCol_TitleBgActive, COLORS["bg.card"])
            dpg.add_theme_color(dpg.mvThemeCol_ScrollbarBg, COLORS["bg.base"])
            dpg.add_theme_color(dpg.mvThemeCol_ScrollbarGrab, COLORS["border.strong"])
            dpg.add_theme_color(dpg.mvThemeCol_ScrollbarGrabHovered, COLORS["text.muted"])
            dpg.add_theme_color(dpg.mvThemeCol_ScrollbarGrabActive, COLORS["text.muted"])
            dpg.add_theme_color(dpg.mvThemeCol_ChildBg, COLORS["bg.surface"])
            dpg.add_theme_color(dpg.mvThemeCol_FrameBg, COLORS["bg.raised"])
            dpg.add_theme_color(dpg.mvThemeCol_FrameBgHovered, COLORS["bg.hover"])
            dpg.add_theme_color(dpg.mvThemeCol_FrameBgActive, COLORS["bg.hover"])
            dpg.add_theme_color(dpg.mvThemeCol_Button, COLORS["bg.raised"])
            dpg.add_theme_color(dpg.mvThemeCol_ButtonHovered, COLORS["bg.hover"])
            dpg.add_theme_color(dpg.mvThemeCol_ButtonActive, COLORS["accent.muted"])
            dpg.add_theme_color(dpg.mvThemeCol_Text, COLORS["text.primary"])
            dpg.add_theme_color(dpg.mvThemeCol_TextDisabled, COLORS["text.muted"])
            dpg.add_theme_color(dpg.mvThemeCol_Border, COLORS["border.subtle"])
            dpg.add_theme_color(dpg.mvThemeCol_Separator, COLORS["border.subtle"])
            dpg.add_theme_color(dpg.mvThemeCol_SliderGrab, COLORS["accent.primary"])
            dpg.add_theme_color(dpg.mvThemeCol_SliderGrabActive, COLORS["accent.hover"])
            dpg.add_theme_color(dpg.mvThemeCol_CheckMark, COLORS["accent.primary"])
            # Disclosure widgets (collapsing_header / tree_node) AND selectables
            # share these Header colors. Selected/open state is carried by the
            # RESTING Header (bg.raised) — not by hover/active — so muting the
            # hover + active highlights to a calm neutral lift (border.strong)
            # instead of the bright accent green keeps the "Exact values"
            # sensitivity panel, the About "Licenses" sections, and the Safe
            # Import "advanced diff" disclosure from flashing a jarring full-width
            # green slab on hover, while still giving clear hover feedback. The
            # selectable's SELECTED row still shows via the unchanged resting
            # Header, so list selection reads exactly as before.
            dpg.add_theme_color(dpg.mvThemeCol_Header, COLORS["bg.raised"])
            dpg.add_theme_color(dpg.mvThemeCol_HeaderHovered, COLORS["border.strong"])
            dpg.add_theme_color(dpg.mvThemeCol_HeaderActive, COLORS["border.strong"])
            dpg.add_theme_color(dpg.mvThemeCol_Tab, COLORS["bg.raised"])
            dpg.add_theme_color(dpg.mvThemeCol_TabHovered, COLORS["accent.muted"])
            dpg.add_theme_color(dpg.mvThemeCol_TabActive, COLORS["accent.muted"])

            dpg.add_theme_style(dpg.mvStyleVar_WindowRounding, 6.0)
            dpg.add_theme_style(dpg.mvStyleVar_FrameRounding, 7.0)
            dpg.add_theme_style(dpg.mvStyleVar_ChildRounding, 7.0)
            dpg.add_theme_style(dpg.mvStyleVar_ItemSpacing, 8, 8)
            dpg.add_theme_style(dpg.mvStyleVar_FramePadding, 10, 6)
            dpg.add_theme_style(dpg.mvStyleVar_WindowPadding, 18, 18)

    dpg.bind_theme(theme_id)
    return theme_id
