"""Authenticated HTTP access to the journal photos saved on disk.

Photos used to be written under `www/` and published as `/local/...` URLs,
which Home Assistant serves without any authentication. They are now stored
outside `www/` (see `photo_root`; older files are moved by photo_migration.py),
served by `AmisgestPhotoView` (requires auth) and exposed through signed URLs,
which keep working inside a plain `<img src>` where no Authorization header can
be attached.
"""

from __future__ import annotations

import os
import re
import time
from datetime import timedelta
from pathlib import Path

from aiohttp import web
from homeassistant.components.http import KEY_HASS, HomeAssistantView
from homeassistant.components.http.auth import async_sign_path
from homeassistant.core import HomeAssistant

from .const import DOMAIN, PHOTO_DIR_ARCHIVE, PHOTO_DIR_TODAY

PHOTO_URL_BASE = f"/api/{DOMAIN}/photo"

_PERSON_ID_RE = re.compile(r"^\d+$", re.ASCII)
_FILENAME_RE = re.compile(r"^[\w-]+\.jpg$", re.ASCII)
_VALID_FOLDERS = frozenset({PHOTO_DIR_TODAY, PHOTO_DIR_ARCHIVE})

SIGNED_URL_VALIDITY = timedelta(hours=24)
# Re-sign well before expiry, but not on every refresh, so that the `photos`
# attributes stay stable between coordinator updates.
SIGNED_URL_REFRESH_AFTER = timedelta(hours=12)

_DATA_VIEW_REGISTERED = f"{DOMAIN}_photo_view_registered"
_DATA_SIGNED_CACHE = f"{DOMAIN}_signed_photo_urls"


def photo_root(hass: HomeAssistant) -> Path:
    """Return the directory holding `<person_id>/{today,archive}/` photos.

    This is `a_petits_pas/` in the "local" media directory (`/media` on HAOS),
    or in the config directory if there is no such media directory. A media
    directory located under `www/` is ignored: `www/` is served publicly.
    """
    media_dir = hass.config.media_dirs.get("local")
    if media_dir:
        root = Path(media_dir) / DOMAIN
        # Lexical comparison only: this runs in the event loop (no disk I/O).
        if not Path(os.path.normpath(root)).is_relative_to(
            os.path.normpath(hass.config.path("www"))
        ):
            return root
    return Path(hass.config.path(DOMAIN))


def _is_valid(person_id: str, folder: str, filename: str) -> bool:
    return bool(
        _PERSON_ID_RE.fullmatch(person_id)
        and folder in _VALID_FOLDERS
        and _FILENAME_RE.fullmatch(filename)
    )


def _find_photo(root: Path, person_id: str, folder: str, filename: str) -> Path | None:
    path = root / person_id / folder / filename
    return path if path.is_file() else None


class AmisgestPhotoView(HomeAssistantView):
    """Serve a saved journal photo to authenticated (or signed-URL) requests."""

    url = PHOTO_URL_BASE + "/{person_id}/{folder}/{filename}"
    name = f"api:{DOMAIN}:photo"
    requires_auth = True

    async def get(
        self, request: web.Request, person_id: str, folder: str, filename: str
    ) -> web.StreamResponse:
        if not _is_valid(person_id, folder, filename):
            raise web.HTTPNotFound
        hass = request.app[KEY_HASS]
        path = await hass.async_add_executor_job(
            _find_photo, photo_root(hass), person_id, folder, filename
        )
        if path is None:
            raise web.HTTPNotFound
        return web.FileResponse(
            path,
            headers={"Cache-Control": "private, max-age=86400"},
        )


def async_register_photo_view(hass: HomeAssistant) -> None:
    """Register the photo view once, however many config entries exist."""
    if hass.data.get(_DATA_VIEW_REGISTERED):
        return
    hass.http.register_view(AmisgestPhotoView())
    hass.data[_DATA_VIEW_REGISTERED] = True


def async_signed_photo_url(hass: HomeAssistant, person_id: str, folder: str, filename: str) -> str:
    """Return a signed URL for a photo, stable for ~12h and valid for 24h."""
    path = f"{PHOTO_URL_BASE}/{person_id}/{folder}/{filename}"
    cache: dict[str, tuple[float, str]] = hass.data.setdefault(_DATA_SIGNED_CACHE, {})
    now = time.monotonic()
    cached = cache.get(path)
    if cached is not None and now - cached[0] < SIGNED_URL_REFRESH_AFTER.total_seconds():
        return cached[1]
    # No request is in flight in the coordinator, so sign as the content user.
    url = async_sign_path(hass, path, SIGNED_URL_VALIDITY, use_content_user=True)
    cache[path] = (now, url)
    return url


def async_prune_signed_cache(hass: HomeAssistant, keep_paths: set[str]) -> None:
    """Drop cached signatures for paths that are no longer in use."""
    cache: dict[str, tuple[float, str]] = hass.data.get(_DATA_SIGNED_CACHE, {})
    for path in [p for p in cache if p not in keep_paths]:
        del cache[path]
