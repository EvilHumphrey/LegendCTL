"""Tests for R1 visual theme primitives."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

import dearpygui.dearpygui as dpg

from zd_app.ui import themes


def _relative_luminance(rgb) -> float:
    """WCAG 2.x relative luminance for an (R, G, B[, A]) 0-255 tuple."""

    def lin(channel: int) -> float:
        c = channel / 255.0
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = rgb[:3]
    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)


def _contrast(fg, bg) -> float:
    """WCAG contrast ratio between two 0-255 colors (order-independent)."""

    l1, l2 = _relative_luminance(fg), _relative_luminance(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


class _Context:
    def __init__(self, value=None):
        self.value = value

    def __enter__(self):
        return self.value

    def __exit__(self, exc_type, exc, tb):
        return False


class ThemeTests(unittest.TestCase):
    def test_colors_dict_has_all_required_keys(self) -> None:
        required = {
            "bg.base",
            "bg.surface",
            "bg.raised",
            "border.subtle",
            "border.strong",
            "text.primary",
            "text.secondary",
            "text.muted",
            "accent.primary",
            "accent.hover",
            "accent.muted",
            "success",
            "warning",
            "error",
        }

        self.assertTrue(required.issubset(themes.COLORS))

    def test_legacy_color_aliases_resolve(self) -> None:
        self.assertEqual(themes.LEGACY_COLOR_ALIASES["accent"], themes.COLORS["accent.text"])
        self.assertEqual(themes.LEGACY_COLOR_ALIASES["good"], themes.COLORS["success"])
        self.assertEqual(themes.LEGACY_COLOR_ALIASES["bad"], themes.COLORS["error"])

    def test_register_global_theme_runs_without_error(self) -> None:
        fake_dpg = MagicMock()
        fake_dpg.theme.return_value = _Context(42)
        fake_dpg.theme_component.return_value = _Context()

        with patch.object(themes, "dpg", fake_dpg):
            self.assertEqual(themes.register_global_theme(), 42)

        fake_dpg.bind_theme.assert_called_once_with(42)


class ReadabilityFloorTests(unittest.TestCase):
    """Pins the 2026-05-31 readability-floor targets so a future palette or
    type-scale tweak can't silently regress contrast or shrink small text."""

    def test_small_end_font_floor_and_hierarchy(self) -> None:
        # Body + helper (operational / caption tiers) carry the 2026-06-22
        # readability floor: helper >= 14 and body >= 15 so body/description text
        # reads comfortably at 100% display scale on a 1440p panel (the prior
        # 14/13 read small + thin). The size hierarchy h1 > h2 > body >= helper
        # still holds. These floors guard the readability bump against a future
        # tweak silently shrinking it back down.
        self.assertGreaterEqual(themes.FONT_SIZE["helper"], 14)
        self.assertGreaterEqual(themes.FONT_SIZE["body"], 15)
        self.assertGreaterEqual(
            themes.FONT_SIZE["body"], themes.FONT_SIZE["helper"]
        )
        self.assertGreater(
            themes.FONT_SIZE["header.h2"], themes.FONT_SIZE["body"]
        )
        self.assertGreater(
            themes.FONT_SIZE["header.h1"], themes.FONT_SIZE["header.h2"]
        )

    def test_text_can_be_read_on_every_surface_in_both_palettes(self) -> None:
        # 4.5:1 is WCAG AA. The dimmest tier is only for captions.
        floors = {
            "text.primary": 7.0,
            "text.secondary": 4.5,
            "text.muted": 3.8,
            "accent.text": 4.5,
            "accent.hover": 4.5,
            "success": 4.5,
            "warning": 4.5,
            "error": 4.5,
        }
        for palette, colors in themes.PALETTES.items():
            for surface in ("bg.base", "bg.surface", "bg.card", "bg.raised"):
                for name, floor in floors.items():
                    with self.subTest(palette=palette, text=name, on=surface):
                        contrast = _contrast(colors[name], colors[surface])
                        self.assertGreaterEqual(contrast, floor, f"{contrast:.2f}:1")
            for text, fill in (("on.accent", "accent.primary"), ("danger.text", "danger")):
                with self.subTest(palette=palette, text=text, on=fill):
                    self.assertGreaterEqual(_contrast(colors[text], colors[fill]), 4.5)

    def test_the_text_tiers_stay_apart_in_both_palettes(self) -> None:
        for palette, colors in themes.PALETTES.items():
            with self.subTest(palette=palette):
                tiers = [
                    _contrast(colors[name], colors["bg.card"])
                    for name in ("text.primary", "text.secondary", "text.muted")
                ]
                self.assertEqual(tiers, sorted(tiers, reverse=True))


class SwitchingColorsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.addCleanup(themes.use_palette, "dark")
        themes.use_palette("dark")
        dpg.create_context()
        self.addCleanup(dpg.destroy_context)

    def test_a_color_always_says_which_role_it_has(self) -> None:
        dark, light = themes.PALETTES["dark"], themes.PALETTES["light"]
        self.assertEqual(dark.keys(), light.keys())
        for one in dark:
            self.assertEqual(dark[one][3], 255, one)
            for other in dark:
                with self.subTest(one=one, other=other):
                    self.assertEqual(dark[one] == dark[other], light[one] == light[other])

    def test_what_is_on_screen_changes_in_place_and_back(self) -> None:
        with dpg.theme(), dpg.theme_component(dpg.mvAll):
            ground = dpg.add_theme_color(dpg.mvThemeCol_WindowBg, themes.COLORS["bg.base"])
            nothing = dpg.add_theme_color(dpg.mvThemeCol_Button, (0, 0, 0, 0))
        with dpg.window():
            text = dpg.add_text("x", color=themes.LEGACY_COLOR_ALIASES["warn"])
            plain = dpg.add_text("y")
            own = dpg.add_color_edit((21, 22, 25, 255))
            edit = dpg.add_slider_int(default_value=7)
            with dpg.drawlist(9, 9):
                shape = dpg.draw_circle(
                    (4, 4), 3, color=(1, 2, 3, 255), fill=themes.faded("glass", 30)
                )

        def colors(item) -> dict:
            config = dpg.get_item_configuration(item)
            return {
                key: tuple(round(part * 255) for part in config[key])
                for key in ("color", "fill")
                if key in config
            }

        before = colors(plain)
        for name in ("light", "dark"):
            themes.repaint(name)
            palette = themes.PALETTES[name]
            self.assertEqual(themes.is_dark(), name == "dark")
            self.assertEqual(themes.COLORS, palette)
            self.assertEqual(themes.LEGACY_COLOR_ALIASES["warn"], palette["warning"])
            self.assertEqual(tuple(dpg.get_value(ground)), palette["bg.base"])
            self.assertEqual(tuple(dpg.get_value(nothing)), (0, 0, 0, 0))
            self.assertEqual(colors(text), {"color": palette["warning"]})
            self.assertEqual(colors(plain), before)
            self.assertEqual(
                colors(shape), {"color": (1, 2, 3, 255), "fill": (*palette["glass"][:3], 30)}
            )
            self.assertEqual(tuple(dpg.get_value(own)), (21, 22, 25, 255))
            self.assertEqual(dpg.get_value(edit), 7)


if __name__ == "__main__":
    unittest.main()
