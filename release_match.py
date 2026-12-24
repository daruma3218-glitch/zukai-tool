"""公開した動画とスタジオの制作を照らし、大きなファイルを片付けてよい時期かを決める、共通の部品。

素材スタジオとナレーションスタジオに同じ物を置く（原本は管理者のPCの render-backup/release_match.py。
直す時は原本を直して写す）。通信・保存・削除はここではしない。

流れ：
1. 管理者のPCが、公開中だと確かめた動画の一覧に、字幕から作った印（marks）を付け、署名して送る。
2. スタジオは署名を確かめ、自分の原稿と照らす。原稿の半分以上が、その動画で話されていれば同じ回とみなす。
3. 公開からも、最後の手直しからも30日たった制作だけを「片付けてよい（due）」とする。

題名や番号では照らさない。同じ回の制作がいくつあっても、結び付けの記録が無い古い制作でも、同じように見分けられる。
実測（公開動画43本と原稿500本・120字以上）では、同じ回の重なりは0.45〜1.0、違う回は0.3以下だった。
"""
from array import array
import base64
import hashlib
import json
import re
import sys
import time
import unicodedata
import zlib

PUBLIC = "54ca42f8965c06ba4563f54f33ac2cbc389324e5c3326b324aedf1b58a669cdc"
PURPOSE = "release-cleanup-v1"
PATH = "/_ops/release-cleanup"
HEADER = "X-Release-Proof"
DAY = 86400
WAIT_DAYS = 30
FRESH = 3600             # 署名してから受け付ける秒数
SKEW = 300               # 時計のずれを許す秒数
MAX_BODY = 12_000_000
BUDGET = 25              # 1回の依頼で調べる秒数。続きは after で受け取る
RUN = 5                  # 何文字ずつの並びで照らすか
ONE_IN = 4               # 並びのうち、4つに1つだけを見る（同じ並びは、動画と原稿のどちらでも同じに選ばれる）
ENOUGH = 120             # これより短い原稿は、たまたま似ることがあるので見分けない
SAME = 0.5               # 原稿の並びがこの割合以上話されていれば、同じ回
VIDEO = re.compile(r"[A-Za-z0-9_-]{11}")


class Refused(ValueError):
    """依頼を受け付けない・片付けを見送る理由。"""


def check(ok, reason):
    if not ok:
        raise Refused(reason)


def plain(text):
    return re.sub(r"[\W_]", "", unicodedata.normalize("NFKC", text).casefold())


def marks(text):
    """文章の印。text は plain を通した物。"""
    found = set()
    for at in range(len(text) - RUN + 1):
        mark = zlib.crc32(text[at:at + RUN].encode())
        if mark % ONE_IN == 0:
            found.add(mark)
    return found


def pack(values):
    data = array("I", sorted(values))
    if sys.byteorder == "big":
        data.byteswap()
    return base64.b64encode(data.tobytes()).decode()


def unpack(text):
    data = array("I")
    data.frombytes(base64.b64decode(text, validate=True))
    if sys.byteorder == "big":
        data.byteswap()
    return data


def seal(order, studio, now):
    """依頼を送る形にする。戻り値は (署名する内容, 本文)。署名は、鍵を持つ管理者のPCが付ける。"""
    body = json.dumps(order, ensure_ascii=False, separators=(",", ":")).encode()
    check(len(body) <= MAX_BODY, "size")
    return dict(purpose=PURPOSE, studio=studio, checked=int(now), size=len(body),
                sha=hashlib.sha256(body).hexdigest()), body


