"""Check list response size, resource bounds, authentication and originals."""
from io import BytesIO
import os
import threading

from PIL import Image

import card_preview
import image_resources
from test_completion_downloads import client, saved_job


URL = "/results/old-job/images/diagram_001.png"
CARD = URL + "?preview=card"


def fixture(path, value):
    with Image.new("RGB", (1280, 720), value) as shape:
        shape.save(path, "PNG", compress_level=0)
    return path.read_bytes()


def test_grid_only_smaller_revalidated_and_invalidated_on_replace(client, tmp_path):
    job = saved_job(tmp_path)
    path = job / "images" / "diagram_001.png"
    old = fixture(path, "red")
    before = set(job.rglob("*"))
    result = client.get(CARD)
    assert result.mimetype == "image/webp" and len(result.data) < len(old)
    assert result.cache_control.private and result.cache_control.no_cache
    with Image.open(BytesIO(result.data)) as card:
        assert card.size == (640, 360)
    headers = {"If-None-Match": result.headers["ETag"]}
    assert client.get(CARD, headers=headers).status_code == 304
    assert client.get(URL).data == old == path.read_bytes()
    assert set(job.rglob("*")) == before
    assert client.application.test_client().get(CARD, headers=headers).status_code == 302
    stamp = path.stat().st_mtime_ns
    new = fixture(path, "blue")
    os.utime(path, ns=(stamp+2000000000, stamp+2000000000))
    updated = client.get(CARD, headers=headers)
    assert updated.status_code == 200 and updated.data != result.data
    assert client.get(URL).data == new


def test_fallbacks_do_not_change_files_or_block_generation(client, tmp_path, monkeypatch):
    path = saved_job(tmp_path) / "images" / "diagram_001.png"
    assert client.get(CARD).data == path.read_bytes()
    original = fixture(path, "orange")
    slot = threading.BoundedSemaphore(1)
    monkeypatch.setattr(image_resources, "_slots", slot)
    with slot:
        assert client.get(CARD).data == original
    assert client.get(CARD).mimetype == "image/webp"
    monkeypatch.setattr(card_preview, "MAX_BYTES", 1)
    card_preview._encode.cache_clear()
    assert client.get(CARD).data == original
    path.write_bytes(b"?" * 40000)
    assert client.get(CARD).data == path.read_bytes()
    assert slot.acquire(blocking=False)
    slot.release()
