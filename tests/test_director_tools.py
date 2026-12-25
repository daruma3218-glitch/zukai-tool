"""候補の展開・1枚ずつの手直し・採用・採用分ZIP・既定モデルの検証。"""
import csv
import io
from pathlib import Path
import sys
import zipfile
from unittest import mock

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as appmod
import candidates
import generator
import image_edit
import pipeline
import utils


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(appmod, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(appmod, "APP_PASSWORD", "test-password")
    monkeypatch.setattr(appmod, "_jobs", {})
    monkeypatch.setattr(appmod, "_job_logs", {})
    client = appmod.app.test_client()
    with client.session_transaction() as session:
        session["authenticated"] = True
    return client


class InlineThread:
    def __init__(self, target=None, args=(), **kwargs):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


def png(path: Path, size=(160, 90), left="red", right="blue"):
    img = Image.new("RGB", size, right)
    for x in range(size[0] // 2):
        for y in range(size[1]):
            img.putpixel((x, y), Image.new("RGB", (1, 1), left).getpixel((0, 0)))
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path)
    return path


def job_with_images(tmp_path, *names, status="completed"):
    root = tmp_path / "20260924_120000"
    for name in names:
        png(root / "images" / name)
    utils.save_json(root / "job.json", {"status": status, "title": "テスト回"})
    return root


# ===== 候補の展開 =====
def test_add_icons_edits_selected_image_and_keeps_original_and_adoption(tmp_path, monkeypatch):
    job = job_with_images(tmp_path, "diagram_001.png")
    source = job / "images" / "diagram_001.png"
    before = source.read_bytes()
    image_edit.set_adopted(job, source.name, True, 1)
    seen = []

    def edit(client, path, prompt, output, **kwargs):
        seen.append((path, prompt))
        png(output, left="green")
        return True, ""

    monkeypatch.setattr(generator, "_sync_edit_image_openai", edit)
    result = image_edit.request_edit(job, source.name, "add_icons", run_async=False, client_factory=lambda: object())
    assert result["status"] == "ok" and result["label"] == "各ボックスにアイコンを追加"
    assert seen == [(source, image_edit.ADD_ICONS_PROMPT)]
    assert "Preserve every existing word" in seen[0][1]
    assert "national flags" in seen[0][1]
    assert source.read_bytes() == before
    assert list(image_edit.load_adoption(job)) == [source.name]
    assert result["output"] != source.name and (job / "images" / result["output"]).is_file()


def test_add_icons_double_click_reuses_pending_edit(tmp_path, monkeypatch):
    job = job_with_images(tmp_path, "diagram_001.png")
    started = []
    class WaitingThread:
        def __init__(self, **kwargs): pass
        def start(self): started.append(True)
    monkeypatch.setattr(image_edit.threading, "Thread", WaitingThread)
    one = image_edit.request_edit(job, "diagram_001.png", "add_icons", client_factory=lambda: object())
    two = image_edit.request_edit(job, "diagram_001.png", "add_icons", client_factory=lambda: object())
    assert two["duplicate"] and one["id"] == two["id"] and len(started) == 1


def groups(n, **extra):
    return [dict({"index": i, "excerpt": f"抜粋{i}", "section": "第1章", "type": "diagram",
                  "prompt": f"prompt {i}"}, **extra) for i in range(1, n + 1)]


def test_single_keeps_old_numbers_and_filenames():
    entries = candidates.expand(groups(3), "single", "data")
    assert [(e["index"], e["group"], e["filename"]) for e in entries] == [
        (1, 1, "diagram_001.png"), (2, 2, "diagram_002.png"), (3, 3, "diagram_003.png")]
    assert all(e["variant"] == "" and "render" not in e for e in entries)


def test_pair_makes_two_candidates_even_without_second_prompt():
    items = groups(2)
    items[0]["variants"] = [{"variant": "a", "prompt": "wide view"}, {"variant": "b", "prompt": "close up"}]
    entries = candidates.expand(items, "pair", "data")
    assert [e["filename"] for e in entries] == ["diagram_001_a.png", "diagram_001_b.png",
                                                "diagram_002_a.png", "diagram_002_b.png"]
    assert [e["prompt"] for e in entries[:2]] == ["wide view", "close up"]
    assert entries[2]["prompt"] == entries[3]["prompt"] == "prompt 2"  # 同じ指示で2回＝従来の2回生成と同じ
    assert [e["index"] for e in entries] == [1, 2, 3, 4]


def test_map_excerpt_is_one_data_map_even_in_pair_mode():
    items = groups(1, type="map", map_spec={"focus": ["JPN"]})
    entries = candidates.expand(items, "pair", "data")
    assert len(entries) == 1 and entries[0]["render"] == "map" and entries[0]["map_spec"] == {"focus": ["JPN"]}
    ai_entries = candidates.expand(items, "single", "ai")
    assert "render" not in ai_entries[0]  # 従来の画像AIの地図にも戻せる


def test_mixed_uses_distinct_types_and_data_map():
    items = groups(1)
    items[0]["variants"] = [{"variant": "a", "type": "diagram", "prompt": "flow"},
                            {"variant": "b", "type": "diagram", "prompt": "dup"},
                            {"variant": "c", "type": "map", "map_spec": {"focus": ["RUS"]}},
                            {"variant": "d", "type": "realphoto", "prompt": "photo"},
                            {"variant": "e", "type": "illustration", "prompt": "fourth"}]
    entries = candidates.expand(items, "mixed", "data")
    assert [(e["variant"], e["type"]) for e in entries] == [("a", "diagram"), ("b", "map"), ("c", "realphoto")]
    assert entries[1]["render"] == "map"
    assert candidates.plan_counts(entries) == {"groups": 1, "images": 3, "maps": 1, "ai_images": 2}


def test_mixed_falls_back_to_single_when_variants_are_unusable():
    items = groups(1, variants=[{"type": "unknown"}, "bad"])
    entries = candidates.expand(items, "mixed", "data")
    assert len(entries) == 1 and entries[0]["filename"] == "diagram_001.png"


# ===== 既定モデル・編集の比率 =====
def test_default_models_are_gpt_image_26(monkeypatch):
    monkeypatch.delenv("OPENAI_IMAGE_MODEL", raising=False)
    monkeypatch.delenv("ZUKAI_EDIT_MODEL", raising=False)
    assert generator.resolve_openai_image_model() == "gpt-image-2.6-flare"
    assert generator.resolve_edit_model() == "gpt-image-2.6-sunburst"
    monkeypatch.setenv("OPENAI_IMAGE_MODEL", "gpt-image-2")
    assert generator.resolve_openai_image_model() == "gpt-image-2.6-flare"  # 旧環境設定も新しい既定へ
    assert generator.resolve_openai_image_model("gpt-image-2.6-sunburst") == "gpt-image-2.6-sunburst"


def test_edit_padding_keeps_original_frame():
    img = Image.new("RGB", (1600, 900), "white")
    canvas, box = generator._pad_to_ratio(img, 1.5)
    assert abs(canvas.size[0] / canvas.size[1] - 1.5) < 0.01
    assert (box[2] - box[0], box[3] - box[1]) == (1600, 900)


def test_ai_edit_is_cropped_back_to_original_size(tmp_path):
    source = png(tmp_path / "src.png", size=(320, 180))

    class FakeImages:
        @property
        def with_streaming_response(self):
            return self

        def edit(self, **kwargs):
            assert kwargs["model"] == "gpt-image-2.6-sunburst"
            assert kwargs["size"] == "1536x1024"
            buffer = io.BytesIO()
            Image.new("RGB", (1536, 1024), "green").save(buffer, format="PNG")
            import base64
            from contextlib import contextmanager
            @contextmanager
            def response():
                yield mock.Mock(parse=lambda: mock.Mock(
                    data=[mock.Mock(b64_json=base64.b64encode(buffer.getvalue()).decode())]))
            return response()

    ok, error = generator._sync_edit_image_openai(mock.Mock(images=FakeImages()), source, "remove text",
                                                  tmp_path / "out.png", model_name="gpt-image-2.6-sunburst")
    assert ok, error
    with Image.open(tmp_path / "out.png") as out:
        assert out.size == (320, 180)


def test_map_entries_are_drawn_without_image_api(tmp_path):
    entries = [{"index": 1, "group": 1, "variant": "", "type": "map", "render": "map",
                "map_spec": {"focus": ["JPN"], "highlight": [{"a3": "JPN"}]}, "excerpt": "日本",
                "filename": "diagram_001.png"}]
    with mock.patch.object(generator, "_sync_generate_image_openai",
                           side_effect=AssertionError("image API must not be called")):
        results = generator.run_parallel_generation(entries, tmp_path, provider=generator.PROVIDER_GPT_IMAGE,
                                                    openai_api_key="fixture-only", concurrency=1)
    assert results[0]["success"] and results[0]["provider"] == "map-data"
    assert (tmp_path / "diagram_001.png").exists()


# ===== 画面用データ =====
def test_snapshot_groups_candidates_and_hides_edit_files(client, tmp_path):
    root = job_with_images(tmp_path, "diagram_001_a.png", "diagram_001_b.png", "diagram_001_a__e1.png")
    utils.save_json(root / "images_progress.json", {"items": [
        {"index": 1, "group": 1, "variant": "a", "status": "ok", "filename": "diagram_001_a.png"}]})
    snap = client.get("/api/items/20260924_120000").json
    files = sorted(i["filename"] for i in snap["items"])
    assert files == ["diagram_001_a.png", "diagram_001_b.png"]
    orphan = next(i for i in snap["items"] if i["filename"] == "diagram_001_b.png")
    assert (orphan["group"], orphan["variant"]) == (1, "b")
    assert snap["available_images"] == 3  # ZIP には手直し版も入る
    assert snap["retention"]["expires_at"] is None and snap["retention"]["basis"] == "published"


# ===== 手直し =====
def test_flip_creates_mirrored_version_and_keeps_original(client, tmp_path):
    root = job_with_images(tmp_path, "diagram_001.png")
    res = client.post("/api/edit/20260924_120000", json={"source": "diagram_001.png", "action": "flip"})
    assert res.status_code == 200, res.json
    entry = res.json["edit"]
    assert entry["status"] == "ok" and entry["output"] == "diagram_001__e1.png"
    with Image.open(root / "images/diagram_001.png") as original, Image.open(root / "images/diagram_001__e1.png") as flipped:
        assert original.getpixel((5, 5))[0] > 200 and flipped.getpixel((5, 5))[2] > 200
    second = client.post("/api/edit/20260924_120000", json={"source": "diagram_001.png", "action": "flip"}).json
    assert second["edit"]["output"] == "diagram_001__e2.png"


def test_remove_text_runs_with_sunburst_and_records_result(client, tmp_path, monkeypatch):
    job_with_images(tmp_path, "diagram_002.png")
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-only")
    monkeypatch.setattr(image_edit.threading, "Thread", InlineThread)
    calls = []

    def fake_edit(client_, source, prompt, output, model_name, quality="medium", on_start=None, photo=False):
        if on_start:
            on_start()
        calls.append((model_name, prompt))
        generator._save_png(Image.new("RGB", (160, 90), "white"), output)
        return True, ""

    monkeypatch.setattr(generator, "_sync_edit_image_openai", fake_edit)
    res = client.post("/api/edit/20260924_120000", json={"source": "diagram_002.png", "action": "remove_text"})
    assert res.status_code == 200
    edits = client.get("/api/edits/20260924_120000").json["edits"]
    assert edits[0]["status"] == "ok" and edits[0]["model"] == "gpt-image-2.6-sunburst"
    assert calls[0][0] == "gpt-image-2.6-sunburst" and "Remove every piece of text" in calls[0][1]


def test_duplicate_running_request_is_not_charged_twice(tmp_path, monkeypatch):
    root = job_with_images(tmp_path, "diagram_003.png")
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-only")
    started = []

    class NeverRuns(InlineThread):
        def start(self):
            started.append(self)

    monkeypatch.setattr(image_edit.threading, "Thread", NeverRuns)
    first = image_edit.request_edit(root, "diagram_003.png", "instruct", "空を夕焼けに")
    again = image_edit.request_edit(root, "diagram_003.png", "instruct", "空を夕焼けに")
    assert again.get("duplicate") and again["id"] == first["id"]
    assert len(started) == 1
    for n in range(2):
        image_edit.request_edit(root, "diagram_003.png", "instruct", f"別の指示{n}")
    with pytest.raises(image_edit.EditError, match="3件まで"):
        image_edit.request_edit(root, "diagram_003.png", "remove_text")


def test_edit_stuck_by_restart_is_released(tmp_path, monkeypatch):
    root = job_with_images(tmp_path, "diagram_004.png")
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-only")
    old = "2026-01-01T00:00:00"
    utils.save_json(root / "edits.json", {"version": 1, "edits": [
        {"id": f"s{n}", "source": "diagram_004.png", "output": f"diagram_004__e{n}.png", "action": "instruct",
         "instruction": f"x{n}", "status": "running", "created_at": old} for n in (1, 2, 3)]})
    image_edit.recover_interrupted_edits(root)
    assert all(e["status"] == "interrupted" and "中断" in e["error"] for e in image_edit.load_edits(root))
    monkeypatch.setattr(image_edit.threading, "Thread", lambda **kw: mock.Mock())
    entry = image_edit.request_edit(root, "diagram_004.png", "remove_text")  # 枠が空いて受け付けられる
    assert entry["status"] == "queued" and entry["output"] == "diagram_004__e4.png"


@pytest.mark.parametrize("body", [{"source": "../job.json", "action": "flip"},
                                  {"source": "diagram_001.png", "action": "delete"},
                                  {"source": "diagram_001.png", "action": "instruct", "instruction": ""},
                                  {"source": "missing.png", "action": "flip"}])
def test_invalid_edit_requests_are_rejected(client, tmp_path, body):
    job_with_images(tmp_path, "diagram_001.png")
    assert client.post("/api/edit/20260924_120000", json=body).status_code == 400


def test_ai_edit_without_key_is_refused(client, tmp_path, monkeypatch):
    job_with_images(tmp_path, "diagram_001.png")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    res = client.post("/api/edit/20260924_120000", json={"source": "diagram_001.png", "action": "remove_text"})
    assert res.status_code == 400 and "OPENAI_API_KEY" in res.json["error"]


# ===== 採用 =====
def test_adopted_zip_contains_only_adopted_with_table(client, tmp_path):
    root = job_with_images(tmp_path, "diagram_001_a.png", "diagram_001_b.png", "diagram_001_b__e1.png")
    utils.save_json(root / "images_progress.json", {"items": [
        {"index": 1, "group": 1, "variant": "a", "variant_label": "図解", "status": "ok",
         "filename": "diagram_001_a.png", "excerpt": "抜粋の文", "section": "第1章"},
        {"index": 2, "group": 1, "variant": "b", "variant_label": "イメージ画像", "status": "ok",
         "filename": "diagram_001_b.png", "excerpt": "抜粋の文", "section": "第1章"}]})
    utils.save_json(root / "edits.json", {"version": 1, "edits": [
        {"id": "x", "source": "diagram_001_b.png", "output": "diagram_001_b__e1.png", "action": "flip",
         "label": "左右反転", "status": "ok"}]})
    assert client.get("/download-adopted/20260924_120000").status_code == 409
    client.post("/api/adopt/20260924_120000", json={"filename": "diagram_001_b__e1.png", "group": 1})
    client.post("/api/adopt/20260924_120000", json={"filename": "diagram_001_a.png", "group": 1})
    state = client.post("/api/adopt/20260924_120000", json={"filename": "diagram_001_a.png", "adopted": False}).json
    assert state["adopted"] == ["diagram_001_b__e1.png"]
    res = client.get("/download-adopted/20260924_120000")
    with zipfile.ZipFile(io.BytesIO(res.data)) as archive:
        names = archive.namelist()
        assert "001_第1章.png" in names and not any("diagram_001_a" in n for n in names)
        rows = list(csv.reader(io.StringIO(archive.read("採用一覧.csv").decode("utf-8-sig"))))
    assert rows[0][:3] == ["番号", "ファイル名", "元のファイル名"]
    assert rows[1][:7] == ["1", "001_第1章.png", "diagram_001_b__e1.png", "1", "b", "イメージ画像", "左右反転"]
    res.close()
    import hashlib
    utils.save_json(root / "request.json", {"card": "AbCdEf12"})
    res = client.get("/download-adopted/20260924_120000")
    with zipfile.ZipFile(io.BytesIO(res.data)) as z:
        assert z.namelist() == names
        digest = hashlib.sha256(b"zukai-v1/20260924_120000/AbCdEf12").hexdigest()[:32]
        assert z.comment == ("z1:" + digest).encode("ascii")
        assert b"AbCdEf12" not in res.data
    res.close()


def test_adopted_zip_numbers_in_manuscript_order_from_the_start_number(client, tmp_path):
    root = job_with_images(tmp_path, "diagram_001_a.png", "diagram_002_b.png", "diagram_003_a.png")
    utils.save_json(root / "images_progress.json", {"items": [
        {"index": 1, "group": 1, "variant": "a", "variant_label": "図解", "status": "ok",
         "filename": "diagram_001_a.png", "keypoint": "シベリア鉄道の建設", "section": "第1章"},
        {"index": 4, "group": 2, "variant": "b", "variant_label": "地図", "status": "ok",
         "filename": "diagram_002_b.png", "keypoint": "旅順・大連/租借権", "section": "第1章"},
        {"index": 5, "group": 3, "variant": "a", "variant_label": "実写風", "status": "ok",
         "filename": "diagram_003_a.png", "section": "第2章"}]})
    for name in ("diagram_003_a.png", "diagram_001_a.png", "diagram_002_b.png"):  # 採用した順ではなく原稿の順に並べる
        client.post("/api/adopt/20260924_120000", json={"filename": name})
    res = client.get("/download-adopted/20260924_120000?start=105")
    with zipfile.ZipFile(io.BytesIO(res.data)) as archive:
        images = [n for n in archive.namelist() if n.endswith(".png")]
        readme = archive.read("README.txt").decode("utf-8")
    res.close()
    assert images == ["105_シベリア鉄道の建設.png", "106_旅順・大連租借権.png", "107_第2章.png"]
    assert "番号 105〜107" in readme
    bad = client.get("/download-adopted/20260924_120000?start=abc")
    with zipfile.ZipFile(io.BytesIO(bad.data)) as archive:
        assert archive.namelist()[0].startswith("001_")
    bad.close()


def test_adopted_zip_numbers_follow_places_not_adoption_count(client, tmp_path):
    # 2026-10-22：同じ箇所で2枚・採用の無い箇所があっても、後ろの番号がずれない
    root = job_with_images(tmp_path, "diagram_001_a.png", "diagram_001_b.png", "diagram_003_a.png")
    utils.save_json(root / "images_progress.json", {"items": [
        {"index": 1, "group": 1, "variant": "a", "status": "ok", "filename": "diagram_001_a.png", "keypoint": "一"},
        {"index": 2, "group": 1, "variant": "b", "status": "ok", "filename": "diagram_001_b.png", "keypoint": "一"},
        {"index": 5, "group": 3, "variant": "a", "status": "ok", "filename": "diagram_003_a.png", "keypoint": "三"}]})
    for name in ("diagram_001_a.png", "diagram_001_b.png", "diagram_003_a.png"):
        client.post("/api/adopt/20260924_120000", json={"filename": name})
    res = client.get("/download-adopted/20260924_120000?start=105")
    with zipfile.ZipFile(io.BytesIO(res.data)) as archive:
        images = [n for n in archive.namelist() if n.endswith(".png")]
        readme = archive.read("README.txt").decode("utf-8")
    res.close()
    assert images == ["105a_一.png", "105b_一.png", "107_三.png"]  # 2箇所目は採用なし＝106 は空く
    assert "番号 105a〜107" in readme


def test_new_routes_require_login(tmp_path, monkeypatch):
    monkeypatch.setattr(appmod, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(appmod, "APP_PASSWORD", "test-password")
    job_with_images(tmp_path, "diagram_001.png")
    anonymous = appmod.app.test_client()
    assert anonymous.post("/api/edit/20260924_120000", json={}).status_code == 302
    assert anonymous.post("/api/adopt/20260924_120000", json={}).status_code == 302
    assert anonymous.get("/download-adopted/20260924_120000").status_code == 302


# ===== 作成画面からの受け渡し =====
@pytest.mark.parametrize("sent, expected", [({}, ("single", "data")),
                                            ({"candidate_mode": "pair", "map_mode": "ai"}, ("pair", "ai")),
                                            ({"candidate_mode": "bogus", "map_mode": "bogus"}, ("single", "data"))])
def test_start_passes_candidate_and_map_modes(client, monkeypatch, sent, expected):
    captured = {}

    class FakePipeline:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def run(self):
            return {"succeeded": 0, "failed": 0, "target_count": 0, "title": "t"}

    monkeypatch.setenv("OPENAI_API_KEY", "fixture-only")
    monkeypatch.setattr(appmod, "DiagramPipeline", FakePipeline)
    monkeypatch.setattr(appmod.threading, "Thread", InlineThread)
    data = {"manuscript_text": "テスト原稿。" * 25, "provider": "gpt-image", **sent}
    assert client.post("/start", data=data).status_code == 200
    assert (captured["candidate_mode"], captured["map_mode"]) == expected


def test_version_reports_director_tools(client):
    version = client.get("/version").json
    assert version["director_tools"]["adoption"] is True
    assert version["production_history"] == {"policy": "studio-history-v1", "published_days": 30,
                                             "include_adopted": True, "keep_instructions": True}
    assert not version["director_tools"]["retention_keeps_adopted"]
    assert version["edit_image_model"] == "gpt-image-2.6-sunburst"


@pytest.mark.parametrize("env, expected", [(None, "gpt-image-2.6-flare"), ("gpt-image-2", "gpt-image-2.6-flare")])
def test_upload_form_preselects_the_default_image_model(client, monkeypatch, env, expected):
    # 旧環境設定が残っていても画面の初期選択は2.6にそろう。
    if env:
        monkeypatch.setenv("OPENAI_IMAGE_MODEL", env)
    else:
        monkeypatch.delenv("OPENAI_IMAGE_MODEL", raising=False)
    html = client.get("/").get_data(as_text=True)
    assert f'<option value="{expected}" selected>' in html


def test_trimmed_job_lists_only_kept_images_without_failures(client, tmp_path):
    import retention
    root = job_with_images(tmp_path, "diagram_001_a.png", "diagram_001_b.png")
    utils.save_json(root / "images_progress.json", {"items": [
        {"index": 1, "group": 1, "variant": "a", "filename": "diagram_001_a.png", "status": "ok"},
        {"index": 2, "group": 1, "variant": "b", "filename": "diagram_001_b.png", "status": "ok"}]})
    (root / "images" / "diagram_001_a.png").unlink()  # 保存期限で消えた（採用していない案）
    (root / retention.TRIM_MARKER).write_text("{}", encoding="utf-8")
    data = client.get(f"/api/items/{root.name}").json
    assert [i["filename"] for i in data["items"]] == ["diagram_001_b.png"]
    assert all(i["status"] == "ok" for i in data["items"])
    assert data["retention"]["trimmed"] is True and data["retention"]["expires_at"] is None


def test_upload_page_shows_capacity_warning(client, tmp_path):
    import json
    from datetime import datetime
    import retention
    (tmp_path / retention.STATE_NAME).write_text(json.dumps(
        {"at": datetime.now().isoformat(), "capacity_triggered": True,
         "warning": "保存領域の91%を使っています。"}, ensure_ascii=False), encoding="utf-8")
    assert "保存領域の91%を使っています。" in client.get("/").get_data(as_text=True)
    (tmp_path / retention.STATE_NAME).write_text(json.dumps(
        {"at": "2026-01-01T00:00:00", "capacity_triggered": True, "warning": None}), encoding="utf-8")
    assert 'id="retentionNotice"' not in client.get("/").get_data(as_text=True)


def test_status_reports_elapsed_seconds(client, tmp_path):
    root = tmp_path / "20260924_120000"
    root.mkdir()
    utils.save_json(root / "job.json", {"status": "completed", "started_at": "2026-09-24T12:00:00",
                                        "updated_at": "2026-09-24T12:09:35"})
    assert client.get("/api/status/20260924_120000").json["elapsed_seconds"] == 575


def test_upload_page_shows_last_run_and_folds_advanced_settings(client, tmp_path):
    root = tmp_path / "20260924_120000"
    root.mkdir()
    utils.save_json(root / "job.json", {"status": "completed", "started_at": "2026-09-24T12:00:00",
                                        "updated_at": "2026-09-24T12:09:35"})
    utils.save_json(root / "manifest.json", {"groups": 10, "images_planned": 20, "succeeded": 19})
    html = client.get("/").get_data(as_text=True)
    assert "前回の実績: 10箇所・画像20枚で約10分" in html
    assert "✓ 19/20" in html  # 最近のジョブは予定の枚数と比べる
    assert html.index('id="mainSettings"') < html.index('id="advancedSettings"') < html.index('id="submitBtn"')
    assert html.index('id="qualityRow"') < html.index('id="advancedSettings"')  # 画質はよく使う設定の側
