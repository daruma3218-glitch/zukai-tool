"""AI の実写風の右上に入れる「イメージ」の印。どのチャンネルでも必ず入れる（2026-12-25）。

本物の写真・報道の写真と取り違えられないための物なので、設定で外せるようにしない。

印の形と濃さは絵の大きさだけで決まるので、印の下の元の絵は計算で戻せる。絵を直す時・左右を反転する時は、
unmarked で印を外した絵から作り、最後に stamp で入れ直す。印の付いた絵をそのまま直していた時は、
印が二重になったり、裏返しになって左に残ったりした。

素材スタジオと図解スタジオに同じファイルを置く。片方だけを直さない（素材スタジオの tests/test_photo_mark.py が見比べる）。
"""
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFont

TEXT = "イメージ"
FONT = Path(__file__).resolve().parent / "assets" / "fonts" / "NotoSansJP-Bold.ttf"
PLATE, INK = (0, 0, 0, 130), (255, 255, 255, 230)  # 板と字の、色と濃さ
SAME = 0.97  # 板と字の画素のうち、この割合が印の明るさなら「入っている」とみる


@lru_cache(maxsize=4)
def _label(width, height):
    """その大きさの絵に入れる印。戻り値は (重ねる絵, 置く範囲)。印が入りきらない小さな絵では None。"""
    size = max(22, height // 30)
    pad, margin = max(8, size // 3), max(10, height // 60)
    font = ImageFont.truetype(str(FONT), size)
    with Image.new("RGBA", (1, 1)) as blank:
        left, top, right, bottom = map(round, ImageDraw.Draw(blank).textbbox((0, 0), TEXT, font=font))
    w, h = right - left + 2 * pad + 1, bottom - top + 2 * pad + 1
    x = width - margin - w + 1
    if x < 0 or margin + h > height:
        return None
    label = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(label)
    draw.rounded_rectangle([0, 0, w - 1, h - 1], radius=pad, fill=PLATE)
    draw.text((pad - left, pad - top), TEXT, font=font, fill=INK)
    return label, (x, margin, x + w, margin + h)


def place(size):
    """印を置く範囲（左・上・右・下）。小さな絵では None。"""
    found = _label(*size)
    return found and found[1]


def present(image):
    """印が入っている絵か。印の範囲で、板の所が暗く、字の所が白いことを画素ごとに見る。"""
    found = _label(*image.size)
    if not found:
        return False
    label, box = found
    strength = label.getchannel("A")
    with image.crop(box) as part, part.convert("RGB") as here:
        r, g, b = here.split()
    darkest = ImageChops.darker(ImageChops.darker(r, g), b)
    lightest = ImageChops.lighter(ImageChops.lighter(r, g), b)
    plate = lightest.histogram(strength.point(lambda a: 255 * (a == PLATE[3])))
    ink = darkest.histogram(strength.point(lambda a: 255 * (a == INK[3])))
    return sum(plate[:255 - PLATE[3] + 2]) >= SAME * sum(plate) and sum(ink[INK[3] - 1:]) >= SAME * sum(ink)


def stamp(image):
    """印を入れた絵（RGB）を、新しく作って返す。すでに入っていれば、重ねない。"""
    marked = image.convert("RGB")
    found = _label(*marked.size)
    if found and not present(marked):
        label, box = found
        with marked.crop(box) as part, part.convert("RGBA") as under, Image.alpha_composite(under, label) as done:
            marked.paste(done.convert("RGB"), box)
    return marked


@contextmanager
def unmarked(image):
    """印を外した絵を渡す。印の無い絵は、そのまま渡す（写しを作らない）。"""
    if not present(image):
        yield image
        return
    label, box = _label(*image.size)
    with image.convert("RGB") as plain:
        with plain.crop(box) as part, Image.frombytes("RGB", part.size, _beneath(part, label)) as under:
            plain.paste(under, box)
        yield plain


def _beneath(part, label):
    """印の下にあった色。

    板の下は ±1、字の下は ±5 の誤差で分かる。字の下は、その幅の中で、左右の板の下の色からなめらかに続く値にする。
    """
    now, over, width = part.tobytes(), label.tobytes(), part.width
    out = bytearray()
    for start in range(0, len(over), width * 4):
        marks = [over[i:i + 4] for i in range(start, start + width * 4, 4)]
        row = now[start // 4 * 3:(start // 4 + width) * 3]
        through = [1 - mark[3] / 255 for mark in marks]  # 元の絵が透けて見える割合
        sure = [x for x, mark in enumerate(marks) if not mark[0]]  # 字の無い所
        for x, mark in enumerate(marks):
            left = max((s for s in sure if s <= x), default=sure[0])
            right = min((s for s in sure if s >= x), default=sure[-1])
            for c in range(3):
                value = (row[x * 3 + c] - mark[c] * mark[3] / 255) / through[x]
                if left != right:
                    ends = row[left * 3 + c] / through[left], row[right * 3 + c] / through[right]
                    smooth, slack = ends[0] + (ends[1] - ends[0]) * (x - left) / (right - left), 0.5 / through[x]
                    value = min(max(smooth, value - slack), value + slack)
                out.append(min(255, max(0, round(value))))
    return bytes(out)
