"""最初に描いた絵を、そのまま採用できた割合（first_use）。作り物の記録だけで確かめる。"""
import json
from datetime import datetime, timedelta, timezone

import pytest

import app as appmod
import first_use
import image_edit
import production_history
import utils

# 2027-01-01 に手で数えた、手直しのある29回。（そのまま, 採用した枚数）
BY_HAND = [(0, 1), (0, 6), (2, 9), (4, 20), (3, 12), (8, 24), (1, 11), (11, 37), (14, 57), (1, 1), (13, 67), (34, 89), (1, 2), (22, 62),
           (29, 73), (11, 46), (12, 40), (15, 44), (22, 54), (0, 2), (3, 3), (18, 47), (8, 32), (12, 40), (2, 3), (0, 0), (0, 0), (0, 0), (0, 0)]


@pytest.fixture
def studio(tmp_path, monkeypatch):
    monkeypatch.setattr(appmod, "OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(appmod, "APP_PASSWORD", "test-password")
    monkeypatch.setattr(appmod, "_jobs", {})
    appmod.OUTPUT_DIR.mkdir()
    client = appmod.app.test_client()
    with client.session_transaction() as session:
        session["authenticated"] = True
    return client


def job(name, same=0, fixed=0, edits=1, title=""):
    """採用まで終わった回。手直しでできた版は、名前の終わりが __e1 などになる。"""
    d = appmod.OUTPUT_DIR / name
    d.mkdir()
    names = [f"diagram_{n:03}.png" for n in range(same)] + [f"diagram_{n:03}_b__e{n % 3 + 1}.png" for n in range(fixed)]
    utils.save_json(d / "job.json", {"status": "completed", "title": title or name + "の回"})
    utils.save_json(d / image_edit.ADOPTION_NAME, {"version": 1, "adopted": {n: {"group": i} for i, n in enumerate(names)}})
    utils.save_json(d / image_edit.EDITS_NAME, {"version": 1, "edits": [{"id": str(i), "status": "ok"} for i in range(edits)]})
    return d


def retire(d, year, month, day):
    marker = production_history.marker(d)
    marker.parent.mkdir(exist_ok=True)
    marker.write_text(json.dumps({"state": "done", "at": int(datetime(year, month, day, tzinfo=timezone.utc).timestamp())}), encoding="utf-8")


def page(client):
    return client.get("/materials/diagram/history").get_data(as_text=True)


def test_the_total_is_the_same_as_the_hand_count(studio):
    for i, (same, chosen) in enumerate(BY_HAND):
        job(f"202612{i % 20 + 1:02}_0{i // 20}0000_aaaa{i:02}", same, chosen - same)
    job("20261130_112727_bbbbbb", same=8, edits=0, title="直しの無い回")
    html = page(studio)
    assert "改善前 <b>31%</b>" in html and "手直しをした29回" in html and "採用782枚のうち246枚がそのまま" in html
    assert html.count("のうち") == 1 + sum(chosen >= first_use.SHOWN for _, chosen in BY_HAND) + 1
    assert "手直しが1回も無い回なので、合計に入れていません" in html and "改善後" not in html
    assert "採用8枚のうち8枚がそのまま" in html  # 数は見せるが、合計には入れない


def test_edited_pictures_are_told_apart_by_their_names(studio):
    d = job("20261201_010000_aaaaaa")
    utils.save_json(d / image_edit.ADOPTION_NAME, {"adopted": {
        "diagram_001.png": {}, "diagram_002_b.png": {}, "diagram_001__e1.png": {}, "diagram_002_b__e12.png": {}, "diagram_003_icon.png": {}}})
    assert first_use.count(d) == {"chosen": 5, "same": 3, "why": ""}


def test_jobs_made_after_the_change_are_shown_above_the_line(studio):
    job("20261220_010000_aaaaaa", same=1, fixed=3, title="前の回")
    after = job("20270105_010000_bbbbbb", same=6, fixed=2, title="後の回")
    html = page(studio)
    assert "改善前 <b>25%</b>" in html and "改善後 まだ8枚だけ" in html  # 少ないうちは、割合で比べない
    job("20270106_010000_cccccc", same=9, fixed=3)
    html = page(studio)
    assert "改善後 <b>75%</b>" in html and after.name in html
    table = html[html.index('id="first-use"'):html.index("</table>")]
    assert table.index("後の回") < table.index("改善前の合計") and "前の回</a>" not in table  # 採用4枚の回は合計にだけ入れる


@pytest.mark.parametrize("seconds, counted", [(40, True), (2, False)])
def test_a_new_job_without_any_edit_counts_unless_it_was_picked_in_a_hurry(studio, seconds, counted):
    """直さずに全部使えた回は、直した作り方がいちばん効いた回。続けて押しただけの回とは分ける。"""
    d = job("20270105_010000_bbbbbb", edits=0)
    start = datetime(2027, 1, 6, 9, 0, 0)
    utils.save_json(d / image_edit.ADOPTION_NAME, {"adopted": {
        f"diagram_{n:03}.png": {"at": (start + timedelta(seconds=n * seconds)).isoformat(timespec="seconds")} for n in range(20)}})
    html = page(studio)
    assert ("改善後 <b>100%</b>" in html) is counted
    assert ("数秒おきに続けて採用した回なので、合計に入れていません" in html) is not counted
    assert "採用20枚のうち20枚がそのまま" in html


def test_published_jobs_stay_in_the_total_but_not_in_the_list(studio, monkeypatch):
    job("20261201_010000_aaaaaa", same=3, fixed=7)
    after, before = job("20261202_010000_bbbbbb", same=1, fixed=9, title="1月に片付けた回"), job("20261101_010000_cccccc", same=9, fixed=1)
    retire(after, 2027, 1, 20)
    retire(before, 2026, 12, 20)  # 手で数えた時には、もう一覧に無かった
    html = page(studio)
    assert "採用20枚のうち4枚がそのまま" in html and "手直しをした2回" in html
    assert 'href="/production-history/' + after.name + '">1月に片付けた回' in html and before.name not in html
    assert html.count("data-history-job") == 1
    def confused(*args):
        raise production_history.Hold("unconfirmed")
    monkeypatch.setattr(production_history, "read", confused)  # 片付けの記録が読めなくても、一覧は開く
    assert "手直しをした1回" in page(studio)


def test_only_the_history_page_counts_and_unchanged_jobs_are_not_read_again(studio, monkeypatch):
    d = job("20261201_010000_aaaaaa", same=5, fixed=5)
    read, load = [], image_edit.load_edits
    monkeypatch.setattr(image_edit, "load_edits", lambda folder: (read.append(folder.name), load(folder))[1])
    for url in ("/", "/materials/diagram"):
        assert 'class="first-use"' not in studio.get(url).get_data(as_text=True)
    assert not read
    assert "採用10枚のうち5枚がそのまま" in page(studio) and "採用10枚のうち5枚がそのまま" in page(studio)
    assert read == [d.name]
    utils.save_json(d / image_edit.ADOPTION_NAME, {"adopted": {f"diagram_{n:03}.png": {} for n in range(6)}})
    assert "採用6枚のうち6枚がそのまま" in page(studio) and read == [d.name] * 2


def test_unreadable_records_do_not_close_the_page(studio):
    d = job("20261201_010000_aaaaaa", same=5, fixed=5)
    good = (d / image_edit.ADOPTION_NAME).read_bytes()
    for broken in (b"{", b"[]", b'{"adopted": []}'):
        (d / image_edit.ADOPTION_NAME).write_bytes(broken)
        assert studio.get("/materials/diagram/history").status_code == 200 and 'class="first-use"' not in page(studio)
    (d / image_edit.ADOPTION_NAME).write_bytes(good)
    assert "採用10枚のうち5枚がそのまま" in page(studio)
