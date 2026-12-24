import base64
import json
import os
from pathlib import Path
import shutil
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest

import app
import production_history as history

DIAGRAM = hasattr(app, "retention")
JOB = "20260601_010101_abc123"
CARD = "AbcDE012"


def put(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def age(d):
    t = int(time.time()) - 32 * 86400
    for file in d.rglob("*"):
        if file.is_file():
            os.utime(file, (t, t))


@pytest.fixture
def sample(tmp_path, monkeypatch):
    output = tmp_path / "output"
    d = output / JOB
    (d / "images").mkdir(parents=True)
    (d / "images" / "example.png").write_bytes(b"adopted")
    (d / "images" / "extra.jpg").write_bytes(b"alternative")
    (d / "images" / "reference.png").write_bytes(b"pin")
    (d / "source").mkdir()
    (d / "source" / "keep.png").write_bytes(b"keep")
    (d / "manuscript.txt").write_text("制作の原稿" * 120, encoding="utf-8")
    put(d / "job.json", dict(status="completed", title="履歴の試験"))
    key = "items" if DIAGRAM else "rows"
    put(d / "manifest.json", {key: [dict(no=1, index=1, prompt="図を描く")]})
    if DIAGRAM:
        put(d / "request.json", dict(card=CARD, user_instructions="設定の文章"))
        put(d / "adoption.json", dict(adopted={"example.png": True}))
        put(d / "edits.json", dict(edits=[
            dict(source="example.png", instruction="文字を追加<script>", status="ok")]))
    else:
        (d / "material_assets").mkdir()
        (d / "material_assets" / "user.png").write_bytes(b"uploaded-original")
        (d / "material_assets" / "chosen.png").write_bytes(b"adopted")
        put(d / "material_context.json", dict(job_id=JOB, channel_id="russia", project_id="trello-"+CARD,
            trello_url="https://trello.com/c/"+CARD, profile={"user_instructions": "設定の文章"}))
        put(d / "material_library.json", dict(flags={}, selections={"1": "adopted"},
            candidates={"1": [dict(origin="upload", filename="material_assets/user.png"),
                               dict(origin="ai", id="adopted", filename="material_assets/chosen.png")]},
            requests={"edit-1": dict(kind="edit", status="completed", no=1),
                      "edit-2": dict(kind="edit", status="failed", no=1)},
            production_instructions={"edit-1": dict(input="文字を追加<script>")}))
    age(d)
    monkeypatch.setattr(app, "OUTPUT_DIR", output)
    monkeypatch.setattr(app, "APP_PASSWORD", "test")
    signer = Ed25519PrivateKey.generate()
    monkeypatch.setattr(history, "PUBLIC", signer.public_key())
    now = int(time.time())

    def sign(**kw):
        p = dict(purpose=history.PURPOSE, published=now-30*86400, checked=now, script="", diagram="",
                 channel="russia", job="", video="Abc01234567", card=CARD)
        raw = json.dumps(dict(p, **kw)).encode()
        return base64.b64encode(signer.sign(raw) + raw).decode()

    return d, sign, now


def run(d, packet, **kw):
    with history.LOCK:
        return history.cleanup(d.parent, packet, DIAGRAM, lambda _: True, **kw)


def test_history_real_readback_and_access(sample):
    d, sign, _ = sample
    url = "/production-history/" + JOB
    client = app.app.test_client()
    assert client.get(url).status_code in (302, 401, 403)
    with client.session_transaction() as session:
        session["authenticated"] = True
    assert client.get("/production-history").status_code == 200
    assert client.post(url, data={"keep": "1"}).status_code == 403
    page = client.get(url)
    assert page.status_code == 200 and "no-store" in page.headers["Cache-Control"]
    with client.session_transaction() as session:
        csrf = session["history_csrf"]
    assert client.post(url, data={"keep": "1", "csrf": csrf}).status_code == 302
    with pytest.raises(history.Hold, match="protected"):
        run(d, sign())
    assert client.post(url, data={"keep": "0", "csrf": csrf}).status_code == 302
    originals = {p.name: p.read_bytes() for p in d.iterdir() if p.is_file()}
    assert run(d, sign()) == "retired"
    assert run(d, sign()) == "already_done"
    # A page left open leads to the history, never to raw JSON or a bare error.
    for path in ("/progress/", "/download/"):
        assert client.get(path + JOB).location.endswith(url)
    late = client.post(url, data={"keep": "1", "csrf": csrf}, follow_redirects=True)
    assert "現在は履歴のみ閲覧できます" in late.text and not history.pinned(d)
    assert client.get("/api/status/" + JOB).status_code == 410
    assert not (d / "images" / "example.png").exists()
    assert not (d / "images" / "extra.jpg").exists()
    assert (d / "images" / "reference.png").exists() and (d / "source" / "keep.png").exists()
    text = client.get(url).text
    assert "文字を追加&lt;script&gt;" in text and "図を描く" in text and "設定の文章" in text
    if not DIAGRAM:
        assert (d / "material_assets" / "user.png").exists()
        assert not (d / "material_assets" / "chosen.png").exists()
        assert "当時の指示文は未記録" in text
    with history.zipfile.ZipFile(history.archive_dir(d)/(JOB+".zip")) as z:
        for name, raw in originals.items():
            assert z.read(name) == raw == (d / name).read_bytes()
        assert not any(Path(n).suffix in history.EXT for n in z.namelist())


def test_hold_with_invalid_or_ambiguous_publication(sample):
    d, sign, now = sample
    for kw in (dict(published=now-30*86400+1), dict(checked=now-21601, published=now-32*86400),
               dict(purpose="material-public-v2"), dict(channel="china")):
        with pytest.raises(history.Hold):
            run(d, sign(**kw))
    raw = base64.b64decode(sign())
    with pytest.raises(InvalidSignature):
        run(d, base64.b64encode(raw[:64] + raw[64:].replace(b"russia", b"otona ")).decode())
    assert run(d, sign(card="ZZZ12345")) == "no_match"
    assert run(d, sign(channel="economy")) == "no_match"
    other = shutil.copytree(d, d.parent / "20260601_010102_abc123")
    if not DIAGRAM:
        ctx = history.read(other / "material_context.json")
        put(other / "material_context.json", dict(ctx, job_id=other.name))
    with pytest.raises(history.Hold, match="ambiguous"):
        run(d, sign())
    assert not history.retired(d) and (d / "images" / "example.png").exists()


@pytest.mark.parametrize("issue", ["editing", "flags", "changed", "malformed", "readback", "mirror", "link"])
def test_no_removal_if_uncertain(sample, issue, monkeypatch):
    d, sign, _ = sample
    kw = {}
    if issue == "editing":
        put(d / "job.json", {"status": "running"})
        age(d)
    elif issue == "flags":
        if DIAGRAM:
            put(d / "selection.json", dict(needs_revision={"example.png": True}))
        else:
            path = d / "material_library.json"
            put(path, dict(history.read(path), flags={"1": "要修正"}))
        age(d)
    elif issue == "changed":
        (d / "manuscript.txt").write_text("追記", encoding="utf-8")
    elif issue == "malformed":
        (d / "manifest.json").write_bytes(b"{")
        age(d)
    elif issue == "readback":
        monkeypatch.setattr(history, "snapshot", lambda *a: b"broken archive")
    elif issue == "mirror":
        kw["mirror"] = lambda _: history.check(False, "mirror")
    elif issue == "link":
        try:
            (d / "images" / "bad.png").symlink_to(d / "source" / "keep.png")
        except OSError:
            pytest.skip("symlinks unavailable")
    with pytest.raises((ValueError, history.zipfile.BadZipFile)):
        run(d, sign(), **kw)
    assert not history.retired(d) and (d / "images" / "example.png").exists()


def test_resume_exact_plan_only(sample, monkeypatch):
    d, sign, _ = sample
    unlink = Path.unlink
    with monkeypatch.context() as m:
        def interrupt(path, *a, **kw):
            if path.name == "extra.jpg":
                raise OSError("stop")
            return unlink(path, *a, **kw)
        m.setattr(Path, "unlink", interrupt)
        with pytest.raises(OSError):
            run(d, sign())
    assert history.read(history.marker(d))["state"] == "prepared"
    with pytest.raises(history.Hold):
        run(d, sign(video="Abc76543210"))
    assert run(d, sign()) == "retired"
    assert not (d / "images" / "extra.jpg").exists()



def test_internal_publication_requires_an_idle_studio(sample):
    from types import SimpleNamespace
    import threading
    import sealed_materials
    d, sign, now = sample
    guard = SimpleNamespace(lock=threading.RLock(), _read=lambda: None, _busy=lambda: True)
    def receive(packet):
        return sealed_materials.handle_publication(packet, app, guard, lambda: False)
    assert receive(sign()) == 503
    guard._busy = lambda: False
    with pytest.raises(history.Hold):
        receive(sign(published=now-12*86400))
    assert not history.retired(d)
    assert receive(sign()) == 200 and history.retired(d)


def unbound(d):
    path = d / ("request.json" if DIAGRAM else "material_context.json")
    ctx = history.read(path)
    if DIAGRAM:
        ctx["card"] = ""
    else:
        ctx.update(project_id="ms-" + "a"*32, trello_url="")
    put(path, ctx)
    lines = ["ロシアから見る日露戦争", "ロシア敗北の意味", "もしもロシアが勝っていたら"]
    body = "\n".join("【章】" + s + "\n" + "原稿本文です。" * 130 for s in lines)
    (d / "manuscript.txt").write_text(body, encoding="utf-8")
    age(d)
    plain = body.replace("【章】", "").replace("\n", "")
    return [[len(s), history.digest(s.encode())[:24]] for s in lines], history.digest(plain.encode())


def test_bind_before_day_30_and_recheck_on_due_date(sample):
    d, sign, now = sample
    probe = sign(purpose=history.LINK_ONLY, published=now-300)
    assert run(d, probe) == "linked_only"
    with pytest.raises(history.Hold):
        history.verify(probe, now)
    assert not history.retired(d) and history.header(d, DIAGRAM)["release"]["source"] == "card"
    client = app.app.test_client()
    with client.session_transaction() as s:
        s["authenticated"] = True
    for page in ["/production-history", "/production-history/" + JOB]:
        assert "watch?v=Abc01234567" in client.get(page).text
    assert run(d, probe) == "linked_only"
    assert (d / "images/example.png").exists()
    with pytest.raises(history.Hold, match="publication_conflict"):
        run(d, sign(video="BBBBBBBBBBB"))
    assert history.link_info(d)["conflict"] and not history.retired(d)


def test_same_order_is_only_a_hint_until_exact_full_text(sample):
    d, sign, now = sample
    parts, doc = unbound(d)
    assert run(d, sign(parts=parts[::-1])) == "no_match"
    assert run(d, sign(parts=parts[:2])) == "no_match"
    assert run(d, sign(parts=parts, card="", purpose=history.LINK_ONLY)) == "linked_only"
    assert run(d, sign(parts=parts, doc="0"*64)) == "linked_only"
    assert history.link_info(d)["source"] == "headings"
    assert (d / "images/example.png").exists()
    assert run(d, sign(doc=doc, parts=parts, purpose=history.LINK_ONLY)) == "linked_only"
    assert not history.retired(d)
    assert run(d, sign(doc=doc, parts=parts)) == "retired"
    assert history.link_info(d)["source"] == "document"
    assert "【章】" in history.manuscript(d)


def test_no_guessing_from_duplicates_or_unsigned_values(sample):
    d, sign, now = sample
    parts, doc = unbound(d)
    for fields in (dict(parts=parts+parts), dict(doc="broken"), dict(parts=[[8, "x"]]),
                   dict(card="", parts=parts), dict(purpose=history.LINK_ONLY, published=now+1)):
        with pytest.raises(history.Hold):
            run(d, sign(**fields))
    new = shutil.copytree(d, d.parent / "20260601_023456_abc321")
    if not DIAGRAM:
        ctx = history.read(new / "material_context.json")
        put(new / "material_context.json", dict(ctx, job_id=new.name))
    for fields in (dict(parts=parts), dict(doc=doc)):
        with pytest.raises(history.Hold, match="ambiguous"):
            run(d, sign(**fields))
    assert not history.retired(d) and not history.link_info(d)


def test_job_identity_is_attached_to_both_studio_routes(sample):
    import subscription_runtime as runtime
    d, _, _ = sample
    old = runtime.JOB_ID.get()
    old_card = runtime.CARD.get()
    try:
        app._set_job_card(d.name)
        assert runtime.JOB_ID.get() == d.name
        assert runtime.CARD.get() == CARD
    finally:
        runtime.JOB_ID.set(old)
        runtime.CARD.set(old_card)


def test_multiple_chapter_editions_are_browse_only(sample):
    d, sign, now = sample
    _, doc = unbound(d)
    chapter = "本文の一部に句読点が含まれています。" * 80
    clean = chapter.replace("。", "")
    blocks = [[len(clean), history.digest(clean.encode())[:32]]]
    (d / "manuscript.txt").write_text(chapter, encoding="utf-8")
    other = shutil.copytree(d, d.parent / "20260601_010110_abcdef")
    if not DIAGRAM:
        ctx = history.read(other / "material_context.json")
        put(other / "material_context.json", dict(ctx, job_id=other.name))
    (other / "manuscript.txt").write_text("はじめに\n" + chapter, encoding="utf-8")
    age(d)
    age(other)
    packet = sign(doc=doc, blocks=blocks)
    assert history.identify(d.parent, history.verify(packet, now), DIAGRAM) is None
    assert run(d, packet) == "linked_only"
    assert run(d, packet) == "linked_only"
    for edition in (d, other):
        assert history.link_info(edition)["source"] == "chapter"
        assert not history.retired(edition)
        assert (edition/"images/example.png").exists()
    assert run(d, sign(doc=doc, blocks=[[len(clean),"b"*32]])) == "no_match"
    assert run(d, sign(doc=doc, blocks=blocks, channel="otona")) == "no_match"
    for bad in ([[12, "a"*32]], blocks*2, [[len(clean), "bad"]]):
        with pytest.raises(history.Hold):
            run(d, sign(doc=doc, blocks=bad))
    with pytest.raises(history.Hold):
        run(d, sign(blocks=blocks))


def test_chapter_rejects_changed_or_overlong_prefix(sample):
    d, sign, _ = sample
    _, doc = unbound(d)
    body = "本文あいうえお" * 160
    blocks = [[len(body), history.digest(body.encode())[:32]]]
    for changed in (body[:-1]+"か", "別の章"*300 + body):
        (d/"manuscript.txt").write_text(changed, encoding="utf-8")
        assert run(d, sign(doc=doc, blocks=blocks)) == "no_match"
        assert not history.link_info(d)
