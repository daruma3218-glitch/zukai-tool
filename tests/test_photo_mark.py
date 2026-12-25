"""実写風の「イメージ」の印。作り方・直し方がどれでも、正しい向きで1つだけ入る。画像AIは呼ばない。"""
import base64
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
import sys
from types import SimpleNamespace

from PIL import Image, ImageChops, ImageOps
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import generator
import image_edit
from image_resources import SaveFailed
import photo_mark
import utils

SIZE = (1536, 864)


def scene(size=SIZE):
    """明るさの変わる絵。左右で違うので、反転したかどうかも分かる。"""
    ramp = Image.linear_gradient("L").resize(size)
    side = Image.linear_gradient("L").rotate(90).resize(size)
    return Image.merge("RGB", (ramp, side, ImageChops.invert(ramp)))


def png(image):
    with BytesIO() as buffer:
        image.save(buffer, "PNG")
        return buffer.getvalue()


def off(one, other):
    """2枚の絵の、いちばん大きな色の差。"""
    return max(high for _, high in ImageChops.difference(one, other).getextrema())


def job(tmp_path, kind, image):
    """1枚だけの回。kind は、保存してある設計の種類。"""
    root = tmp_path / "20261225_120000"
    (root / "images").mkdir(parents=True)
    (root / "images" / "diagram_001.png").write_bytes(png(image))
    utils.save_json(root / "prompts.json", {"items": [{"index": 1, "type": kind, "excerpt": "抜粋", "prompt": "p"}]})
    return root


def edited(root, source="diagram_001.png", action="flip", **options):
    entry = image_edit.request_edit(root, source, action, run_async=False, **options)
    assert entry["status"] == "ok", entry
    with Image.open(root / "images" / entry["output"]) as image:
        return image.convert("RGB"), entry


def right_way_once(image):
    return photo_mark.present(image) and not photo_mark.present(ImageOps.mirror(image))


@pytest.mark.parametrize("size", [(1536, 864), (1820, 1024), (2048, 1152), (3840, 2160), (640, 360)])
def test_the_mark_goes_on_once_and_comes_off(size):
    plain = scene(size)
    marked = photo_mark.stamp(plain)
    assert photo_mark.present(marked) and not photo_mark.present(plain)
    assert ImageChops.difference(marked, plain).getbbox()[1] >= photo_mark.place(size)[1]
    assert off(photo_mark.stamp(marked), marked) == 0  # 2回押しても重ならない
    with photo_mark.unmarked(marked) as back:
        assert off(back, plain) <= 5 and not photo_mark.present(back)
    with photo_mark.unmarked(plain) as same:
        assert same is plain


def test_a_picture_too_small_for_the_mark_is_left_alone():
    plain = scene((96, 54))
    assert photo_mark.place(plain.size) is None and off(photo_mark.stamp(plain), plain) == 0


@pytest.mark.parametrize("size", [(1536, 864), (1536, 1024), (1024, 1024)])
def test_new_photos_are_marked_and_other_types_are_not(tmp_path, size):
    for full_photo in (True, False):
        out = tmp_path / f"{full_photo}.png"
        generator._save_as_16_9(png(scene(size)), out, full_photo)
        with Image.open(out) as image:
            assert photo_mark.present(image) is full_photo


def test_mirroring_keeps_the_mark_readable(tmp_path):
    root = job(tmp_path, "realphoto", photo_mark.stamp(scene()))
    image, first = edited(root)
    assert right_way_once(image)
    with photo_mark.unmarked(image) as plain:
        assert off(plain, ImageOps.mirror(scene())) <= 6  # 印の下だった所も、もとの色に近い
    again, _ = edited(root, first["output"])  # 反転した版を、もう一度反転する
    assert right_way_once(again) and off(again, photo_mark.stamp(scene())) <= 6


def test_mirroring_marks_older_photos_but_not_diagrams(tmp_path):
    assert right_way_once(edited(job(tmp_path / "old", "realphoto", scene()))[0])
    diagram, _ = edited(job(tmp_path / "chart", "diagram", scene()))
    assert off(diagram, ImageOps.mirror(scene())) == 0


@pytest.mark.parametrize("kind,action", [("realphoto", "remove_text"), ("realphoto", "instruct"), ("diagram", "instruct")])
def test_the_image_ai_never_sees_the_mark(tmp_path, monkeypatch, kind, action):
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-only")
    root, seen = job(tmp_path, kind, photo_mark.stamp(scene()) if kind == "realphoto" else scene()), []

    class Images:
        @property
        def with_streaming_response(self):
            return self

        @contextmanager
        def edit(self, **options):
            with Image.open(BytesIO(options["image"][1])) as sent:
                seen.append(sent.convert("RGB"))
            reply = SimpleNamespace(data=[SimpleNamespace(b64_json=base64.b64encode(png(seen[-1])).decode())])
            yield SimpleNamespace(parse=lambda: reply)

    image, _ = edited(root, action=action, instruction="空を夕方に" if action == "instruct" else "",
                      client_factory=lambda: SimpleNamespace(images=Images()))
    frame = seen[0].crop((0, 80, 1536, 944))  # 1536x1024 の中の、元の絵の範囲
    assert not photo_mark.present(frame) and off(frame, scene()) <= 6
    assert right_way_once(image) is (kind == "realphoto")
    assert photo_mark.present(image) is (kind == "realphoto")


def test_a_version_follows_the_type_it_was_remade_as(tmp_path):
    root = job(tmp_path, "diagram", scene())

    def drawn(source, target, output):
        utils.save_json(root / "edits.json", {"edits": [*image_edit.load_edits(root), {
            "id": output, "source": source, "output": output, "action": "retype", "target_type": target, "status": "ok"}]})
        (root / "images" / output).write_bytes(png(scene()))

    drawn("diagram_001.png", "realphoto", "diagram_001__e1.png")
    drawn("diagram_001.png", "illustration", "diagram_001__e2.png")
    photo, version = edited(root, "diagram_001__e1.png")
    assert right_way_once(photo) and image_edit.is_photo(root, version["output"])
    assert not photo_mark.present(edited(root, "diagram_001__e2.png")[0])
    assert not image_edit.is_photo(root, "diagram_001.png") and not image_edit.is_photo(root, "unknown.png")


def test_a_photo_without_its_mark_is_never_kept(tmp_path, monkeypatch):
    def broken(image):
        raise OSError("cannot open resource")

    monkeypatch.setattr(photo_mark, "stamp", broken)
    with pytest.raises(SaveFailed):  # 頼み直しても直らないので、画像代をくり返さない
        generator._save_as_16_9(png(scene()), tmp_path / "photo.png", True)
    assert not list(tmp_path.iterdir())
