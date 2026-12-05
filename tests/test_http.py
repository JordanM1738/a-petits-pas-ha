"""Tests for the authenticated photo view and signed URL helpers."""

from __future__ import annotations

from pathlib import Path

import pytest
from homeassistant.setup import async_setup_component

from custom_components.a_petits_pas import http as photo_http
from custom_components.a_petits_pas.http import (
    async_prune_signed_cache,
    async_register_photo_view,
    async_signed_photo_url,
    photo_root,
)

JPEG = b"\xff\xd8\xff\xe0fake-jpeg"


@pytest.fixture
async def photo_hass(hass, tmp_path, monkeypatch):
    """HA with the http component, the photo view, and a photo on disk."""
    monkeypatch.setattr(hass.config, "path", lambda *args: str(tmp_path.joinpath(*args)))
    monkeypatch.setattr(hass.config, "media_dirs", {"local": str(tmp_path / "media")})
    folder = tmp_path / "media" / "a_petits_pas" / "1000001" / "today"
    folder.mkdir(parents=True)
    (folder / "123.jpg").write_bytes(JPEG)
    (tmp_path / "media" / "a_petits_pas" / "secrets.yaml").write_text("secret: 1")
    (tmp_path / "secrets.yaml").write_text("secret: 1")
    assert await async_setup_component(hass, "http", {})
    async_register_photo_view(hass)
    return hass


BASE = "/api/a_petits_pas/photo"


async def test_photo_root_uses_local_media_dir(hass, tmp_path, monkeypatch):
    monkeypatch.setattr(hass.config, "media_dirs", {"local": str(tmp_path / "media")})
    assert photo_root(hass) == tmp_path / "media" / "a_petits_pas"


@pytest.mark.parametrize("media_dirs", [{}, {"nas": "/mnt/nas"}])
async def test_photo_root_falls_back_to_config_dir(hass, monkeypatch, media_dirs):
    monkeypatch.setattr(hass.config, "media_dirs", media_dirs)
    assert photo_root(hass) == Path(hass.config.path("a_petits_pas"))


@pytest.mark.parametrize("subdir", [(), ("media",), ("media", "..")])
async def test_photo_root_is_never_under_www(hass, monkeypatch, subdir):
    media_dir = str(Path(hass.config.path("www")).joinpath(*subdir))
    monkeypatch.setattr(hass.config, "media_dirs", {"local": media_dir})
    assert photo_root(hass) == Path(hass.config.path("a_petits_pas"))


async def test_requires_auth(photo_hass, hass_client_no_auth):
    client = await hass_client_no_auth()
    resp = await client.get(f"{BASE}/1000001/today/123.jpg")
    assert resp.status == 401


async def test_signed_url_serves_photo(photo_hass, hass_client_no_auth):
    url = async_signed_photo_url(photo_hass, "1000001", "today", "123.jpg")
    assert "authSig=" in url
    client = await hass_client_no_auth()
    resp = await client.get(url)
    assert resp.status == 200
    assert await resp.read() == JPEG
    assert resp.headers["Cache-Control"] == "private, max-age=86400"


async def test_bearer_token_serves_photo(photo_hass, hass_client):
    client = await hass_client()
    resp = await client.get(f"{BASE}/1000001/today/123.jpg")
    assert resp.status == 200


@pytest.mark.parametrize(
    "path",
    [
        "/1000001/other/123.jpg",  # bad folder
        "/1000001/today/123.png",  # bad extension
        "/1000001/today/missing.jpg",  # nonexistent file
        "/abc/today/123.jpg",  # non-numeric person_id
        "/1000001/today/..%2F..%2Fsecrets.yaml",  # traversal in filename
        "/1000001/..%2F..%2F..%2Fsecrets.yaml/x.jpg",  # traversal in folder
        "/..%2F..%2Fsecrets.yaml/today/123.jpg",  # traversal in person_id
        "/1000001/today/..%2Fsecrets.yaml",
    ],
)
async def test_invalid_requests_are_rejected(photo_hass, hass_client, path):
    """Never 200. HA's security filter answers 400 to encoded traversal before
    the view runs; everything else reaches the view's strict validation (404)."""
    client = await hass_client()
    resp = await client.get(f"{BASE}{path}")
    assert resp.status == (400 if "%2F" in path else 404)


@pytest.mark.parametrize(
    ("person_id", "folder", "filename"),
    [
        ("1000001", "today", "../../secrets.yaml"),
        ("1000001", "../..", "secrets.yaml"),
        ("../..", "today", "123.jpg"),
        ("1000001", "today", "123.jpg/../x.jpg"),
        ("1000001", "today", ".jpg"),
        ("1000001", "today", "a.jpg\n"),
        ("１２", "today", "123.jpg"),
    ],
)
async def test_view_validation_rejects_traversal(photo_hass, person_id, folder, filename):
    """Bypass HA's filter and hit the view's own validation directly."""
    from unittest.mock import MagicMock

    from aiohttp import web

    from custom_components.a_petits_pas.http import AmisgestPhotoView

    request = MagicMock()
    with pytest.raises(web.HTTPNotFound):
        await AmisgestPhotoView().get(request, person_id, folder, filename)


async def test_register_view_is_idempotent(photo_hass):
    async_register_photo_view(photo_hass)  # second call must not raise or re-register
    assert photo_hass.data[photo_http._DATA_VIEW_REGISTERED] is True


async def test_signed_url_cached_then_resigned(hass, monkeypatch):
    assert await async_setup_component(hass, "http", {})
    clock = [1000.0]
    monkeypatch.setattr(photo_http.time, "monotonic", lambda: clock[0])
    signs = []

    def fake_sign(hass_, path, expiration, **kwargs):
        signs.append((path, expiration, kwargs))
        return f"{path}?authSig={len(signs)}"

    monkeypatch.setattr(photo_http, "async_sign_path", fake_sign)

    first = async_signed_photo_url(hass, "1", "today", "a.jpg")
    clock[0] += 11 * 3600
    assert async_signed_photo_url(hass, "1", "today", "a.jpg") == first
    assert len(signs) == 1
    assert signs[0][2] == {"use_content_user": True}
    assert signs[0][1].total_seconds() == 24 * 3600

    clock[0] += 2 * 3600  # 13h after signing
    assert async_signed_photo_url(hass, "1", "today", "a.jpg") != first
    assert len(signs) == 2


async def test_prune_signed_cache(hass):
    assert await async_setup_component(hass, "http", {})
    keep = async_signed_photo_url(hass, "1", "today", "a.jpg").split("?")[0]
    async_signed_photo_url(hass, "1", "today", "b.jpg")
    async_prune_signed_cache(hass, {keep})
    assert list(hass.data[photo_http._DATA_SIGNED_CACHE]) == [keep]
