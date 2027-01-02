"""File-backed local Wrapper Profile storage."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import unicodedata
from pathlib import Path
from uuid import uuid4

from zd_app.models import WrapperProfile, utc_now_iso
from zd_app.storage._import_guards import MAX_IMPORT_BYTES, read_guarded_json
from zd_app.storage.atomic_write import atomic_write_bytes
from zd_app.storage.settings_store import initialize_user_data_dir


_LEGACY_SLUG_RE = re.compile(r"[^a-z0-9]+")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")
MAX_PROFILE_NAME_LEN = 64
DEFAULT_IMPORTED_NAME = "Imported Profile"
TEMP_SUFFIX = ".tmp"
logger = logging.getLogger(__name__)


def slugify(name: str) -> str:
    """Return a compatible, ASCII-only filesystem identity for ``name``.

    Existing profiles keep the exact legacy ASCII slug they were saved under.
    A valid name whose legacy slug is empty (for example a pure Chinese or
    Korean display name) receives a deterministic hash of its NFKC/casefolded
    text. This separates localized display identity from the path while path
    separators, symbols, and formatting characters can never reach a filename.
    """

    legacy = _LEGACY_SLUG_RE.sub("-", name.strip().lower()).strip("-")
    # Every nonempty legacy result is a persisted identity, including numeric
    # suffixes from names such as "配置 (2)" -> "2". Preserve it exactly so an
    # upgrade never orphans a profile. New-name collision handling enumerates
    # these stems and save_new publishes atomically, so separate localized
    # defaults that propose the same numeric suffix are retried safely.
    if legacy:
        return legacy
    # JSON can decode an escaped lone surrogate, which is not a Unicode
    # scalar value and cannot enter the UTF-8 hash below. Existing nonempty
    # legacy identities above still resolve to their original filenames.
    if _SURROGATE_RE.search(name):
        return ""
    normalized = unicodedata.normalize("NFKC", name).strip().casefold()
    if not any(character.isalnum() for character in normalized):
        return ""
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:24]
    return f"profile-{digest}"


def sanitize_display_name(name: object) -> str:
    """Strip control characters and cap the length of an untrusted name.

    Identity always rides ``slugify`` (a hostile name can never reach a path),
    but the display name is shown verbatim in the UI, so drop control
    characters (NUL, newlines, terminal escapes) and cap the length. Returns
    ``""`` when the input is unusable; callers pick a fallback.
    """

    # Malformed Unicode is unusable just like a non-string name: callers
    # propose their existing fallback rather than retaining a display name
    # that cannot be encoded. Valid non-BMP characters are unaffected.
    if not isinstance(name, str) or _SURROGATE_RE.search(name):
        return ""
    cleaned = _CONTROL_CHARS_RE.sub("", name).strip()
    return cleaned[:MAX_PROFILE_NAME_LEN]


def unique_display_name(desired: object, existing_slugs: set[str]) -> str:
    """A sanitized display name whose slug does not collide with existing ones.

    Adds a number to the name, because a profile is known by its name.
    """

    base = sanitize_display_name(desired)
    if not slugify(base):
        base = DEFAULT_IMPORTED_NAME
    candidate = base
    counter = 2
    while slugify(candidate) in existing_slugs:
        suffix = f" ({counter})"
        candidate = f"{base[:MAX_PROFILE_NAME_LEN - len(suffix)]}{suffix}"
        counter += 1
    return candidate


class WrapperProfileError(Exception):
    """Raised by WrapperProfileStore for invalid names and profile IO errors."""


def _encode(profile: WrapperProfile) -> bytes:
    """The file's bytes, refusing one too large for the app to read back."""

    # Match the previous UTF-8 text writer's native newline translation.
    payload = json.dumps(profile.to_dict(), indent=2).replace("\n", os.linesep)
    data = payload.encode("utf-8")
    if len(data) > MAX_IMPORT_BYTES:
        raise WrapperProfileError(
            f"Profile {profile.name!r} is too large (limit {MAX_IMPORT_BYTES} bytes)"
        )
    return data


def _reason(exc: OSError) -> str:
    """What went wrong, without the folder path: this text is shown and logged."""

    return exc.strerror or type(exc).__name__


