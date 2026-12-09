from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.media.store import LocalMediaStore


def _put(store: LocalMediaStore, tmp: Path, content: bytes, ext: str = ".jpg") -> str:
    import asyncio

    src = tmp / f"src{ext}"
    src.write_bytes(content)
    return asyncio.run(store.put_file(src, ext=ext, mime="x")).key


def test_signed_media_get_head_range(settings: Settings, migrated_url: str, tmp_path: Path) -> None:
    data = bytes(range(256)) * 40
    with TestClient(create_app(settings)) as client:
        store: LocalMediaStore = client.app.state.media_store  # type: ignore[attr-defined]
        key = _put(store, tmp_path, data, ".mp4")
        url = store.public_url(key, 600)
        path = urlsplit(url).path + "?" + urlsplit(url).query

        r = client.get(path)
        assert r.status_code == 200
        assert r.content == data
        assert r.headers["content-type"] == "video/mp4"
        assert r.headers["x-robots-tag"] == "noindex"

        h = client.head(path)
        assert h.status_code == 200
        assert int(h.headers["content-length"]) == len(data)

        part = client.get(path, headers={"Range": "bytes=0-9"})
        assert part.status_code == 206
        assert part.content == data[:10]

        tampered = path.replace("sig=", "sig=0")
        assert client.get(tampered).status_code == 403
        assert client.get(f"/media/{key}").status_code == 403
        assert client.get("/media/../../etc/passwd?exp=9999999999&sig=x").status_code in (403, 404)

        # firma valida ma file cancellato
        (store.root / key).unlink()
        assert client.get(path).status_code == 404
