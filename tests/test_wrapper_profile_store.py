"""Tests for file-backed Wrapper Profile storage."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from zd_app.models import WrapperProfile
from zd_app.services.settings_service import (
    AxisInversion,
    BackPaddleBinding,
    ButtonMapping,
    ButtonSlot,
    ControllerButtonTarget,
    ControllerSnapshot,
    LightingMode,
    LightingSettings,
    LightingZone,
    MacroSlot,
    MotionMappingMode,
    MotionMappingTarget,
    MotionSettings,
    PollingRate,
    RgbColor,
    SensitivityAnchor,
    StickDeadzones,
    TriggerMode,
    TriggerSettings,
    TriggerVibrationMode,
    VibrationSettings,
)
from zd_app.storage.wrapper_profile_store import (
    WrapperProfileError,
    WrapperProfileStore,
    slugify,
)


_DEEP_JSON = "[" * 20000 + "]" * 20000


def _full_snapshot(rate: PollingRate = PollingRate.HZ_8000) -> ControllerSnapshot:
    return ControllerSnapshot(
        polling_rate=rate,
        vibration=VibrationSettings(20, 30, 40, 50, TriggerVibrationMode.TRIGGER_VIBRATION),
        deadzones=StickDeadzones(5, 6, 90, 91),
        axis_inversion_left=AxisInversion(True, False),
        axis_inversion_right=AxisInversion(False, True),
        sensitivity_left=(
            SensitivityAnchor(0, 0),
            SensitivityAnchor(50, 72),
            SensitivityAnchor(100, 100),
        ),
        sensitivity_right=(
            SensitivityAnchor(0, 0),
            SensitivityAnchor(60, 80),
            SensitivityAnchor(100, 100),
        ),
        trigger_left=TriggerSettings(3, 77, TriggerMode.SHORT),
        trigger_right=TriggerSettings(4, 88, TriggerMode.LONG),
        button_bindings={
            ButtonSlot.A: ButtonMapping.controller_button(ControllerButtonTarget.B),
        },
        lighting_zones={
            LightingZone.HOME: LightingSettings(
                True,
                LightingMode.ALWAYS_ON,
                180,
                RgbColor(1, 2, 3),
            ),
        },
        motion_settings=MotionSettings(
            MotionMappingTarget.LEFT_JOYSTICK,
            0x06,
            MotionMappingMode.CONTINUOUS,
            50,
        ),
    )


def _partial_snapshot() -> ControllerSnapshot:
    return ControllerSnapshot(
        polling_rate=None,
        vibration=None,
        deadzones=None,
        axis_inversion_left=None,
        axis_inversion_right=None,
        sensitivity_left=None,
        sensitivity_right=None,
        trigger_left=None,
        trigger_right=None,
        button_bindings={},
        lighting_zones={},
    )


def _profile(name: str, snapshot: ControllerSnapshot | None = None, description: str = "") -> WrapperProfile:
    return WrapperProfile(
        name=name,
        description=description,
        created_at="2026-05-04T17:20:00+00:00",
        last_modified_at="2026-05-04T17:20:00+00:00",
        snapshot=snapshot or _full_snapshot(),
    )


class WrapperProfileStoreTests(unittest.TestCase):
    def test_save_then_load_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = WrapperProfileStore(tmpdir)
            profile = _profile("Apex Tuned", description="Ranked FPS")

            path = store.save(profile)
            loaded = store.load("Apex Tuned")

            self.assertEqual(path.name, "apex-tuned.json")
            self.assertEqual(loaded.name, "Apex Tuned")
            self.assertEqual(loaded.description, "Ranked FPS")
            self.assertEqual(loaded.snapshot, profile.snapshot)
            profiles, skipped = store.list_profiles()
            self.assertEqual([item.name for item in profiles], ["Apex Tuned"])
            self.assertEqual(skipped, [])

    def test_save_overwrites_existing(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = WrapperProfileStore(tmpdir)
            store.save(_profile("Apex Tuned", _full_snapshot(PollingRate.HZ_250)))
            store.save(_profile("Apex Tuned", _full_snapshot(PollingRate.HZ_8000)))

            loaded = store.load("Apex Tuned")

            self.assertEqual(loaded.snapshot.polling_rate, PollingRate.HZ_8000)
            profiles, skipped = store.list_profiles()
            self.assertEqual(len(profiles), 1)
            self.assertEqual(skipped, [])

    def test_list_profiles_sorted_by_last_modified_desc(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = WrapperProfileStore(tmpdir)
            with patch(
                "zd_app.storage.wrapper_profile_store.utc_now_iso",
                side_effect=[
                    "2026-05-04T17:20:01+00:00",
                    "2026-05-04T17:20:02+00:00",
                ],
            ):
                store.save(_profile("A"))
                store.save(_profile("B"))

            profiles, skipped = store.list_profiles()
            self.assertEqual([profile.name for profile in profiles], ["B", "A"])
            self.assertEqual(skipped, [])

    def test_delete_existing_returns_true(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = WrapperProfileStore(tmpdir)
            store.save(_profile("Apex Tuned"))

            self.assertTrue(store.delete("Apex Tuned"))
            self.assertFalse((Path(tmpdir) / "apex-tuned.json").exists())

    def test_delete_missing_returns_false(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = WrapperProfileStore(tmpdir)

            self.assertFalse(store.delete("Missing"))

    def test_load_missing_raises_wrapper_profile_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = WrapperProfileStore(tmpdir)

            with self.assertRaises(WrapperProfileError):
                store.load("Missing")

    def test_save_invalid_name_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = WrapperProfileStore(tmpdir)
            for name in ("", "   ", "!!!"):
                with self.subTest(name=name):
                    with self.assertRaises(WrapperProfileError):
                        store.save(_profile(name))

    def test_slugify_lowercases_and_normalizes_separators(self) -> None:
        cases = {
            "Apex Tuned": "apex-tuned",
            "FPS Default": "fps-default",
            "  Casual  ! ": "casual",
            "Café": "caf",
            "Apex 配置": "apex",
            "ＦＰＳ　Default": "default",
            "": "",
            "   ": "",
            "!!!": "",
        }

        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(slugify(raw), expected)

        for localized in ("导入的配置", "가져온 프로필"):
            with self.subTest(localized=localized):
                identity = slugify(localized)
                self.assertRegex(identity, r"^profile-[0-9a-f]{24}$")
                self.assertEqual(identity, slugify(localized))

    def test_numeric_only_legacy_suffix_identity_is_preserved(self) -> None:
        self.assertEqual(slugify("配置 (2)"), "2")
        self.assertEqual(slugify("프로필 (2)"), "2")

    def test_localized_name_round_trips_through_storage_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = WrapperProfileStore(tmpdir)
            for name in ("导入的配置", "가져온 프로필"):
                with self.subTest(name=name):
                    path = store.save(_profile(name))
                    self.assertEqual(path.stem, slugify(name))
                    self.assertTrue(path.name.isascii())
                    self.assertTrue(store.exists(name))
                    self.assertEqual(store.load(name).name, name)

    def test_legacy_mixed_script_files_keep_their_existing_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = WrapperProfileStore(tmpdir)
            for name, legacy_stem in (
                ("Café", "caf"),
                ("Apex 配置", "apex"),
                ("配置 (2)", "2"),
            ):
                with self.subTest(name=name):
                    legacy_path = Path(tmpdir) / f"{legacy_stem}.json"
                    legacy_path.write_text(
                        json.dumps(_profile(name, description="legacy").to_dict()),
                        encoding="utf-8",
                    )

                    self.assertEqual(slugify(name), legacy_stem)
                    self.assertTrue(store.exists(name))
                    self.assertEqual(store.load(name).description, "legacy")
                    store.save(_profile(name, description="updated"))
                    self.assertEqual(store.load(name).description, "updated")
                    self.assertEqual(
                        sorted(path.name for path in Path(tmpdir).glob("*.json")),
                        [f"{legacy_stem}.json"],
                    )
                    self.assertTrue(store.delete(name))
                    self.assertFalse(legacy_path.exists())

    def test_slugify_collision_overwrites(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = WrapperProfileStore(tmpdir)
            store.save(_profile("Apex Tuned", description="first"))
            store.save(_profile("apex-tuned", description="second"))

            loaded = store.load("Apex Tuned")

            self.assertEqual(loaded.name, "apex-tuned")
            self.assertEqual(loaded.description, "second")
            profiles, skipped = store.list_profiles()
            self.assertEqual(len(profiles), 1)
            self.assertEqual(skipped, [])

    def test_rename_moves_file_and_clears_old(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = WrapperProfileStore(tmpdir)
            store.save(_profile("Old Name"))

            renamed = store.rename("Old Name", "New Name")

            self.assertEqual(renamed.name, "New Name")
            self.assertFalse((Path(tmpdir) / "old-name.json").exists())
            self.assertTrue((Path(tmpdir) / "new-name.json").exists())
            self.assertEqual(store.load("New Name").snapshot, _full_snapshot())

    def test_rename_target_collision_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = WrapperProfileStore(tmpdir)
            store.save(_profile("Old Name"))
            store.save(_profile("New Name"))

            with self.assertRaises(WrapperProfileError):
                store.rename("Old Name", "New Name")

    def test_corrupted_json_skipped_in_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = WrapperProfileStore(tmpdir)
            store.save(_profile("Good"))
            bad_path = Path(tmpdir) / "bad.json"
            bad_path.write_text("{not json", encoding="utf-8")

            with self.assertLogs("zd_app.storage.wrapper_profile_store", level="WARNING") as logs:
                profiles, skipped = store.list_profiles()

            self.assertEqual([profile.name for profile in profiles], ["Good"])
            self.assertEqual(skipped, [bad_path])
            self.assertIn("Failed to load profile file (JSONDecodeError)", logs.output[0])
            self.assertNotIn("bad.json", logs.output[0])

    def test_list_profiles_returns_skipped_for_schema_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = WrapperProfileStore(tmpdir)
            bad_path = Path(tmpdir) / "bad.json"
            bad_path.write_text(
                json.dumps(
                    {
                        "schema_version": 99,
                        "name": "Bad",
                        "created_at": "2026-05-04T17:20:00+00:00",
                        "last_modified_at": "2026-05-04T17:20:00+00:00",
                        "snapshot": {},
                    }
                ),
                encoding="utf-8",
            )

            with self.assertLogs("zd_app.storage.wrapper_profile_store", level="WARNING"):
                profiles, skipped = store.list_profiles()

            self.assertEqual(profiles, [])
            self.assertEqual(skipped, [bad_path])

    def test_list_profiles_continues_past_one_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = WrapperProfileStore(tmpdir)
            store.save(_profile("Good"))
            bad_path = Path(tmpdir) / "bad.json"
            bad_path.write_text("{not json", encoding="utf-8")

            with self.assertLogs("zd_app.storage.wrapper_profile_store", level="WARNING"):
                profiles, skipped = store.list_profiles()

            self.assertEqual([profile.name for profile in profiles], ["Good"])
            self.assertEqual(skipped, [bad_path])

    def test_deeply_nested_profile_is_skipped_in_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = WrapperProfileStore(tmpdir)
            store.save(_profile("Good"))
            deep_path = Path(tmpdir) / "deep.json"
            deep_path.write_text(_DEEP_JSON, encoding="utf-8")

            with self.assertLogs("zd_app.storage.wrapper_profile_store", level="WARNING"):
                profiles, skipped = store.list_profiles()

            self.assertEqual([profile.name for profile in profiles], ["Good"])
            self.assertEqual(skipped, [deep_path])

    def test_deeply_nested_profile_load_raises_wrapper_profile_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = WrapperProfileStore(tmpdir)
            (Path(tmpdir) / "deep.json").write_text(_DEEP_JSON, encoding="utf-8")

            with self.assertRaises(WrapperProfileError):
                store.load("Deep")

    def test_unsupported_schema_version_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = WrapperProfileStore(tmpdir)
            (Path(tmpdir) / "bad.json").write_text(
                json.dumps(
                    {
                        "schema_version": 99,
                        "name": "Bad",
                        "created_at": "2026-05-04T17:20:00+00:00",
                        "last_modified_at": "2026-05-04T17:20:00+00:00",
                        "snapshot": {},
                    }
                ),
                encoding="utf-8",
            )

            with self.assertRaises(WrapperProfileError):
                store.load("Bad")

    def test_partial_snapshot_round_trips(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = WrapperProfileStore(tmpdir)
            profile = _profile("Partial", _partial_snapshot())

            store.save(profile)
            loaded = store.load("Partial")

            self.assertEqual(loaded.snapshot, profile.snapshot)

    def test_profile_save_load_preserves_motion_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = WrapperProfileStore(tmpdir)
            motion = MotionSettings(
                MotionMappingTarget.RIGHT_JOYSTICK,
                0x06,
                MotionMappingMode.CONTINUOUS,
                100,
            )
            profile = _profile("Motion", _full_snapshot())
            profile.snapshot = replace(profile.snapshot, motion_settings=motion)

            store.save(profile)
            loaded = store.load("Motion")

            self.assertEqual(loaded.snapshot.motion_settings, motion)


class ButtonNamesTests(unittest.TestCase):
    """Six buttons had each other's names up to 2.6.7, and files don't say so."""

    def test_only_a_file_without_the_mark_may_have_old_names(self) -> None:
        paddles = {
            MacroSlot.M1: BackPaddleBinding(target=ControllerButtonTarget.LT),
            MacroSlot.M2: BackPaddleBinding(target=ControllerButtonTarget.A),
            MacroSlot.LM: BackPaddleBinding(target=None),
            MacroSlot.RM: BackPaddleBinding(target=ControllerButtonTarget.START),
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            store = WrapperProfileStore(temp_dir)
            path = store.save(
                WrapperProfile("Race", replace(_full_snapshot(), back_paddle_bindings=paddles))
            )
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(payload["button_names"], 2)
            self.assertEqual(store.load("Race").maybe_renamed_paddles, ())

            for mark in (None, 1, 2.0, "2"):
                old = {**payload, "button_names": mark}
                if mark is None:
                    del old["button_names"]
                path.write_text(json.dumps(old), encoding="utf-8")
                loaded = store.load("Race")
                self.assertEqual(loaded.maybe_renamed_paddles, ("M1", "RM"))
                # The names are left as they are.
                self.assertEqual(loaded.snapshot.back_paddle_bindings, paddles)

            # Saving one change to it doesn't vouch for the rest.
            store.save(replace(loaded, snapshot=replace(loaded.snapshot, step_size=10)))
            self.assertEqual(store.load("Race").maybe_renamed_paddles, ("M1", "RM"))

    def test_the_mark_is_left_out_where_it_says_nothing(self) -> None:
        for target in (ControllerButtonTarget.A, None):
            snapshot = replace(
                _full_snapshot(),
                back_paddle_bindings={MacroSlot.M1: BackPaddleBinding(target=target)},
            )
            self.assertNotIn("button_names", WrapperProfile("Race", snapshot).to_dict())


class AtomicSaveTests(unittest.TestCase):
    """Unique temporary files publish only complete profiles by replacement."""

    def test_save_writes_temp_then_replaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = WrapperProfileStore(tmpdir)

            original_replace = os.replace
            replace_calls: list[tuple[str, str]] = []

            def _spy(source, target):
                replace_calls.append((Path(source).name, Path(target).name))
                return original_replace(source, target)

            with patch("zd_app.storage.atomic_write.os.replace", _spy):
                store.save(_profile("Apex Tuned", description="Ranked FPS"))

            self.assertEqual(len(replace_calls), 1)
            source, target = replace_calls[0]
            self.assertTrue(source.startswith(".apex-tuned.json."))
            self.assertTrue(source.endswith(".tmp"))
            self.assertEqual(target, "apex-tuned.json")
            self.assertEqual(list(Path(tmpdir).glob("*.tmp")), [])
            loaded = store.load("Apex Tuned")
            self.assertEqual(loaded.description, "Ranked FPS")
            self.assertEqual(loaded.snapshot, _full_snapshot())

    def test_a_profile_too_large_to_read_back_is_not_saved(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = WrapperProfileStore(tmpdir)
            store.save(_profile("Apex"))
            before = (Path(tmpdir) / "apex.json").read_bytes()
            for save in (store.save, store.save_new):
                with self.assertRaises(WrapperProfileError):
                    save(_profile("Apex", description="x" * 1024 * 1024))
            self.assertEqual((Path(tmpdir) / "apex.json").read_bytes(), before)
            self.assertEqual(len(list(Path(tmpdir).iterdir())), 1)

    def test_failed_write_leaves_existing_profile_intact(self) -> None:
        """A write that raises mid-stream must not corrupt the previous file."""
        with tempfile.TemporaryDirectory() as tmpdir:
            store = WrapperProfileStore(tmpdir)
            store.save(_profile("Apex Tuned", description="original"))
            final_path = Path(tmpdir) / "apex-tuned.json"
            before_bytes = final_path.read_bytes()

            original_fdopen = os.fdopen

            class FailingWriter:
                def __init__(self, fd, mode):
                    self.handle = original_fdopen(fd, mode)

                def __enter__(self):
                    return self

                def write(self, data):
                    self.handle.write(data[:10])
                    raise OSError("disk full mid-write")

                def __exit__(self, *exc):
                    self.handle.close()

            with patch("zd_app.storage.atomic_write.os.fdopen", FailingWriter):
                with self.assertRaises(WrapperProfileError):
                    store.save(_profile("Apex Tuned", description="updated"))

            self.assertEqual(final_path.read_bytes(), before_bytes)
            self.assertEqual(store.load("Apex Tuned").description, "original")
            self.assertEqual(list(Path(tmpdir).glob("*.tmp")), [])

    def test_temp_straggler_is_invisible_to_list_profiles(self) -> None:
        """``*.json`` glob does not match ``.json.tmp`` — a crashed write's
        straggler must not surface as a (corrupt) profile."""
        with tempfile.TemporaryDirectory() as tmpdir:
            (Path(tmpdir) / "apex-tuned.json.tmp").write_text(
                "half-written", encoding="utf-8"
            )
            store = WrapperProfileStore(tmpdir)

            profiles, skipped = store.list_profiles()

            self.assertEqual(profiles, [])
            self.assertEqual(skipped, [])


class AtomicSaveNewTests(unittest.TestCase):
    def test_save_new_treats_legacy_mixed_script_filename_as_occupied(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = WrapperProfileStore(tmpdir)
            legacy_path = Path(tmpdir) / "caf.json"
            legacy_path.write_text(
                json.dumps(_profile("Café", description="legacy").to_dict()),
                encoding="utf-8",
            )
            original_bytes = legacy_path.read_bytes()
            incoming = _profile("Café", description="new")

            path = store.save_new(incoming)

            self.assertEqual(incoming.name, "Café (2)")
            self.assertEqual(path.name, "caf-2.json")
            self.assertEqual(legacy_path.read_bytes(), original_bytes)

    def test_save_new_retries_cross_script_numeric_suffix_collision(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = WrapperProfileStore(tmpdir)
            store.save(_profile("导入的配置"))
            chinese_duplicate = _profile("导入的配置")
            store.save_new(chinese_duplicate)
            store.save(_profile("가져온 프로필"))
            korean_duplicate = _profile("가져온 프로필")

            path = store.save_new(korean_duplicate)

            self.assertEqual(chinese_duplicate.name, "导入的配置 (2)")
            self.assertEqual(korean_duplicate.name, "가져온 프로필 (3)")
            self.assertEqual(path.name, "3.json")
            self.assertEqual(
                store.load(korean_duplicate.name).name,
                korean_duplicate.name,
            )

    def test_save_new_preserves_and_uniquifies_localized_names(self) -> None:
        for name in ("导入的配置", "가져온 프로필"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmpdir:
                store = WrapperProfileStore(tmpdir)
                store.save(_profile(name))
                incoming = _profile(name)

                path = store.save_new(incoming)

                self.assertEqual(incoming.name, f"{name} (2)")
                self.assertEqual(path.stem, slugify(incoming.name))
                self.assertEqual(store.load(incoming.name).name, incoming.name)

    def test_save_new_never_overwrites_an_occupied_filename(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = WrapperProfileStore(tmpdir)
            occupied = Path(tmpdir) / "occupied.json"
            occupied.write_text(
                json.dumps(_profile("Different Internal Name").to_dict()),
                encoding="utf-8",
            )
            original_bytes = occupied.read_bytes()
            incoming = _profile("Occupied")

            path = store.save_new(incoming)

            self.assertEqual(path.name, "occupied-2.json")
            self.assertEqual(incoming.name, "Occupied (2)")
            self.assertEqual(occupied.read_bytes(), original_bytes)

    def test_save_new_retries_when_destination_appears_at_publish(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = WrapperProfileStore(tmpdir)
            real_link = os.link
            raced = False
            competitor = _profile("Competing Writer", description="must survive")
            competitor_bytes = json.dumps(competitor.to_dict(), indent=2).encode(
                "utf-8"
            )

            def racing_link(source, destination):
                nonlocal raced
                destination = Path(destination)
                if not raced and destination.name == "race.json":
                    raced = True
                    destination.write_bytes(competitor_bytes)
                return real_link(source, destination)

            incoming = _profile("Race", description="new profile")
            with patch(
                "zd_app.storage.wrapper_profile_store.os.link",
                side_effect=racing_link,
            ):
                path = store.save_new(incoming)

            self.assertTrue(raced)
            self.assertEqual(path.name, "race-2.json")
            self.assertEqual(incoming.name, "Race (2)")
            self.assertEqual(
                (Path(tmpdir) / "race.json").read_bytes(), competitor_bytes
            )
            self.assertEqual(list(Path(tmpdir).glob("*.tmp")), [])

    @unittest.skipUnless(os.name == "nt", "a rename only refuses to replace on Windows")
    def test_save_new_works_on_a_drive_without_hard_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, patch(
            "zd_app.storage.wrapper_profile_store.os.link",
            side_effect=OSError("not supported"),
        ):
            store = WrapperProfileStore(tmpdir)
            first = store.save_new(_profile("Same", description="first"))
            before = first.read_bytes()
            second = store.save_new(_profile("Same", description="second"))

            self.assertEqual((first.name, second.name), ("same.json", "same-2.json"))
            self.assertEqual(first.read_bytes(), before)
            self.assertEqual(list(Path(tmpdir).glob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
