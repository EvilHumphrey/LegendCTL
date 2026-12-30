"""Focused legacy profile write and export safety checks."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from zd_app.models import Profile
from zd_app.storage.profile_store import ProfileStore


class ProfileStoreHardeningTests(unittest.TestCase):
    def test_save_does_not_reuse_fixed_temporary_name(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = ProfileStore(root)
            decoy = root / "example.json.tmp"
            decoy.write_bytes(b"leave me alone")
            profile = Profile("example", "Example", "desktop", [])
            saved = store.save(profile)
            self.assertEqual(decoy.read_bytes(), b"leave me alone")
            self.assertEqual(store.load("example").display_name, "Example")
            profile.display_name = "Changed"
            self.assertEqual(store.save(profile), saved)
            self.assertEqual(store.load("example").display_name, "Changed")

    def test_export_collision_keeps_original_and_allocates_new_name(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = ProfileStore(root / "profiles")
            store.save(Profile("example", "Example", "desktop", []))
            exports = root / "exports"
            first = store.export_profile("example", exports)
            original = first.read_bytes()
            second = store.export_profile("example", exports)
            self.assertNotEqual(first, second)
            self.assertEqual(first.read_bytes(), original)
            self.assertEqual(second.read_bytes(), original)

    def test_export_refuses_directory_alias(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = ProfileStore(root / "profiles")
            store.save(Profile("example", "Example", "desktop", []))
            exports = root / "exports"
            elsewhere = root / "elsewhere"
            elsewhere.mkdir()
            try:
                exports.symlink_to(elsewhere, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("directory symlinks unavailable")
            with self.assertRaises((OSError, ValueError)):
                store.export_profile("example", exports)
            self.assertEqual(list(elsewhere.iterdir()), [])
