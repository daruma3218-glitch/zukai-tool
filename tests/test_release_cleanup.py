"""公開から30日たった回の絵の片付け。偽の公開動画と試験用の案件で、消す物・残す物・見送る物を確かめる。"""
import base64
import io
import json
import os
from pathlib import Path
import shutil
import threading
import time
from types import SimpleNamespace
import zipfile

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest

import app
import deploy_guard
import image_edit
import migration_entry
import production_history as history
import release_cleanup
import release_match as rules
import retention

DAY = rules.DAY
VIDEO = "Abc-123_xYZ"
OTHER = "Zzz-999_aBC"


def chapter(n):
    """1本の動画の、n 番目の章の原稿。"""
    return "".join(f"第{n}章の{k}番目の話では、価格と供給の関係が{n * 100 + k * 37}年にどう変わったのかを、"
                   f"当時の記録と{k * 11 + n}枚の地図から順番に見ていきます。" for k in range(1, 12))


CHAPTERS = [chapter(n) for n in range(1, 5)]
SPOKEN = "".join(CHAPTERS).replace("順番に", "順に")  # 字幕は、原稿と少しだけ違う
KEY = Ed25519PrivateKey.generate()


def north():
    """同じ制作に入っている、まだ公開していない後編の原稿。"""
    return "".join(f"{40 + k}日目の冬、港を出た{k * 13 + 1}隻の船と、雪の線路を走る{k * 7 + 1}本の列車が、"
                   f"北の町へ石炭と小麦を届けました。" for k in range(1, 12))


def link(target, path):
    """フォルダーへのリンク。Windows では、管理者でなくても作れる形にする。"""
    try:
        os.symlink(target, path, target_is_directory=True)
    except OSError:
        import _winapi
        _winapi.CreateJunction(str(target), str(path))


