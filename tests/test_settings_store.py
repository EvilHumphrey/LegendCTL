"""Tests for AppSettings model + SettingsStore JSON round-trip."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from zd_app.models import AppSettings
from zd_app.storage.settings_store import SettingsStore


_DEEP_JSON = "[" * 20000 + "]" * 20000


class AppSettingsModelTests(unittest.TestCase):
    def test_from_dict_preserves_future_supported_locale(self) -> None:
        # The locale stays dark in this lane, but once i18n ships ko it must
        # survive a settings.json load rather than reverting on restart.
        payload = AppSettings(language="ko").to_dict()

        with mock.patch("zd_app.models.i18n.SUPPORTED_LOCALES", ("en", "zh-CN", "ko")):
            settings = AppSettings.from_dict(payload)

        self.assertEqual(settings.language, "ko")

    def test_from_dict_unknown_language_falls_back_to_default(self) -> None:
        self.assertEqual(AppSettings.from_dict({"language": "not-a-locale"}).language, "en")

    def test_settings_that_no_longer_exist_are_ignored_and_not_written_again(self) -> None:
        gone = {
            "auto_read_on_connect": True,
            "show_legacy_screens": False,
            "developer_panels_visible": True,
            "setup_drawer_dismissed": True,
        }
        settings = AppSettings.from_dict(
            {**gone, "language": "ko", "logging_verbosity": "Verbose", "first_run_acknowledged": True}
        )
        self.assertEqual(
            (settings.language, settings.logging_verbosity, settings.first_run_acknowledged),
            ("ko", "Verbose", True),
        )
        self.assertFalse(set(gone) & set(settings.to_dict()))

    def test_first_run_acknowledged_default_false(self) -> None:
        self.assertFalse(AppSettings().first_run_acknowledged)

    def test_to_dict_includes_first_run_acknowledged(self) -> None:
        payload = AppSettings(first_run_acknowledged=True).to_dict()
        self.assertIn("first_run_acknowledged", payload)
        self.assertTrue(payload["first_run_acknowledged"])

    def test_from_dict_defaults_first_run_acknowledged_false_when_missing(self) -> None:
        # Forward-compat: settings.json written before the first-run gate has
        # no first_run_acknowledged field. An existing install must default to
        # False so the loader never raises — the gate then shows once on the
        # next launch (correct: a one-time legal accept is owed by prior users
        # too, not only brand-new installs).
        settings = AppSettings.from_dict({"language": "en"})
        self.assertFalse(settings.first_run_acknowledged)

    def test_from_dict_coerces_first_run_acknowledged_to_bool(self) -> None:
        self.assertTrue(
            AppSettings.from_dict({"first_run_acknowledged": 1}).first_run_acknowledged
        )
        self.assertFalse(
            AppSettings.from_dict({"first_run_acknowledged": 0}).first_run_acknowledged
        )


class SettingsStoreRoundTripTests(unittest.TestCase):
    def _store(self, tmp: Path) -> SettingsStore:
        return SettingsStore(path=tmp / "settings.json")

    def test_first_run_acknowledged_round_trips_to_disk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            store = self._store(tmp)
            store.save(AppSettings(first_run_acknowledged=True))

            disk = json.loads((tmp / "settings.json").read_text(encoding="utf-8"))
            self.assertTrue(disk["first_run_acknowledged"])

            self.assertTrue(store.load().first_run_acknowledged)


class SettingsStoreUnreadableTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "settings.json"

    def _copies(self) -> list[Path]:
        return list(self.path.parent.glob("settings.unreadable-*.json"))

    def test_saving_after_a_failed_read_keeps_the_old_file(self) -> None:
        self.path.write_bytes(b'{"language": "ko", ')
        store = SettingsStore(self.path)
        settings = store.load()
        self.assertEqual(self._copies(), [])
        store.save(settings)
        store.save(settings)
        (copy,) = self._copies()
        self.assertEqual(copy.read_bytes(), b'{"language": "ko", ')

    def test_a_file_that_cannot_be_reached_is_not_taken_as_missing(self) -> None:
        SettingsStore(self.path).save(AppSettings(language="ko"))
        before = self.path.read_bytes()
        store = SettingsStore(self.path)
        with mock.patch(
            "zd_app.storage.settings_store.read_guarded_json",
            side_effect=PermissionError("denied"),
        ), mock.patch.object(Path, "exists", return_value=False):
            store.save(store.load())
        (copy,) = self._copies()
        self.assertEqual(copy.read_bytes(), before)

    def test_a_file_damaged_since_it_was_loaded_is_kept(self) -> None:
        store = SettingsStore(self.path)
        store.save(AppSettings(language="ko"))
        settings = store.load()
        self.path.write_bytes(b'{"language": ')
        store.save(settings)
        (copy,) = self._copies()
        self.assertEqual(copy.read_bytes(), b'{"language": ')
        self.assertEqual(SettingsStore(self.path).load().language, "ko")

    def test_a_first_save_makes_no_copy(self) -> None:
        store = SettingsStore(self.path)
        store.save(store.load())
        self.assertEqual(self._copies(), [])

    def test_a_file_in_use_for_a_moment_is_read_again(self) -> None:
        store = SettingsStore(self.path)
        store.save(AppSettings(language="ko"))
        with mock.patch(
            "zd_app.storage.settings_store.read_guarded_json",
            side_effect=[PermissionError("in use"), {"language": "ko"}],
        ):
            settings = store.load()
        self.assertEqual(settings.language, "ko")
        store.save(settings)
        self.assertEqual(self._copies(), [])


class SettingsStoreCorruptionTests(unittest.TestCase):
    """A2/A3: a corrupt/tampered settings.json degrades to defaults instead of
    bricking launch every relaunch, and ``save`` is an atomic temp-then-replace.
    """

    def _store(self, tmp: Path) -> SettingsStore:
        return SettingsStore(path=tmp / "settings.json")

    def test_load_non_dict_root_returns_defaults(self) -> None:
        # A2: a parseable-but-non-object root would AttributeError on
        # payload.get(...); the loader must degrade to defaults, not raise.
        for root in ("null", "[]", "42", '"a string"'):
            with self.subTest(root=root):
                with tempfile.TemporaryDirectory() as tmp_str:
                    tmp = Path(tmp_str)
                    (tmp / "settings.json").write_text(root, encoding="utf-8")
                    store = self._store(tmp)
                    settings = store.load()  # must not raise
                    self.assertIsInstance(settings, AppSettings)
                    self.assertEqual(settings.language, AppSettings().language)

    def test_load_unhashable_language_returns_defaults(self) -> None:
        # A2: an unhashable language value trips a TypeError inside
        # _normalize_language_code; the broadened guard returns defaults.
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            (tmp / "settings.json").write_text(
                json.dumps({"language": [1, 2]}), encoding="utf-8"
            )
            store = self._store(tmp)
            settings = store.load()  # must not raise
            self.assertIsInstance(settings, AppSettings)
            self.assertEqual(settings.language, AppSettings().language)

    def test_deeply_nested_settings_returns_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            (tmp / "settings.json").write_text(_DEEP_JSON, encoding="utf-8")
            store = self._store(tmp)

            settings = store.load()  # must not raise RecursionError

            self.assertIsInstance(settings, AppSettings)
            self.assertEqual(settings.language, AppSettings().language)

    def test_save_is_atomic_original_survives_failed_replace(self) -> None:
        # A3: a failure at the replace step must leave the prior settings.json
        # intact (atomic temp-then-replace). Pre-fix, save() wrote straight to
        # the final path, so the file was already clobbered with no replace
        # call to fail on.
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            store = self._store(tmp)
            store.save(AppSettings(language="en"))
            original = (tmp / "settings.json").read_text(encoding="utf-8")

            with mock.patch(
                "zd_app.storage.atomic_write.os.replace",
                side_effect=OSError("simulated crash mid-write"),
            ):
                with self.assertRaises(OSError):
                    store.save(AppSettings(language="zh-CN"))

            # The original file is untouched — the atomic write never exposed a
            # partial/clobbered final file.
            self.assertEqual(
                (tmp / "settings.json").read_text(encoding="utf-8"), original
            )
            self.assertEqual(list(tmp.glob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
