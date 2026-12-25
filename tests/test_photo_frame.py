"""No network. Exercise both providers and every legacy export from the same source."""
import asyncio
import base64
from io import BytesIO
from types import SimpleNamespace
from zipfile import ZipFile

from PIL import Image
import pytest

import generator
import photo_frame
import photo_mark
from test_completion_downloads import client
from utils import save_json


def test_unknown_legacy_metadata_and_damaged_png_are_not_converted(tmp_path):
    for invalid in (None, [], {"items": [None, {"type": "realphoto", "filename": 123}]}):
        assert not photo_frame.legacy_photos(invalid)
    path = tmp_path / "broken.png"
    path.write_bytes(b"broken")
    assert photo_frame.legacy_png(path) is None


def sample_png(size=(96, 64)):
    with Image.new("RGB", size, "white") as img, BytesIO() as buf:
        img.paste("red", photo_frame.frame_box(*size))
        img.save(buf, "PNG")
        return buf.getvalue()


@pytest.mark.parametrize("provider", ["gpt-image", "nanobanana"])
def test_photos_request_native_size_and_use_the_scene_without_bars(tmp_path, provider):
    seen = {}

    def reply(**kwargs):
        prompt = kwargs.get("prompt") or kwargs["contents"]
        seen["photo" if "one continuous photograph" in prompt else "chart"] = kwargs
        if "size" in kwargs:
            return SimpleNamespace(data=[SimpleNamespace(b64_json=base64.b64encode(sample_png()))])
        return SimpleNamespace(parts=[SimpleNamespace(inline_data=SimpleNamespace(data=sample_png(), mime_type="image/png"))])

    gen = generator.ParallelImageGenerator(provider, initialize_ai=False)
    gen.openai_client = SimpleNamespace(images=SimpleNamespace(generate=reply))
    gen.gemini_client = SimpleNamespace(models=SimpleNamespace(generate_content=reply))
    results = asyncio.run(gen.generate_all([{"index": 1, "type": "realphoto", "no_text": True},
                                           {"index": 2, "type": "chart"}], tmp_path))
    assert all(row["success"] for row in results), results
    assert results[0]["photo_frame"] == "full" and "photo_frame" not in results[1]
    assert not photo_frame.legacy_photos({"items": results})
    if provider == "gpt-image":
        assert seen["photo"]["size"] == "1536x864"
        assert seen["chart"]["size"] == "1536x1024"
        assert {seen[k]["background"] for k in ("photo", "chart")} == {"opaque"}  # 透明で返ると黒い背景になる
    else:
        assert seen["photo"]["config"].image_config.aspect_ratio == "16:9"
        assert seen["chart"]["config"].image_config is None
    prompt = seen["photo"].get("prompt") or seen["photo"]["contents"]
    assert "10% padding" not in prompt and "TELOP MODE" in prompt
    with Image.open(tmp_path / "diagram_001.png") as im:
        assert im.size == (96, 54) and im.getcolors() == [(96 * 54, (255, 0, 0))]
    with Image.open(tmp_path / "diagram_002.png") as im:
        assert im.size == (114, 64)


def test_size_rejection_retries_in_same_slot_and_crops_url_response(tmp_path, monkeypatch):
    sizes = []

    def generate(**args):
        sizes.append(args["size"])
        if len(sizes) == 1:
            raise ValueError("unsupported size")
        return SimpleNamespace(data=[SimpleNamespace(url="https://example.invalid")])

    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: BytesIO(sample_png()))
    gen = generator.ParallelImageGenerator("gpt-image", initialize_ai=False)
    gen.openai_client = SimpleNamespace(images=SimpleNamespace(generate=generate))
    path = tmp_path / "photo.png"
    assert gen._dispatch_sync_generate("photo", path, full_photo=True) == (True, "")
    assert sizes == ["1536x864", "1536x1024"]
    with Image.open(path) as im:
        assert im.size == (96, 54)


@pytest.mark.parametrize("size", [(1536, 864), (1920, 1080), (1024, 1024), (2400, 900), (1376, 768)])
def test_exact_16_9_without_stretch_or_padding(tmp_path, size):
    out = tmp_path / "result.png"
    generator._save_as_16_9(sample_png(size), out, True)
    with Image.open(out) as im:
        assert im.width * 9 == im.height * 16
        assert photo_mark.present(im)  # 右上の「イメージ」。その外は、元の場面だけが端まで続く
        im.paste("red", photo_mark.place(im.size))
        assert im.getcolors() == [(im.width * im.height, (255, 0, 0))]
        if size[0] * 9 == size[1] * 16:
            assert im.size == size


def test_legacy_view_single_and_both_zips_match_without_replacing_originals(client, tmp_path):
    job = tmp_path / "old-job"
    folder = job / "images"
    folder.mkdir(parents=True)
    photo, art, edit = "diagram_005_a.png", "diagram_005_b.png", "diagram_005_a__e1.png"
    with Image.new("RGB", (1820, 1024), "#d6dbe0") as im:
        im.paste("white", (142, 0, 1678, 1024))
        im.paste("red", (142, 80, 1678, 944))
        im.save(folder / photo, compress_level=0)
    original = (folder / photo).read_bytes()
    for name in (art, edit):
        (folder / name).write_bytes(original)
    save_json(job / "manifest.json", {"items": [
        {"index": 1, "filename": photo, "type": "realphoto"},
        {"index": 2, "filename": art, "type": "diagram"}]})
    save_json(job / "adoption.json", {"adopted": {photo: {"group": 1}}})
    before = {p: p.read_bytes() for p in job.rglob("*") if p.is_file()}
    assert 'href="?photo=full"' in client.get("/progress/old-job").get_data(as_text=True)
    assert "元の表示に戻す" in client.get("/progress/old-job?photo=full").get_data(as_text=True)
    url = "/results/old-job/images/"
    assert client.get(url + photo).data == original
    for name in (art, edit):
        assert client.get(url + name + "?photo=full").data == original
    result = client.get(url + photo + "?photo=full").data
    preview = client.get(url + photo + "?photo=full&preview=card")
    assert preview.mimetype == "image/webp"
    with Image.open(BytesIO(preview.data)) as shown:
        assert shown.size == (640, 360)
        assert shown.getpixel((0, 0))[0] > 245
    assert client.get(url + photo + "?preview=card").data != preview.data
    with Image.open(BytesIO(result)) as im:
        assert im.size == (1536, 864) and im.getcolors() == [(1536 * 864, (255, 0, 0))]
    for suffix, data in [("", original), ("?photo=full", result)]:
        with client.get("/download/old-job" + suffix) as response, ZipFile(BytesIO(response.data)) as z:
            assert z.read("images/" + photo) == data
            assert z.read("images/" + art) == z.read("images/" + edit) == original
        with client.get("/download-adopted/old-job" + suffix) as response, ZipFile(BytesIO(response.data)) as z:
            assert [z.read(name) for name in z.namelist() if name.endswith(".png")] == [data]
    assert all(p.read_bytes() == data for p, data in before.items())
    with Image.open(folder / photo) as im:
        im.putpixel((1819, 123), (0, 1, 2))
        im.save(folder / photo)
    assert client.get(url + photo + "?photo=full").data == (folder / photo).read_bytes()
