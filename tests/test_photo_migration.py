"""Tests for moving photos out of the publicly served `www/` folder."""

from __future__ import annotations

import asyncio
import logging
import shutil

import pytest
from homeassistant.config_entries import ConfigEntryState

from custom_components.a_petits_pas import photo_migration
from custom_components.a_petits_pas.const import DOMAIN
from custom_components.a_petits_pas.photo_migration import async_migrate_photos

from .conftest import async_setup_mock_entry

PERSON_ID = "1000001"


@pytest.fixture
def dirs(hass, tmp_path, monkeypatch):
    """Isolated config and media directories; returns (old_root, new_root)."""
    config_dir = tmp_path / "config"
    monkeypatch.setattr(hass.config, "path", lambda *args: str(config_dir.joinpath(*args)))
    monkeypatch.setattr(hass.config, "media_dirs", {"local": str(tmp_path / "media")})
    return config_dir / "www" / DOMAIN, tmp_path / "media" / DOMAIN


def _write(path, content: bytes = b"photo") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def _files(root) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


async def test_moves_photos_and_removes_old_folder(hass, dirs, caplog):
    old, new = dirs
    caplog.set_level(logging.INFO)
    _write(old / PERSON_ID / "today" / "1.jpg", b"today")
    _write(old / PERSON_ID / "archive" / "2026-09-14_1.jpg", b"archive")
    _write(old / "2" / "archive" / "2026-09-14_2.jpg", b"other child")
    (old / "3" / "today").mkdir(parents=True)  # empty folders are removed too

    await async_migrate_photos(hass)

    assert _files(new) == {
        f"{PERSON_ID}/today/1.jpg": b"today",
        f"{PERSON_ID}/archive/2026-09-14_1.jpg": b"archive",
        "2/archive/2026-09-14_2.jpg": b"other child",
    }
    assert not old.exists()
    assert old.parent.is_dir()  # www/ itself is not ours to delete
    assert "Migrated 3 photo(s)" in caplog.text
    assert "publicly accessible" not in caplog.text


async def test_existing_target_is_kept_and_source_removed(hass, dirs, caplog):
    old, new = dirs
    caplog.set_level(logging.INFO)
    relative = f"{PERSON_ID}/archive/2026-09-14_1.jpg"
    _write(old / relative, b"old copy")
    _write(new / relative, b"new copy")

    await async_migrate_photos(hass)

    assert _files(new) == {relative: b"new copy"}
    assert not old.exists()
    assert "Migrated 0 photo(s)" in caplog.text
    assert "1 duplicate(s) removed" in caplog.text


def test_second_run_has_no_effect(tmp_path, caplog):
    old, new = tmp_path / "old", tmp_path / "new"
    _write(old / PERSON_ID / "today" / "1.jpg")
    assert photo_migration._migrate_photos(old, new) == 1
    before = _files(new)
    caplog.clear()
    caplog.set_level(logging.INFO)

    assert photo_migration._migrate_photos(old, new) == 0

    assert _files(new) == before
    assert not old.exists()
    assert caplog.text == ""


async def test_nothing_to_migrate_creates_nothing(hass, dirs):
    old, new = dirs
    await async_migrate_photos(hass)
    assert not old.exists()
    assert not new.exists()


async def test_runs_once_and_concurrent_callers_wait(hass, dirs, monkeypatch):
    old, new = dirs
    _write(old / PERSON_ID / "today" / "1.jpg")
    calls = []
    real = photo_migration._migrate_photos

    def spy(*args):
        calls.append(args)
        return real(*args)

    monkeypatch.setattr(photo_migration, "_migrate_photos", spy)

    async def migrate_then_check():
        await async_migrate_photos(hass)
        assert (new / PERSON_ID / "today" / "1.jpg").is_file()

    await asyncio.gather(migrate_then_check(), migrate_then_check())
    await async_migrate_photos(hass)

    assert len(calls) == 1


def test_unrelated_files_are_left_in_place_with_a_warning(tmp_path, caplog):
    old, new = tmp_path / "old", tmp_path / "new"
    _write(old / PERSON_ID / "today" / "1.jpg")
    _write(old / PERSON_ID / "notes.txt", b"mine")

    assert photo_migration._migrate_photos(old, new) == 1

    assert _files(old) == {f"{PERSON_ID}/notes.txt": b"mine"}
    assert "publicly accessible" in caplog.text


def test_interrupted_copy_keeps_source_and_leaves_no_partial_target(tmp_path, monkeypatch):
    """A truncated target would get the source deleted as a duplicate next run."""
    old, new = tmp_path / "old", tmp_path / "new"
    relative = f"{PERSON_ID}/archive/2026-09-14_1.jpg"
    _write(old / relative, b"complete")

    def disk_full(source, target):
        target.write_bytes(b"comp")
        raise OSError("No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "copy2", disk_full)
        assert photo_migration._migrate_photos(old, new) == 0

    assert _files(old) == {relative: b"complete"}
    assert _files(new) == {}
    assert photo_migration._migrate_photos(old, new) == 1
    assert _files(new) == {relative: b"complete"}


def test_symlinked_old_folder_does_not_delete_the_only_copy(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    relative = f"{PERSON_ID}/archive/2026-09-14_1.jpg"
    _write(new / relative)
    old.symlink_to(new, target_is_directory=True)

    assert photo_migration._migrate_photos(old, new) == 0

    assert _files(new) == {relative: b"photo"}


async def test_setup_migrates_before_first_refresh(hass, aioclient_mock, dirs):
    old, new = dirs
    filename = "2026-09-14_60001.jpg"
    _write(old / PERSON_ID / "archive" / filename)

    entry = await async_setup_mock_entry(hass, aioclient_mock)

    assert entry.state is ConfigEntryState.LOADED
    assert not old.exists()
    # Only the first refresh has run, and it already sees the migrated photo.
    child = hass.data[DOMAIN][entry.entry_id].data.children[PERSON_ID]
    assert any(filename in url for url in child.archive_photo_urls)


async def test_permission_error_does_not_fail_setup(
    hass, aioclient_mock, dirs, monkeypatch, caplog
):
    old, new = dirs
    locked = f"{PERSON_ID}/archive/2026-09-13_1.jpg"
    readable = f"{PERSON_ID}/archive/2026-09-14_2.jpg"
    _write(old / locked)
    _write(old / readable)
    real_copy = shutil.copy2

    def copy2(source, target, **kwargs):
        if source == old / locked:
            raise PermissionError(13, "Permission denied")
        return real_copy(source, target, **kwargs)

    monkeypatch.setattr(shutil, "copy2", copy2)

    entry = await async_setup_mock_entry(hass, aioclient_mock)

    assert entry.state is ConfigEntryState.LOADED
    assert list(_files(old)) == [locked]
    assert (new / readable).is_file()
    assert "Could not migrate photo" in caplog.text
    assert "publicly accessible" in caplog.text


async def test_unexpected_error_does_not_fail_setup(
    hass, aioclient_mock, dirs, monkeypatch, caplog
):
    def boom(*args):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(photo_migration, "_migrate_photos", boom)

    entry = await async_setup_mock_entry(hass, aioclient_mock)

    assert entry.state is ConfigEntryState.LOADED
    assert "Could not migrate photos from" in caplog.text
