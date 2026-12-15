"""実写風の16:9。旧形式の左右の帯は、希望した表示・書き出しの時だけ取り除く。"""

from contextlib import closing
from io import BytesIO
import re

from image_resources import limited_image_task
from safe_images import open_image


def frame_box(width, height):
    """縦横を引き伸ばさず、原寸で取れる最大の16:9を中央から取る。"""
    unit = min(width // 16, height // 9)
    if not unit:
        raise ValueError("実写風の画像が小さすぎます")
    w, h = 16 * unit, 9 * unit
    x, y = (width - w) // 2, (height - h) // 2
    return x, y, x + w, y + h


def legacy_photos(manifest):
    """実写風の元候補だけ。手直し版、種類不明、すでに全面生成した候補は除く。"""
    if not isinstance(manifest, dict) or not isinstance(manifest.get("items"), list):
        return set()
    return {row["filename"] for row in manifest["items"]
            if isinstance(row, dict) and row.get("type") == "realphoto"
            and row.get("render") != "map" and not row.get("photo_frame")
            and isinstance(row.get("filename"), str)
            and re.fullmatch(r"diagram_\d+(?:_[a-z])?\.png", row["filename"])}


@limited_image_task
def legacy_png(path):
    """旧生成器の1536×1024＋両側142pxと一致する時だけ、帯なしのPNGを返す。"""
    try:
        return _strip_bands(path)
    except (OSError, ValueError, SyntaxError):
        # 読み取れない候補が混じっても、他の画像のZIPを妨げない。
        return None


def _strip_bands(path):
    with closing(open_image(path)) as image:
        photo = legacy_crop(image)
        if photo is None:
            return None
        with closing(photo), BytesIO() as data:
            photo.save(data, "PNG", compress_level=1)
            return data.getvalue()


def legacy_crop(image):
    """一覧と原寸で同じ帯を判定する。戻り値の画像は呼び出し元で閉じる。"""
    if image.format != "PNG" or image.mode != "RGB" or image.size != (1820, 1024):
        return None
    color = image.getpixel((0, 0))
    for x in (0, 1678):
        with closing(image.crop((x, 0, x + 142, 1024))) as band:
            if band.getcolors(maxcolors=1) != [(142 * 1024, color)]:
                return None
    # 一様な背景や、幅が違う帯を誤って切らない。
    for x in (142, 1677):
        with closing(image.crop((x, 0, x + 1, 1024))) as edge:
            if edge.getcolors(maxcolors=1) is not None:
                return None
    return image.crop((142, 80, 1678, 944))


def write_image(archive, path, name, photos):
    data = legacy_png(path) if path.name in photos else None
    if data is None:
        archive.write(path, name)
    else:
        archive.writestr(name, data)
