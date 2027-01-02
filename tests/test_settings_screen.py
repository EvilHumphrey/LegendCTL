"""Tests for the Settings screen's controls, built for real."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import dearpygui.dearpygui as dpg

from zd_app import i18n
from zd_app.models import AppSettings
from zd_app.ui.screens import preferences as preferences_screen


class TestSettingsScreen(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        dpg.create_context()
        cls.addClassCleanup(dpg.destroy_context)

    def _build(self, *, font_id=None, settings=None):
        """Returns the shell, the language combo, and the fonts that were bound."""

        shell = SimpleNamespace(
            settings=settings or AppSettings(),
            update_colors=MagicMock(),
            update_language=MagicMock(),
            update_setting=MagicMock(),
            restore_app_defaults=MagicMock(),
            open_diagnostics_bundle_folder=MagicMock(),
        )
        i18n._loaded.clear()
        i18n._reverse_en.clear()
        i18n.set_locale("en")
        for window in dpg.get_windows():
            dpg.delete_item(window)
        window = dpg.add_window()
        with patch.object(preferences_screen, "font_for", return_value=font_id) as font_for:
            with patch.object(preferences_screen.dpg, "bind_item_font") as bind_item_font:
                preferences_screen.build(shell, parent=window)
        font_for.assert_called_once_with("body", "zh-CN")
        language = next(
            item for item in dpg.get_all_items()
            if dpg.get_item_type(item) == "mvAppItemType::mvCombo"
            and "English" in dpg.get_item_configuration(item)["items"]
        )
        return shell, language, bind_item_font

    def test_the_language_names_have_a_font_with_their_letters(self) -> None:
        _shell, language, bind_item_font = self._build(font_id=4242)
        bind_item_font.assert_called_once_with(language, 4242)

    def test_without_that_font_nothing_is_bound(self) -> None:
        _shell, _language, bind_item_font = self._build(font_id=None)
        bind_item_font.assert_not_called()

    def test_language_combo_uses_shipped_locales_and_round_trips_selection(self) -> None:
        for saved, shown in (("en", "English"), ("ko", "한국어")):
            with self.subTest(saved):
                shell, language, _bind = self._build(settings=AppSettings(language=saved))
                self.assertEqual(
                    dpg.get_item_configuration(language)["items"], ["English", "简体中文", "한국어"]
                )
                self.assertEqual(dpg.get_value(language), shown)
                dpg.get_item_callback(language)(language, "简体中文")
                shell.update_language.assert_called_once_with("zh-CN")

    def test_the_other_choices_are_saved_as_they_are_named(self) -> None:
        shell, _language, _bind = self._build()
        for tag, label, saved, args in (
            (
                "preferences_logging_verbosity_combo",
                i18n.t("settings.logging_verbosity.quiet"),
                shell.update_setting,
                ("logging_verbosity", "Quiet"),
            ),
            (
                preferences_screen.COLORS_TAG,
                i18n.t("settings.app.colors.light"),
                shell.update_colors,
                ("light",),
            ),
        ):
            with self.subTest(tag):
                self.assertIn(label, dpg.get_item_configuration(tag)["items"])
                dpg.get_item_callback(tag)(tag, label)
                saved.assert_called_once_with(*args)


class TestLoggingVerbosityCombo(unittest.TestCase):
    def setUp(self) -> None:
        i18n._loaded.clear()
        i18n._reverse_en.clear()
        i18n.set_locale("en")

    def test_combo_options_localize_to_zh_cn(self) -> None:
        i18n.set_locale("zh-CN")
        labels = [
            i18n.t(preferences_screen.LOGGING_VERBOSITY_KEY_FOR[v])
            for v in preferences_screen.LOGGING_VERBOSITY_VALUES
        ]
        self.assertEqual(labels, ["关闭", "安静", "正常", "详细"])

    def test_combo_options_localize_to_en(self) -> None:
        labels = [
            i18n.t(preferences_screen.LOGGING_VERBOSITY_KEY_FOR[v])
            for v in preferences_screen.LOGGING_VERBOSITY_VALUES
        ]
        self.assertEqual(labels, ["Off", "Quiet", "Normal", "Verbose"])

    def test_canonical_values_remain_latin(self) -> None:
        # The settings.json stores the canonical (Latin) value; only the
        # combo's display label localizes.
        self.assertEqual(
            preferences_screen.LOGGING_VERBOSITY_VALUES,
            ("Off", "Quiet", "Normal", "Verbose"),
        )


if __name__ == "__main__":
    unittest.main()
