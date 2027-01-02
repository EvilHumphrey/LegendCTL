"""Controller Guide: steps from ZD's manual, in each language."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest import mock

import dearpygui.dearpygui as dpg

from tests.r2_shell_test_helpers import make_shell
from zd_app import i18n
from zd_app.ui.screens import controller_guide

LOCALES = Path("zd_app/i18n/locales")


def _texts(item) -> list[str]:
    found = [dpg.get_value(item)] if dpg.get_item_type(item).endswith("mvText") else []
    for children in dpg.get_item_children(item).values():
        for child in children:
            found += _texts(child)
    return found


class ControllerGuideTests(unittest.TestCase):
    def setUp(self) -> None:
        self.addCleanup(i18n.set_locale, "en")
        dpg.create_context()
        self.addCleanup(dpg.destroy_context)

    def test_it_shows_every_step_and_asks_the_controller_nothing(self) -> None:
        for locale in ("en", "zh-CN", "ko"):
            with self.subTest(locale=locale):
                service = mock.MagicMock()
                shell = make_shell(settings_service=service)
                i18n.set_locale(locale)
                service.reset_mock()
                with dpg.window() as window:
                    controller_guide.build(shell, window)
                shown = _texts(window)
                dpg.delete_item(window)
                texts = json.loads((LOCALES / f"{locale}.json").read_text(encoding="utf-8"))
                for key, text in texts.items():
                    if key.startswith("controller_guide."):
                        self.assertIn(text, shown, key)
                self.assertEqual(service.mock_calls, [])

    def test_the_buttons_are_the_ones_in_the_manual(self) -> None:
        for locale, up in (("en", "D-Pad Up"), ("zh-CN", "方向键上"), ("ko", "D-Pad 위")):
            texts = json.loads((LOCALES / f"{locale}.json").read_text(encoding="utf-8"))
            for name, keys in (
                ("calibration.sticks", f"A + {up} + Mode"),
                ("calibration.triggers", f"X + {up} + Mode"),
                ("calibration.motion", f"B + {up} + Mode"),
                ("shortcuts.mode", "START + BACK"),
                ("shortcuts.reset", "BACK + Mode"),
            ):
                with self.subTest(locale=locale, name=name):
                    self.assertIn(keys, texts[f"controller_guide.{name}.how"])


class PlainWordsTests(unittest.TestCase):
    def test_one_word_for_the_app_and_one_for_the_controller(self) -> None:
        for locale, words in (
            ("en", ("wrapper", "wear ledger", "wear-ledger", "passport")),
            ("zh-CN", ("包装器", "控制器", "磨损日志", "护照")),
            ("ko", ("래퍼", "컨트롤러", "마모 기록부", "패스포트")),
        ):
            texts = json.loads((LOCALES / f"{locale}.json").read_text(encoding="utf-8"))
            for key, text in texts.items():
                for word in words:
                    self.assertNotIn(word, text.lower(), key)


if __name__ == "__main__":
    unittest.main()