def receive(proof, read, studio, now=None):
    """署名を確かめてから本文を読み、依頼を返す。署名が合わない相手の本文は、読みもしない。"""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    now = time.time() if now is None else now
    check(isinstance(proof, str) and len(proof) <= 1000, "proof")
    data = base64.b64decode(proof, validate=True)
    Ed25519PublicKey.from_public_bytes(bytes.fromhex(PUBLIC)).verify(data[:64], data[64:])
    seen = json.loads(data[64:])
    check(seen["purpose"] == PURPOSE and seen["studio"] == studio, "purpose")
    check(type(seen["checked"]) is int and -SKEW <= now - seen["checked"] < FRESH, "stale")
    check(type(seen["size"]) is int and 0 < seen["size"] <= MAX_BODY, "size")
    body = bytearray()
    while len(body) < seen["size"] and (part := read(min(seen["size"] - len(body), 1 << 20))):
        body += part
    check(hashlib.sha256(body).hexdigest() == seen["sha"], "body")
    order = json.loads(bytes(body))
    check(order["mode"] in ("look", "clean") and isinstance(order.get("after", ""), str)
          and type(order.get("note", False)) is bool, "form")
    jobs = order.get("jobs", {})
    check(isinstance(jobs, dict) and all(isinstance(video, str) and VIDEO.fullmatch(video) for video in jobs.values())
          and (order["mode"] == "look" or jobs), "form")
    videos = order["videos"]
    check(0 < len(videos) <= 1000 and len({v["id"] for v in videos}) == len(videos), "videos")
    for video in videos:
        check(VIDEO.fullmatch(video["id"]) and re.fullmatch("[a-z]{2,20}", video["channel"])
              and type(video["published"]) is int and 0 < video["published"] <= seen["checked"], "videos")
    return dict(mode=order["mode"], after=order.get("after", ""), note=order.get("note", False), jobs=jobs,
                videos=Videos(videos), checked=seen["checked"])


class Videos:
    """公開した動画と、その字幕の印。"""

    def __init__(self, rows):
        self.rows = [({key: row[key] for key in ("id", "channel", "published")}, unpack(row["marks"])) for row in rows]

    def shares(self, text):
        """それぞれの動画で、原稿のどれだけが話されているか。多い順の [(割合, 動画)]。"""
        own = marks(text)
        found = [(len(own.intersection(spoken)) / len(own), video) for video, spoken in self.rows] if own else []
        return sorted(found, key=lambda pair: -pair[0])


def judge(videos, text, created, touched, now):
    """1つの制作をどう扱うか。state が due の時だけ片付けてよい。

    short 原稿が短くて見分けられない／no_video 公開した動画に無い／made_after 公開した後に作った／
    waiting 30日たっていない／due 片付けてよい
    """
    text = plain(text)
    row = {"chars": len(text)}
    if len(text) < ENOUGH:
        return dict(row, state="short")
    shares = videos.shares(text)
    if shares:
        row.update(overlap=round(shares[0][0], 3), nearest=shares[0][1]["id"])
        if len(shares) > 1:
            row["second"] = round(shares[1][0], 3)
    same = [video for share, video in shares if share >= SAME]
    if not same:
        return dict(row, state="no_video")
    row["same"] = sorted(video["id"] for video in same)
    aired = [video for video in same if video["published"] >= created]
    if not aired:
        return dict(row, state="made_after")
    first = min(aired, key=lambda video: video["published"])
    # 総集編などで後からもう一度公開されていれば、その公開からも30日待つ
    due = max(int(touched), *(video["published"] for video in same)) + WAIT_DAYS * DAY
    row.update(video=first["id"], channel=first["channel"], published=first["published"], due=due)
    return dict(row, state="due" if due <= now else "waiting")


def walk(ids, look, *, after="", budget=BUDGET, clock=time.monotonic):
    """番号の順に調べ、時間が来たら途中で返す。戻り値は (結果, 続きの目印)。1件が読めなくても、ほかは調べる。"""
    rows, started = [], clock()
    for job in sorted(ids):
        if job <= after:
            continue
        if rows and clock() - started > budget:
            return rows, rows[-1]["job"]
        try:
            row = look(job)
        except Exception as exc:  # noqa: BLE001
            row = {"state": "held", "why": reason(exc)}
        rows.append({"job": job, **row})
    return rows, None


def reason(exc):
    """見送った理由。決めた言葉ならそのまま、そうでなければ種類だけ（文章や場所は返さない）。"""
    text = str(exc)
    return text if isinstance(exc, ValueError) and re.fullmatch("[a-z_]{2,40}", text) else type(exc).__name__
