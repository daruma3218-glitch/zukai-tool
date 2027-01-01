"""最初に描いた絵を、そのまま採用できた割合（2027-01-01 社長：直した作り方の効き目を、回ごとに見えるようにする）。

数えるだけで、絵は作らず、AI も呼ばない。読むのは、採用の記録（adoption.json）と手直しの記録（edits.json）だけ。
- 採用した画像のうち、手直しでできた版（名前の終わりが __e1 など）でないものを、そのまま使えた絵と数える。
- 手で数えた29回に合わせて、直す前の回は、手直しが1回でもある回だけを合計に入れる。直した後の回は、手直しが要らなかった回こそ
  数えたいので、数秒おきに続けて採用しただけの回を除いて、全部入れる。
- 12/26 から、ロシアの新しい図解は素材スタジオで作る。これから作る回の数は、素材スタジオの制作履歴に出る（あちらの first_use.py）。
"""
from datetime import datetime, timedelta, timezone

import image_edit
import production_history

JST = timezone(timedelta(hours=9))
SINCE = "20270101"  # この日から後に作り始めた回が、作り方を直した後（回の番号の頭の日付）
COUNTED_AT = datetime(2027, 1, 1, tzinfo=JST).timestamp()  # 直す前の29回を、手で数えた日
SHOWN = 5  # 採用がこれより少ない回は、合計にだけ入れて、表には出さない
ENOUGH = 20  # 直した後の採用がこれより少ないうちは、割合で比べない
HURRY = 5  # 秒。この間隔より短く続けて押した採用は、見比べずに選んだとみる

_SEEN: dict = {}  # フォルダー → (記録の印, 数)。記録が変わった回だけ数え直す


def _stamp(path):
    try:
        found = path.stat()
    except OSError:
        return None
    return found.st_ino, found.st_size, found.st_mtime_ns


def kept(folder) -> bool:
    """公開後に画像を片付けた回を、数に残すか。

    比べる元の数が後から変わらないように残す。ただし、手で数えた時にもう片付いていた回は、その数に入っていないので除く。
    """
    try:
        return production_history.read(production_history.marker(folder), {}).get("at", 0) >= COUNTED_AT
    except (OSError, ValueError, AttributeError, TypeError):
        return False


def _hurried(adopted) -> bool:
    """採用した画像のほとんどが、数秒おきに続けて押しただけか。"""
    times = []
    for entry in adopted.values():
        try:
            times.append(datetime.fromisoformat(entry["at"]).timestamp())
        except (KeyError, TypeError, ValueError):
            continue
    near = sum(any(i != j and abs(at - other) <= HURRY for j, other in enumerate(times)) for i, at in enumerate(times))
    return bool(times) and near >= len(adopted) * .9


def _why_not(folder, adopted, edits) -> str:
    """合計に入れない回の理由。入れる回は空。"""
    if edits:
        return ""
    if folder.name[:8] < SINCE:
        return "手直しが1回も無い回"
    return "数秒おきに続けて採用した回" if _hurried(adopted) else ""


def count(folder) -> dict:
    """1つの回の、採用した枚数・そのまま使えた枚数・合計に入れない理由。"""
    stamps = tuple(_stamp(folder / name) for name in (image_edit.ADOPTION_NAME, image_edit.EDITS_NAME))
    known = _SEEN.get(str(folder))
    if known and known[0] == stamps:
        return known[1]
    adopted, edits = image_edit.load_adoption(folder), image_edit.load_edits(folder)
    found = {"chosen": len(adopted), "same": sum(not image_edit.is_edit_file(name) for name in adopted),
             "why": _why_not(folder, adopted, edits)}
    if all(stamp is None or read for stamp, read in zip(stamps, (adopted, edits))):  # 読めなかったかもしれない記録は、覚えない
        if len(_SEEN) >= 500:
            _SEEN.clear()
        _SEEN[str(folder)] = stamps, found
    return found


def _sum(jobs):
    jobs = [job for job in jobs if not job["why"]]
    same, chosen = sum(job["same"] for job in jobs), sum(job["chosen"] for job in jobs)
    return {"jobs": len(jobs), "same": same, "chosen": chosen, "percent": percent(same, chosen)}


def percent(same, chosen):
    return int(same * 100 / chosen + .5) if chosen else None


def _day(job_id):
    """回の番号（サーバーの時刻）から、作り始めた日（日本時間）。"""
    try:
        return datetime.strptime(job_id[:15], "%Y%m%d_%H%M%S").astimezone(JST).strftime("%Y/%m/%d")
    except ValueError:
        return ""


def table(jobs):
    """過去の図解の一覧に出す表。jobs は {id, title, href, chosen, same, why}。数えられる回が無ければ None。"""
    rows = [dict(job, percent=percent(job["same"], job["chosen"]), day=_day(job["id"]))
            for job in sorted(jobs, key=lambda job: job["id"], reverse=True) if job["chosen"] >= SHOWN]
    before = _sum(job for job in jobs if job["id"][:8] < SINCE)
    if not before["chosen"] and not rows:
        return None
    return {"before": before, "after": _sum(job for job in jobs if job["id"][:8] >= SINCE), "shown": SHOWN, "enough": ENOUGH,
            "new": [row for row in rows if row["id"][:8] >= SINCE], "old": [row for row in rows if row["id"][:8] < SINCE]}