def put(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def age(d, days):
    then = time.time() - days * DAY
    for path in d.rglob("*"):
        if path.is_file():
            os.utime(path, (then, then))


def make(root, days, text=CHAPTERS[0], seconds="000000"):
    """days 日前に作った、1章ぶんの図解。"""
    d = root / "output" / (time.strftime("%Y%m%d_", time.gmtime(time.time() - days * DAY)) + seconds)
    (d / "images").mkdir(parents=True)
    for name in ("diagram_001_a.png", "diagram_001_b.png", "diagram_001_a__e1.png"):
        (d / "images" / name).write_bytes(name.encode() * 900)
    (d / "manuscript.txt").write_text(text, encoding="utf-8")
    items = [dict(index=n, group=1, variant=v, filename=f"diagram_001_{v}.png", status="ok", prompt="地図を描く",
                  excerpt="価格の話") for n, v in ((1, "a"), (2, "b"))]
    put(d / "job.json", dict(status="completed", title="クリミアの回・第1章"))
    put(d / "request.json", dict(card="", user_instructions="落ち着いた色で", target_count=5))
    put(d / "manifest.json", dict(title="クリミアの回・第1章", items=items, succeeded=2))
    put(d / "images_progress.json", dict(items=items))
    put(d / "adoption.json", dict(version=1, adopted={"diagram_001_a__e1.png": dict(group=1, at="2026-10-01T00:00:00")}))
    put(d / "edits.json", dict(version=1, edits=[dict(id="1", source="diagram_001_a.png", output="diagram_001_a__e1.png",
                                                       action="instruct", instruction="矢印を太く", status="ok")]))
    put(d / "selection.json", dict(version=1, needs_revision={"diagram_001_b.png": dict(at="2026-10-01T00:00:00")}))
    age(d, days - 1)
    return d


@pytest.fixture()
def place(tmp_path, monkeypatch):
    (tmp_path / "output").mkdir()
    monkeypatch.setattr(rules, "PUBLIC", KEY.public_key().public_bytes_raw().hex())
    monkeypatch.setattr(app, "OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(app, "APP_PASSWORD", "")
    monkeypatch.setattr(retention, "start_scheduler", lambda *a: None)
    monkeypatch.setattr(app, "_active_jobs", set())  # ほかの試験が残した「作業中」の印を持ち込まない
    monkeypatch.setattr(image_edit, "_LIVE", set())
    wait = retention.wait_lock
    monkeypatch.setattr(retention, "wait_lock", lambda root: wait(root, .1))
    guard = deploy_guard.DeployGuard(app.app, tmp_path, "test-only", "a" * 40, "here",
                                     lambda: bool(app._active_jobs) or image_edit.running_edits() > 0)
    return tmp_path, release_cleanup.ReleaseCleanup(guard, app, lambda: False), app.app.test_client()


NOW = int(time.time())  # 何度頼んでも同じ公開日時になるように、1度だけ決める


def videos(spoken=None, **published):
    """{動画: 何日前に公開したか} を、字幕の印つきの一覧にする。"""
    text = {OTHER: "別の動画の字幕です。" * 60 + "森と湖の国の歩みを、三つの時代に分けてたどります。" * 20, **(spoken or {})}
    return [{"id": video, "channel": "russia", "published": NOW - int(days * DAY),
             "marks": rules.pack(rules.marks(rules.plain(text.get(video, SPOKEN))))} for video, days in published.items()]


def ask(entry, order, key=KEY, studio="zukai", age=0, tamper=False, method="POST"):
    proof, body = rules.seal(order, studio, time.time() - age)
    raw = json.dumps(proof).encode()
    stream, read, answer = io.BytesIO(body.replace(b"look", b"kool") if tamper else body), [], {}
    out = b"".join(entry({"REQUEST_METHOD": method, "PATH_INFO": rules.PATH,
                          "HTTP_X_RELEASE_PROOF": base64.b64encode(key.sign(raw) + raw).decode(),
                          "wsgi.input": SimpleNamespace(read=lambda size: read.append(size) or stream.read(size))},
                         lambda status, headers: answer.update(status=status)))
    return answer["status"][:3], json.loads(out), read


def look(entry, listed, **extra):
    status, data, _ = ask(entry, {"mode": "look", "videos": listed, **extra})
    assert status == "200" and data["next"] is None
    return {row["job"]: row for row in data["rows"]}


def clean(entry, listed, jobs):
    status, data, _ = ask(entry, {"mode": "clean", "videos": listed, "jobs": jobs})
    assert status == "200" and data["next"] is None
    return {row["job"]: row for row in data["rows"]}


def test_only_a_signed_fresh_request_is_read(place):
    root, entry, client = place
    make(root, 60)
    order = {"mode": "look", "videos": videos(**{VIDEO: 40})}
    assert ask(entry, order)[0] == "200"
    for bad in (dict(key=Ed25519PrivateKey.generate()), dict(studio="sozai"), dict(age=rules.FRESH + 5), dict(age=-900)):
        status, data, read = ask(entry, order, **bad)
        assert status == "403" and data == {"error": "forbidden"} and not read  # 本文は読みもしない
    assert ask(entry, order, tamper=True)[0] == "403"
    assert ask(entry, order, method="GET")[0] == "403"
    assert ask(entry, {"mode": "clean", "videos": videos(**{VIDEO: 40})})[0] == "403"  # 片付ける制作の名前が無い
    assert client.post(rules.PATH).status_code == 404  # アプリの側には、この入口は無い
    from werkzeug.test import Client
    assert Client(entry).get("/version").json["service"] == "zukai-tool"  # ほかの住所は、いつものアプリへ


def test_look_tells_every_project_and_changes_nothing(place):
    root, entry, _ = place
    due, second = make(root, 60), make(root, 60, CHAPTERS[1], "000010")  # 同じ動画の、別の章
    waiting = make(root, 41, seconds="000001")
    age(waiting, 20)  # 公開から30日たっても、直してから30日たっていない
    after = make(root, 35, seconds="000002")
    trial = make(root, 40, seconds="000009")  # 公開したその日に、公開した原稿で作った試作
    other = make(root, 60, "まだ公開していない回の原稿です。北の港と鉄道の話を、これから順に説明していきます。" * 9, "000003")
    short = make(root, 60, "短い文です。", "000004")
    kept = make(root, 60, seconds="000005")
    history.write(history.archive_dir(kept) / (kept.name + ".keep"), b"keep")
    busy = make(root, 60, seconds="000006")
    put(busy / "job.json", {"status": "running"})
    blank = make(root, 60, seconds="000007")
    (blank / "manuscript.txt").unlink()
    broken = make(root, 60, seconds="000008")
    (broken / "job.json").write_bytes(b"{")
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    rows = look(entry, videos(**{VIDEO: 40, OTHER: 45}))
    for d, state in ((due, "due"), (second, "due"), (waiting, "waiting"), (after, "made_after"), (trial, "made_after"),
                     (other, "no_video"), (short, "short"), (kept, "kept"), (busy, "busy"), (blank, "no_script"),
                     (broken, "held")):
        assert rows[d.name]["state"] == state, (d.name, rows[d.name])
    row = rows[due.name]
    assert row["video"] == VIDEO and row["pictures"] == 3 and row["bytes"] >= 900 * 50 and row["flags"] == 1
    assert row["overlap"] > .8 and row["second"] < .2 and row["title"] == "クリミアの回・第1章"
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == before
    # 30日たっていない公開・後からもう一度公開された物（総集編など）も待つ
    assert look(entry, videos(**{VIDEO: 29}))[due.name]["state"] == "waiting"
    assert look(entry, videos(**{VIDEO: 40, "Sou-shuu_01": 3}))[due.name]["state"] == "waiting"


def test_a_trial_of_a_released_script_stays_after_a_rerun(place):
    """公開した原稿で作った試作は、後から総集編や再公開が出て30日たっても、片付けない。"""
    root, entry, _ = place
    trial, made = make(root, 45), make(root, 70, seconds="000001")
    listed = videos(**{VIDEO: 60, "Sou-shuu_01": 35})
    rows = look(entry, listed)
    assert rows[trial.name]["state"] == "made_after" and rows[made.name]["state"] == "due"
    assert clean(entry, listed, {trial.name: "Sou-shuu_01"})[trial.name]["state"] == "made_after"
    assert len(list((trial / "images").iterdir())) == 3


def test_the_record_of_the_old_trimming_is_not_an_edit(place):
    """以前の自動の整理が残した記録は、人の手直しに数えない。その後に人が直していれば、そこから30日待つ。"""
    root, entry, _ = place
    d, listed = make(root, 60), videos(**{VIDEO: 40})
    record = d / retention.TRIM_MARKER

    def trimmed():
        age(d, 59)
        put(record, {"deleted": ["diagram_002_a.png"]})
        os.utime(record, (NOW - 5 * DAY,) * 2)
    trimmed()
    row = look(entry, listed)[d.name]
    assert row["state"] == "due" and row["pictures"] == 3 and row["last"] != record.name
    os.utime(d / "adoption.json", (NOW - 6 * DAY,) * 2)
    assert look(entry, listed)[d.name]["state"] == "waiting"
    assert clean(entry, listed, {d.name: VIDEO})[d.name]["state"] == "waiting"
    trimmed()
    assert clean(entry, listed, {d.name: VIDEO})[d.name]["state"] == "cleaned"
    assert record.is_file() and retention.TRIM_MARKER in history.read(history.marker(d))["text"]


def test_a_partly_released_script_stays(place):
    """前編と後編をまとめた制作は、前編だけの公開では片付けない。後編に少し使った時も、後編の公開から30日待つ。"""
    root, entry, _ = place
    half = make(root, 60, CHAPTERS[0] + north())
    most = make(root, 60, "".join(CHAPTERS) + north(), "000001")
    row = look(entry, videos(**{VIDEO: 40}), note=True)[half.name]
    assert (row["state"], row["why"]) == ("held", "partial") and .5 <= row["overlap"] < .7
    assert not history.link_file(half).exists()  # 片付けない制作に、片付ける日は出さない
    assert clean(entry, videos(**{VIDEO: 40}), {half.name: VIDEO})[half.name]["why"] == "partial"
    assert len(list((half / "images").iterdir())) == 3
    later = {OTHER: north() + CHAPTERS[3][:120]}
    row = look(entry, videos(later, **{VIDEO: 40, OTHER: 5}))[most.name]
    assert row["state"] == "waiting" and row["overlap"] >= .7 and .3 <= row["second"] < .5
    assert abs(row["due"] - (NOW + 25 * DAY)) < 2 and row["video"] == VIDEO
    assert clean(entry, videos(later, **{VIDEO: 40, OTHER: 5}), {most.name: VIDEO})[most.name]["state"] == "waiting"
    assert look(entry, videos(later, **{VIDEO: 40, OTHER: 31}))[most.name]["state"] == "due"


def test_clean_removes_only_pictures_of_named_chapters(place):
    root, entry, client = place
    one, two = make(root, 60), make(root, 61, CHAPTERS[1], "000001")
    untouched = make(root, 62, CHAPTERS[2], "000002")
    listed = videos(**{VIDEO: 40, OTHER: 45})
    texts = {p: p.read_bytes() for d in (one, two) for p in d.rglob("*") if p.suffix in (".json", ".txt")}
    rows = clean(entry, listed, {one.name: VIDEO, two.name: VIDEO, "20200101_000000": VIDEO})
    assert rows[one.name]["state"] == rows[two.name]["state"] == "cleaned" and rows["20200101_000000"]["why"] == "unknown"
    assert rows[one.name]["pictures"] == 3 and rows[one.name]["freed"] >= 900 * 50
    assert not [p for d in (one, two) for p in d.rglob("*") if p.suffix in history.EXT]  # 採用した絵も消える
    assert all(p.read_bytes() == raw for p, raw in texts.items())
    assert len(list((untouched / "images").iterdir())) == 3 and not history.retired(untouched)
    record = history.read(history.marker(one))
    assert record["state"] == "done" and record["count"] == 3 and record["binding"]["video"] == VIDEO
    history.verify_snapshot((history.archive_dir(one) / (one.name + ".zip")).read_bytes(), record["text"])
    # 片付けた後は、設定・指示の履歴だけが開く
    page = client.get("/production-history/" + one.name).text
    assert "動画の字幕で照合済み" in page and "以降に、作った絵を片付けます" not in page
    assert "地図を描く" in page and "矢印を太く" in page and "落ち着いた色で" in page
    for path in ("/progress/", "/materials/diagram/jobs/", "/download/", "/download-adopted/"):
        assert client.get(path + one.name).location.endswith("/production-history/" + one.name)
    assert client.post("/api/edit/" + one.name, json={}).status_code == 410
    listed_page = client.get("/").text
    assert untouched.name in listed_page and one.name not in listed_page
    assert clean(entry, listed, {one.name: VIDEO})[one.name]["state"] == "cleaned"
    assert look(entry, listed)[one.name] == {"job": one.name, "state": "cleaned"}


def test_clean_checks_everything_again(place):
    root, entry, client = place
    d = make(root, 60)
    listed = videos(**{VIDEO: 40, OTHER: 45})
    picture = d / "images" / "diagram_001_a.png"

    def held(why):
        assert clean(entry, listed, {d.name: VIDEO})[d.name] == {"job": d.name, "state": "held", "why": why}
    assert clean(entry, listed, {d.name: OTHER})[d.name]["why"] == "changed"        # 一覧で見た動画と違う
    history.write(history.archive_dir(d) / (d.name + ".keep"), b"keep")              # 一覧の後で「残す」にした
    assert clean(entry, listed, {d.name: VIDEO})[d.name]["state"] == "kept"
    (history.archive_dir(d) / (d.name + ".keep")).unlink()
    os.utime(d / "adoption.json")                                                    # 一覧の後で採用を変えた
    assert clean(entry, listed, {d.name: VIDEO})[d.name]["state"] == "waiting"
    age(d, 59)
    app._active_jobs.add("other")                                                    # だれかが生成している
    try:
        held("busy")
    finally:
        app._active_jobs.discard("other")
    image_edit._LIVE.add("other")                                                    # だれかが手直ししている
    try:
        held("busy")
    finally:
        image_edit._LIVE.discard("other")
    entry.guard.writes += 1                                                          # 保存の途中
    held("busy")
    entry.guard.writes -= 1
    entry.guard._save({"target": "b" * 40, "phase": "waiting"})                      # 入れ替えの途中
    held("busy")
    entry.guard.file.unlink()
    lock = retention._acquire_lock(app.OUTPUT_DIR)                                   # ほかの整理の途中
    held("busy")
    lock.unlink()
    (history.archive_dir(d) / "stop").write_text("")                                 # 全体の停止の印
    held("protected")
    (history.archive_dir(d) / "stop").unlink()
    entry.read_only = lambda: True
    held("protected")
    entry.read_only = lambda: False
    (d / "images" / ".half.tmp").write_bytes(b"")
    os.utime(d / "images" / ".half.tmp", (time.time() - 59 * DAY,) * 2)
    held("writing")
    (d / "images" / ".half.tmp").unlink()
    assert picture.exists() and not history.retired(d)
    # 見送った後に、鍵を握ったままにならない
    assert client.post("/api/adopt/" + d.name, json={"filename": picture.name}).status_code == 200
    assert not (app.OUTPUT_DIR / retention.LOCK_NAME).exists()
    age(d, 59)
    assert clean(entry, listed, {d.name: VIDEO})[d.name]["state"] == "cleaned" and not picture.exists()


def test_staff_operations_wait_while_pictures_are_removed(place, monkeypatch):
    """片付けている最中に押された採用は、終わるまで待ってから「履歴を開いてください」になる。消えた絵を採用した事にならない。"""
    from werkzeug.test import Client
    root, entry, _ = place
    d, listed, answers, seen = make(root, 60), videos(**{VIDEO: 40}), [], []
    snapshot = history.snapshot

    def slow(folder, text):
        thread = threading.Thread(target=lambda: answers.append(Client(entry).post(
            "/api/adopt/" + d.name, json={"filename": "diagram_001_b.png"}).status_code))
        thread.start()
        seen.append(thread)
        thread.join(.3)
        assert thread.is_alive() and not answers
        return snapshot(folder, text)
    monkeypatch.setattr(history, "snapshot", slow)
    assert clean(entry, listed, {d.name: VIDEO})[d.name]["state"] == "cleaned"
    seen[0].join(10)
    assert answers == [410]
    assert list(history.read(d / "adoption.json")["adopted"]) == ["diagram_001_a__e1.png"]


def test_a_zip_being_made_is_not_broken(place, monkeypatch):
    """ZIP を作っている間に頼まれた片付けは見送る。作り終えれば（失敗で終わっても）、次は片付ける。"""
    from werkzeug.test import Client
    root, entry, _ = place
    d, listed, seen, pack = make(root, 60), videos(**{VIDEO: 40}), [], image_edit.adopted_zip

    def slow(*a, **k):
        seen.append(clean(entry, listed, {d.name: VIDEO})[d.name].get("why"))
        if len(seen) == 1:
            raise ValueError("failed")
        return pack(*a, **k)
    monkeypatch.setattr(image_edit, "adopted_zip", slow)
    monkeypatch.setitem(app.app.config, "PROPAGATE_EXCEPTIONS", False)
    assert Client(entry).get("/download-adopted/" + d.name).status_code >= 400
    saved = Client(entry).get("/download-adopted/" + d.name)
    assert seen == ["busy", "busy"] and entry.zips == 0
    with zipfile.ZipFile(io.BytesIO(saved.data)) as z:
        assert [name for name in z.namelist() if name.endswith(".png")]
    assert clean(entry, listed, {d.name: VIDEO})[d.name]["state"] == "cleaned"


def test_only_one_request_runs_at_a_time(place, monkeypatch):
    root, entry, _ = place
    make(root, 60)
    order, walk, inside = {"mode": "look", "videos": videos(**{VIDEO: 40})}, rules.walk, []

    def again(*a, **k):
        inside.append(ask(entry, order)[:2])
        return walk(*a, **k)
    monkeypatch.setattr(rules, "walk", again)
    assert ask(entry, order)[0] == "200" and inside == [("409", {"error": "running"})]
    monkeypatch.setattr(rules, "walk", walk)
    assert ask(entry, order)[0] == "200"


def test_unreadable_records_keep_their_pictures(place, monkeypatch):
    """片付けた後に見せる履歴が読めない制作は、絵を消さない。"""
    root, entry, _ = place
    d, listed = make(root, 60), videos(**{VIDEO: 40})
    with monkeypatch.context() as patch:
        patch.setattr(history, "details", lambda *a: [])
        assert look(entry, listed)[d.name]["why"] == clean(entry, listed, {d.name: VIDEO})[d.name]["why"] == "history"
    (d / "edits.json").write_bytes(b"{")
    age(d, 59)
    assert look(entry, listed)[d.name]["state"] == clean(entry, listed, {d.name: VIDEO})[d.name]["state"] == "held"
    assert len(list((d / "images").iterdir())) == 3 and not history.retired(d)


def test_interrupted_cleanup_finishes_next_time(place, monkeypatch):
    root, entry, _ = place
    d, listed, unlink = make(root, 60), videos(**{VIDEO: 40}), Path.unlink
    last = d / "images" / "diagram_001_b.png"
    with monkeypatch.context() as patch:
        def stop(path, *a, **k):
            if path.name == last.name:
                raise OSError("stop")
            return unlink(path, *a, **k)
        patch.setattr(Path, "unlink", stop)
        assert clean(entry, listed, {d.name: VIDEO})[d.name] == {"job": d.name, "state": "held", "why": "OSError"}
    assert history.read(history.marker(d))["state"] == "prepared" and not (d / "images" / "diagram_001_a.png").exists()
    row = look(entry, listed)[d.name]
    assert row["state"] == "due" and row["pictures"] == 1
    # 残りの絵が書き換わっていたら、消さずに見送る
    kept = last.read_bytes()
    last.write_bytes(b"replaced")
    age(d, 59)
    assert clean(entry, listed, {d.name: VIDEO})[d.name]["why"] == "changed"
    shutil.rmtree(history.archive_dir(d))
    last.write_bytes(kept)
    age(d, 59)
    assert clean(entry, listed, {d.name: VIDEO})[d.name]["state"] == "cleaned" and not last.exists()


def test_interrupted_cleanup_continues_after_a_restart(place, monkeypatch):
    """絵を消し切った直後に止まっても、再起動で装置の番号が変わっても、次の朝に続きから終わる。"""
    root, entry, _ = place
    d, listed, write = make(root, 60), videos(**{VIDEO: 40}), history.write
    with monkeypatch.context() as patch:
        def stop(path, data, *a, **k):
            if b'"done"' in data:
                raise OSError("stop")
            return write(path, data, *a, **k)
        patch.setattr(history, "write", stop)
        assert clean(entry, listed, {d.name: VIDEO})[d.name]["why"] == "OSError"
    record = history.read(history.marker(d))
    assert record["state"] == "prepared" and not list((d / "images").iterdir())
    row = look(entry, listed)[d.name]
    assert row["state"] == "due" and row["pictures"] == 0
    row = clean(entry, listed, {d.name: VIDEO})[d.name]
    assert row["state"] == "cleaned" and row["pictures"] == 3 and history.read(history.marker(d))["state"] == "done"
    # 1枚も消していない所で止まり、再起動で装置の番号だけが変わった制作
    other, unlink = make(root, 60, CHAPTERS[1], "000001"), Path.unlink
    with monkeypatch.context() as patch:
        def refuse(path, *a, **k):
            if path.suffix == ".png":
                raise OSError("stop")
            return unlink(path, *a, **k)
        patch.setattr(Path, "unlink", refuse)
        assert clean(entry, listed, {other.name: VIDEO})[other.name]["why"] == "OSError"
    record = history.read(history.marker(other))
    moved = dict(record, files={name: [stamp[0] + 1, *stamp[1:]] for name, stamp in record["files"].items()})
    # 文字の記録が違う時は、続きとみなさない
    history.write(history.marker(other), json.dumps(dict(moved, text=dict(record["text"], **{"job.json": "0" * 64}))).encode())
    assert clean(entry, listed, {other.name: VIDEO})[other.name]["why"] == "changed"
    history.write(history.marker(other), json.dumps(moved).encode())
    assert clean(entry, listed, {other.name: VIDEO})[other.name]["state"] == "cleaned"
    assert not list((other / "images").iterdir())


def test_a_picture_that_changes_at_the_last_moment_stays(place, monkeypatch):
    root, entry, _ = place
    d, listed, freed = make(root, 60), videos(**{VIDEO: 40}), release_cleanup.freed
    first = d / "images" / "diagram_001_a.png"

    def replaced(folder, names):
        size = freed(folder, names)
        if history.read(history.marker(d), {}):  # 消す物の一覧を書いた後
            first.write_bytes(b"replaced")
        return size
    monkeypatch.setattr(release_cleanup, "freed", replaced)
    assert clean(entry, listed, {d.name: VIDEO})[d.name]["why"] == "changed"
    assert first.read_bytes() == b"replaced" and history.read(history.marker(d))["state"] == "prepared"


def test_a_folder_that_moved_away_at_the_last_moment_stays(place, monkeypatch, tmp_path):
    """消す直前に、絵のフォルダーが別の場所を指すようになっていたら、その先の絵は消さない。"""
    root, entry, _ = place
    d, listed, freed, away = make(root, 60), videos(**{VIDEO: 40}), release_cleanup.freed, tmp_path / "away"

    def moved(folder, names):
        size = freed(folder, names)
        if history.read(history.marker(d), {}):  # 消す物の一覧を書いた後
            (d / "images").rename(away)
            link(away, d / "images")
        return size
    monkeypatch.setattr(release_cleanup, "freed", moved)
    assert clean(entry, listed, {d.name: VIDEO})[d.name]["why"] == "changed"
    assert len(list(away.iterdir())) == 3


def test_release_date_is_shown_before_cleanup(place):
    root, entry, client = place
    d = make(root, 30)

    def shown():
        return client.get("/api/items/" + d.name).json["retention"]
    look(entry, videos(**{VIDEO: 10}))
    assert not history.link_file(d).exists() and "due" not in shown()
    rows = look(entry, videos(**{VIDEO: 10}), note=True)
    assert rows[d.name]["state"] == "waiting" and history.read(history.link_file(d))["source"] == "captions"
    stamp = history.link_file(d).stat().st_mtime_ns
    look(entry, videos(**{VIDEO: 10}), note=True)
    assert history.link_file(d).stat().st_mtime_ns == stamp  # 変わらなければ書き直さない
    day = time.strftime("%Y/%m/%d", time.gmtime(time.time() - 10 * DAY + 9 * 3600))
    due = time.strftime("%Y/%m/%d", time.gmtime(time.time() + 20 * DAY + 9 * 3600))
    page = client.get("/production-history/" + d.name).text
    assert day in page and due + " 以降に、作った絵を" in page
    assert (shown()["published"], shown()["due"]) == (day, due)
    history.write(history.archive_dir(d) / (d.name + ".keep"), b"keep")
    assert "以降に、作った絵を" not in client.get("/production-history/" + d.name).text
    assert shown()["pinned"] is True and "due" not in shown()
    (history.archive_dir(d) / (d.name + ".keep")).unlink()
    history.link_file(d).write_bytes(b"{")  # 記録が壊れていても、制作の画面は開く
    assert "due" not in shown() and client.get("/progress/" + d.name).status_code == 200


def test_the_older_daily_check_does_not_hide_the_date(place):
    """毎朝の古い照合（章の本文の一致）が後から来ても、片付ける日を「画像は残しています」に書き換えない。"""
    root, entry, client = place
    d, listed = make(root, 60), videos(**{VIDEO: 10})
    proof = dict(video=VIDEO, published=listed[0]["published"], card="AbcDE012", channel="russia", checked=int(time.time()))
    history.observe(d, proof, "chapter")
    assert "章の本文が一致しました" in client.get("/production-history/" + d.name).text
    look(entry, listed, note=True)
    for source in ("chapter", "headings", "card"):
        history.observe(d, proof, source)
        page = client.get("/production-history/" + d.name).text
        assert "動画の字幕で照合済み" in page and "画像は残しています" not in page
    with pytest.raises(history.Hold):  # 別の動画だと言われたら、両方とも保留にする
        history.observe(d, dict(proof, video=OTHER), "card")
    assert look(entry, listed, note=True)[d.name]["why"] == "publication_conflict"


def test_the_date_is_shown_even_when_the_card_already_told_the_video(place):
    """カードなどで先に結び付いていても、片付ける日は画面に出す。カードの番号は残す。"""
    root, entry, client = place
    d, listed = make(root, 30), videos(**{VIDEO: 10})
    for source in ("card", "document", "script"):
        before = dict(video=VIDEO, published=listed[0]["published"], card="AbcDE012", channel="russia", source=source, checked=1)
        history.write(history.link_file(d), json.dumps(before).encode())
        assert "due" not in client.get("/api/items/" + d.name).json["retention"]
        look(entry, listed, note=True)
        after = history.read(history.link_file(d))
        assert after["source"] == "captions" and after["card"] == "AbcDE012" and after["video"] == VIDEO
        assert client.get("/api/items/" + d.name).json["retention"]["due"] == after["due"]


def test_another_binding_puts_both_on_hold(place):
    root, entry, _ = place
    d, listed = make(root, 60), videos(**{VIDEO: 40, OTHER: 45})
    link = dict(video=OTHER, published=listed[1]["published"], card="AbcDE012", channel="russia", source="card", checked=1)
    history.write(history.link_file(d), json.dumps(link).encode())
    assert look(entry, listed, note=True)[d.name]["why"] == "publication_conflict"
    assert clean(entry, listed, {d.name: VIDEO})[d.name]["why"] == "publication_conflict"
    assert (d / "images" / "diagram_001_a.png").exists() and history.link_info(d)["conflict"]
    # 見出しだけの手がかりなら、字幕で分かった動画に直す
    history.write(history.link_file(d), json.dumps(dict(link, source="headings")).encode())
    assert clean(entry, listed, {d.name: VIDEO})[d.name]["state"] == "cleaned"
    assert history.read(history.link_file(d))["video"] == VIDEO


def test_long_lists_continue_from_where_they_stopped(place, monkeypatch):
    root, entry, _ = place
    names = [make(root, 60 + n).name for n in range(4)]
    ticks = iter(range(0, 9999, 20))
    walk = rules.walk
    monkeypatch.setattr(rules, "walk", lambda *a, **k: walk(*a, clock=lambda: next(ticks), **k))
    seen, after, calls = [], "", 0
    while after is not None:
        status, data, _ = ask(entry, {"mode": "look", "videos": videos(**{VIDEO: 40}), "after": after})
        seen += [row["job"] for row in data["rows"]]
        after, calls = data["next"], calls + 1
    assert seen == sorted(names) and calls > 1


def test_the_live_entry_has_it_and_a_paused_service_refuses(place, monkeypatch):
    root, _, _ = place
    d, order = make(root, 60), {"mode": "look", "videos": videos(**{VIDEO: 40})}
    for key, value in {"APP_PASSWORD": "fixture", "SECRET_KEY": "fixture", "DATA_DIR": str(root), "MIGRATION_ACCESS": "active"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(deploy_guard.threading, "Thread", lambda **_: SimpleNamespace(start=lambda: None))
    monkeypatch.setattr(app, "_run_pipeline_thread", app._run_pipeline_thread)   # install が包む前の形に戻す
    monkeypatch.setattr(app, "_run_missing_thread", app._run_missing_thread)
    entry = migration_entry.create_app()
    status, data, _ = ask(entry, order)
    assert status == "200" and data["rows"][0]["job"] == d.name and data["rows"][0]["state"] == "due"
    (root / ".migration-readonly").touch()
    assert ask(entry, order)[0] == "503"