def _publish_new(temp_path: Path, path: Path) -> None:
    """Give the finished file its name, never replacing one already there."""

    try:
        os.link(temp_path, path)
    except FileExistsError:
        raise
    except OSError:
        # Some drives have no hard links. On Windows a rename won't replace.
        if os.name != "nt":
            raise
        os.rename(temp_path, path)


def _contained(base: Path, filename: str) -> Path:
    """Confirm ``base / filename`` resolves to a direct child of ``base``.

    Defense in depth: even though ``filename`` is always a bare slug, verify the resolved path stays inside
    ``base`` before any write uses it.
    """

    path = base / filename
    if path.resolve().parent != base.resolve():
        raise WrapperProfileError(f"Refusing profile path outside base dir: {filename!r}")
    return path


class WrapperProfileStore:
    def __init__(self, base_dir: str | Path | None = None):
        if base_dir is None:
            self.base_dir = initialize_user_data_dir() / "wrapper_profiles"
        else:
            self.base_dir = Path(base_dir)
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def list_profiles(self) -> tuple[list[WrapperProfile], list[Path]]:
        """Return readable profiles and skipped files sorted by last-modified time."""

        profiles: list[WrapperProfile] = []
        skipped: list[Path] = []
        for path in self.base_dir.glob("*.json"):
            try:
                profiles.append(WrapperProfile.from_dict(read_guarded_json(path)))
            except (
                OSError,
                ValueError,
                RecursionError,
                json.JSONDecodeError,
                KeyError,
            ) as exc:
                logger.warning("Failed to load profile file (%s)", type(exc).__name__)
                skipped.append(path)
        profiles.sort(key=lambda profile: profile.last_modified_at, reverse=True)
        return profiles, skipped

    def exists(self, name: str) -> bool:
        slug = slugify(name)
        if not slug:
            return False
        return self._path_for_slug(slug).exists()

    def find(self, name: str) -> WrapperProfile | None:
        """The readable profile stored where ``name`` would be, if any.

        Its name can differ: "FPS" and "FPS!" share a file name.
        """

        try:
            return self.load(name)
        except WrapperProfileError:
            return None

    def load(self, name: str) -> WrapperProfile:
        slug = self._slug_or_raise(name)
        path = self._path_for_slug(slug)
        if not path.exists():
            raise WrapperProfileError(f"Profile not found: {name!r}")
        try:
            return WrapperProfile.from_dict(read_guarded_json(path))
        except (OSError, ValueError, RecursionError, json.JSONDecodeError, KeyError) as exc:
            raise WrapperProfileError(f"Profile {name!r} is corrupted: {exc}") from exc

    def save(self, profile: WrapperProfile) -> Path:
        """Persist or overwrite a profile and update its last-modified time.

        Write through an exclusively created unique temp's held descriptor,
        flush+fsync, then replace the destination. A preplanted
        ``<slug>.json.tmp`` is never opened and simultaneous saves have
        separate temporary files. Crash stragglers remain invisible to
        ``list_profiles``'s ``*.json`` glob.
        """

        slug = self._slug_or_raise(profile.name)
        profile.last_modified_at = utc_now_iso()
        path = self._path_for_slug(slug)
        data = _encode(profile)
        try:
            return atomic_write_bytes(
                path,
                data,
                on_fsync_error=lambda temp_path: logger.debug(
                    "fsync unavailable for %s", temp_path, exc_info=True
                ),
            )
        except OSError as exc:
            raise WrapperProfileError(
                f"Could not write profile {profile.name!r}: {_reason(exc)}"
            ) from exc

    def save_new(self, profile: WrapperProfile) -> Path:
        """Atomically save a collision-free new profile without overwriting.

        The UI's pre-save name scan is advisory: a valid file can have an
        internal name that differs from its filename, and another process can
        create the proposed destination after enumeration. Publish a complete
        temporary file with ``os.link`` so the final path is created only when
        it does not already exist. On collision, retry with a friendly numeric
        suffix. The hard-link operation is same-volume and atomic; a crash can
        leave only an ignored ``*.tmp`` link, never a partial visible profile.
        """

        base_name = unique_display_name(profile.name, set())
        counter = 1
        while True:
            if counter == 1:
                candidate = base_name
            else:
                suffix = f" ({counter})"
                candidate = (
                    f"{base_name[:MAX_PROFILE_NAME_LEN - len(suffix)]}{suffix}"
                )
            slug = self._slug_or_raise(candidate)
            path = self._path_for_slug(slug)
            temp_path = _contained(
                self.base_dir,
                f".{slug}.{uuid4().hex}.json{TEMP_SUFFIX}",
            )
            profile.name = candidate
            profile.last_modified_at = utc_now_iso()
            data = _encode(profile)

            try:
                with open(temp_path, "xb") as handle:
                    handle.write(data)
                    handle.flush()
                    try:
                        os.fsync(handle.fileno())
                    except OSError:
                        logger.debug(
                            "fsync unavailable for %s", temp_path, exc_info=True
                        )
            except OSError as exc:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    logger.debug(
                        "Could not clean failed profile temp %s",
                        temp_path,
                        exc_info=True,
                    )
                raise WrapperProfileError(
                    f"Could not prepare new profile {candidate!r}: {_reason(exc)}"
                ) from exc

            collision = False
            try:
                _publish_new(temp_path, path)
            except FileExistsError:
                collision = True
            except OSError as exc:
                raise WrapperProfileError(
                    f"Could not publish new profile {candidate!r}: {_reason(exc)}"
                ) from exc
            finally:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    logger.warning(
                        "Could not remove published profile temp %s",
                        temp_path.name,
                        exc_info=True,
                    )

            if collision:
                counter += 1
                continue
            return path

    def delete(self, name: str) -> bool:
        """Remove a profile by name. Returns True if a file was removed."""

        slug = slugify(name)
        if not slug:
            return False
        path = self._path_for_slug(slug)
        if not path.exists():
            return False
        try:
            path.unlink()
        except OSError as exc:
            raise WrapperProfileError(
                f"Could not delete profile {name!r}: {_reason(exc)}"
            ) from exc
        return True

    def rename(self, old_name: str, new_name: str) -> WrapperProfile:
        """Rename a profile, rejecting missing sources and target collisions."""

        old_slug = self._slug_or_raise(old_name)
        new_slug = self._slug_or_raise(new_name)
        if old_slug == new_slug:
            return self.load(old_name)
        old_path = self._path_for_slug(old_slug)
        if not old_path.exists():
            raise WrapperProfileError(f"Profile not found: {old_name!r}")
        if self._path_for_slug(new_slug).exists():
            raise WrapperProfileError(f"Profile already exists: {new_name!r}")

        profile = self.load(old_name)
        profile.name = new_name.strip()
        self.save(profile)
        old_path.unlink()
        return profile

    def import_from_file(self, path: str | Path) -> WrapperProfile:
        """Validate an untrusted wrapper-profile file and return it un-saved.

        Enforces the size/depth guards before parsing, rejects a non-object
        root, validates schema + field ranges via ``WrapperProfile.from_dict``
        (riding the snapshot codec), and replaces the imported name with a
        sanitized, collision-free display name. Does **not** save: the Safe-Import UI
        chooses save-as-new vs apply.
        """

        try:
            payload = read_guarded_json(path, local_only=True)
        except (OSError, ValueError) as exc:
            raise WrapperProfileError(f"Could not read import file {path!r}: {exc}") from exc
        if not isinstance(payload, dict):
            raise WrapperProfileError(f"Import file is not a JSON object: {path!r}")
        try:
            profile = WrapperProfile.from_dict(payload)
        except (KeyError, ValueError, TypeError) as exc:
            raise WrapperProfileError(
                f"Import file is not a valid wrapper profile: {exc}"
            ) from exc
        existing_slugs = {file.stem for file in self.base_dir.glob("*.json")}
        profile.name = unique_display_name(payload.get("name"), existing_slugs)
        return profile

    def _path_for_slug(self, slug: str) -> Path:
        return self.base_dir / f"{slug}.json"

    def _slug_or_raise(self, name: str) -> str:
        slug = slugify(name)
        if not slug:
            raise WrapperProfileError(f"Invalid profile name: {name!r}")
        return slug
