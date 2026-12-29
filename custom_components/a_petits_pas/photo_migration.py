"""Move journal photos saved by earlier versions out of the public `www/` folder.

Everything under `www/` is served by Home Assistant at `/local/` without any
authentication. Photos now live under `photo_root()` (see http.py).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
from pathlib import Path

from homeassistant.core import HomeAssistant

from .const import DOMAIN, PHOTO_DIR_ARCHIVE, PHOTO_DIR_TODAY
from .http import photo_root

_LOGGER = logging.getLogger(__name__)

_DATA_MIGRATION_LOCK = f"{DOMAIN}_photo_migration_lock"
_DATA_MIGRATION_DONE = f"{DOMAIN}_photo_migration_done"


def _move_file(source: Path, target: Path) -> None:
    """Move a file, possibly across filesystems, without truncating `target`.

    /config and /media can be separate mounts, so a plain rename is not enough.
    Copying through a temporary file matters: a half-written target would make
    a later run delete the only complete copy as a "duplicate".
    """
    partial = target.with_name(f"{target.name}.part")
    try:
        shutil.copy2(source, partial)
        partial.replace(target)
    finally:
        partial.unlink(missing_ok=True)
    source.unlink()


def _migrate_photos(old_root: Path, new_root: Path) -> int:
    """Move `<person_id>/{today,archive}/*.jpg` and return how many were moved.

    When the target already exists it is kept and the source is deleted. Files
    that cannot be migrated are logged and left in place.
    """
    if not old_root.is_dir():
        return 0

    moved = duplicates = 0
    for folder in (PHOTO_DIR_TODAY, PHOTO_DIR_ARCHIVE):
        for source in old_root.glob(f"*/{folder}/*.jpg"):
            target = new_root / source.relative_to(old_root)
            try:
                if not target.exists():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    _move_file(source, target)
                    moved += 1
                # Through a symlink both paths can be the same file: deleting
                # the "source" would then destroy the only copy.
                elif not source.samefile(target):
                    source.unlink()
                    duplicates += 1
            except OSError as err:
                _LOGGER.warning("Could not migrate photo %s to %s: %s", source, target, err)

    # Bottom-up; rmdir refuses to delete anything that is not empty.
    for directory, _, _ in os.walk(old_root, topdown=False):
        with contextlib.suppress(OSError):
            os.rmdir(directory)

    _LOGGER.info(
        "Migrated %d photo(s) from %s to %s (%d duplicate(s) removed)",
        moved,
        old_root,
        new_root,
        duplicates,
    )
    if old_root.exists():
        _LOGGER.warning(
            "%s could not be removed; any file left in it is still publicly "
            "accessible under /local/%s/",
            old_root,
            DOMAIN,
        )
    return moved


async def async_migrate_photos(hass: HomeAssistant) -> None:
    """Run the migration once per Home Assistant run. Never raises on failure.

    Config entries can be set up concurrently: the lock makes every one of them
    wait for the migration to finish before going on to read the photos.
    """
    lock: asyncio.Lock = hass.data.setdefault(_DATA_MIGRATION_LOCK, asyncio.Lock())
    async with lock:
        if hass.data.get(_DATA_MIGRATION_DONE):
            return
        old_root = Path(hass.config.path("www", DOMAIN))
        try:
            await hass.async_add_executor_job(_migrate_photos, old_root, photo_root(hass))
        except Exception:  # a failed migration must not fail the setup
            _LOGGER.warning("Could not migrate photos from %s", old_root, exc_info=True)
        hass.data[_DATA_MIGRATION_DONE] = True
