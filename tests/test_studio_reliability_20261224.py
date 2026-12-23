"""止まらないこと・失敗が分かること・保存した物が消えないことの確認（2026-12-24・DESIGN_RELIABILITY.md）。

外の AI は使わない。画像 AI の代わりは、実際に頼む所（client.images.generate・_dispatch_sync_generate）で差し替え、
開始 → 設計 → 作画 → 終わりの知らせまでの本物の流れを動かす。
"""
import base64
import errno
import io
import json
import shutil
import threading
import zipfile
from pathlib import Path
from urllib.parse import unquote
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

import app as service
import extractor
import generator
import image_edit
import image_errors
import image_resources
import pipeline
import prompter
import retention
import storage_space
from job_control import JobCancelled
from subscription_runtime import SubscriptionUnavailable
from test_job_cancellation import client, png  # noqa: F401  client は fixture
from utils import decode_text, load_json, save_json

JOB = "20261224_100000_abcdef"
BUSY = "Error code: 429 - {'error': {'message': 'Rate limit reached for images per minute'}}"
QUOTA = "Error code: 429 - {'error': {'code': 'insufficient_quota', 'message': 'You exceeded your current quota'}}"
POLICY = "content policy blocked: Error code: 400 - {'error': {'message': 'Your request was rejected by the safety system'}}"
SCRIPT = "日本の景気と暮らしを、数字と図で順番に見ていきます。" * 8


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(generator, "REDO_WAIT", 0)
    monkeypatch.setattr(image_edit, "_LIVE", set())
    monkeypatch.setattr(image_edit, "_ENDED", {})
    monkeypatch.setattr(service, "_STARTED", type(service._STARTED)())


class Inline:
    """スレッドの代わりに、その場で最後まで動かす。"""
    def __init__(self, target=None, args=(), **kwargs):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


class Parked(Inline):
    def start(self):
        pass


def use_threads(monkeypatch, module, kind):
    """そのモジュールが始めるスレッドだけを替える（threading.Thread を替えると、画像を並べて頼む仕組みまで止まる）。"""
    monkeypatch.setattr(module, "threading", SimpleNamespace(Thread=kind))


def rows(count):
    return [{"index": i, "excerpt": f"抜粋{i}", "section": "第1章", "type": "diagram", "keypoint": f"要点{i}",
             "prompt": f"figure {i}"} for i in range(1, count + 1)]


def start(client, **data):
    form = {"manuscript_text": SCRIPT, "provider": "gpt-image", "target_count": "5", "concurrency": "1",
            "candidate_mode": "single", **data}
    return client.post("/start", data=form, content_type="multipart/form-data")


@pytest.fixture
def studio(client, tmp_path, monkeypatch):
    """設計までを差し替え、作画からは本物の流れを動かす。draw(1枚の頼み方) は画像 AI の代わり。"""
    calls, waits = [], []
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-only")
    use_threads(monkeypatch, service, Inline)
    monkeypatch.setattr(pipeline, "get_anthropic_client", lambda: object())
    monkeypatch.setattr(pipeline, "analyze_manuscript", lambda *a, **k: {"title": "確認"})
    monkeypatch.setattr(pipeline, "extract_visual_points", lambda *a, **k: rows(5))
    monkeypatch.setattr(pipeline, "generate_all_prompts", lambda *a, **k: rows(5))
    monkeypatch.setattr(generator, "wait_or_cancel", lambda seconds, check=None: waits.append(seconds))

    def use(draw):
        def generate(self, prompt, output):
            calls.append(output.name)
            return draw(output, calls.count(output.name))
        monkeypatch.setattr(generator.ParallelImageGenerator, "_dispatch_sync_generate", generate)

    def finished(response):
        assert response.status_code == 200, response.get_data(as_text=True)
        job_id = response.json["job_id"]
        return job_id, client.get(f"/api/status/{job_id}").json, client.get(f"/api/items/{job_id}").json["items"]

    use(lambda output, attempt: (png(output), (True, ""))[1])
    return SimpleNamespace(client=client, calls=calls, waits=waits, use=use, finished=finished, root=tmp_path,
                           start=lambda **data: start(client, **data))


# ===== 保存先の空き =====
def free_space(monkeypatch, megabytes):
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(total=10 ** 10, used=0, free=megabytes * 1024 * 1024))


def test_start_is_refused_before_any_ai_when_there_is_no_room(studio, monkeypatch):
    free_space(monkeypatch, 70)  # 予備の64MBを除くと、3枚分
    response = studio.start()
    assert response.status_code == 507
    assert "生成は始めていません" in response.json["error"]
    assert studio.calls == [] and [d for d in studio.root.iterdir() if d.is_dir()] == []


def test_no_room_after_the_design_stops_before_the_image_ai(studio, monkeypatch):
    def design(*args, **kwargs):
        free_space(monkeypatch, 10)
        return rows(5)
    monkeypatch.setattr(pipeline, "generate_all_prompts", design)
    job_id, state, items = studio.finished(studio.start())
    assert state["status"] == "error" and "画像の料金はかかっていません" in state["message"]
    assert studio.calls == []
    assert {i["status"] for i in items} == {"interrupted"}  # 「待機中」のまま残さない
    assert load_json(studio.root / job_id / "prompts.json")["items"]  # 空きができれば続きから作れる


def full_disk(monkeypatch):
    def save(image, *args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(Image.Image, "save", save)


def test_disk_filling_up_midway_asks_once_and_keeps_the_rest_for_later(studio, monkeypatch):
    raw = io.BytesIO()
    Image.new("RGB", (160, 90), "white").save(raw, format="PNG")

    def draw(output, attempt):
        if output.name != "diagram_001.png":
            full_disk(monkeypatch)
        generator._save_as_16_9(raw.getvalue(), output)
        return True, ""
    studio.use(draw)
    job_id, state, items = studio.finished(studio.start())
    assert studio.calls == ["diagram_001.png", "diagram_002.png"]  # 以前は1枚につき3回、全部の枚数を頼んでいた
    assert state["status"] == "error"
    assert "空きが足りず" in state["message"] and "未生成分だけ再生成" in state["message"]
    assert [i["status"] for i in items] == ["ok"] + ["interrupted"] * 4
    assert "空きが足りず" in items[1]["error"]


def test_a_stopped_job_still_says_what_it_was_and_how_far_it_got(studio, monkeypatch):
    """題も枚数も無いと、作成画面の履歴にも、生成の画面にも、「エラー」としか出ない。"""
    raw = io.BytesIO()
    Image.new("RGB", (160, 90), "white").save(raw, format="PNG")
    whole = Image.Image.save

    def draw(output, attempt):
        if output.name == "diagram_003.png":
            full_disk(monkeypatch)
        generator._save_as_16_9(raw.getvalue(), output)
        return True, ""
    monkeypatch.setattr(pipeline, "analyze_manuscript", lambda *a, **k: {"title": "電気代の行方"})
    studio.use(draw)
    job_id, state, _ = studio.finished(studio.start())
    monkeypatch.setattr(Image.Image, "save", whole)
    assert (state["status"], state["title"]) == ("error", "電気代の行方")
    assert (state["succeeded"], state["failed"], state["target_count"]) == (2, 0, 5)
    row = studio.client.get("/").get_data(as_text=True).split(f'href="/progress/{job_id}"')[1].split("</a>")[0]
    assert "電気代の行方" in row and "エラー・2枚保存" in row
    assert not (studio.root / job_id / "manifest.json").exists()  # 終わった回の目録は、終わった回だけが持つ
    studio.client.post(f"/api/adopt/{job_id}", json={"filename": "diagram_001.png", "adopted": True, "group": 1})
    saved_zip = studio.client.get(f"/download-adopted/{job_id}")
    assert "電気代の行方" in unquote(saved_zip.headers["Content-Disposition"])
    assert zipfile.ZipFile(io.BytesIO(saved_zip.data)).namelist()


def test_the_title_is_shown_while_the_job_is_still_running(studio, monkeypatch):
    seen = []
    monkeypatch.setattr(pipeline, "extract_visual_points",
                        lambda *a, **k: (seen.append([s.get("title") for s in service._jobs.values()]), rows(5))[1])
    studio.finished(studio.start())
    assert seen == [["確認"]]


def test_an_older_job_without_a_title_uses_the_analysis(client, tmp_path):
    root = tmp_path / JOB
    save_json(root / "job.json", {"status": "error", "message": "止まりました"})
    save_json(root / "analysis.json", {"title": "前に止まった回"})
    assert client.get(f"/api/status/{JOB}").json["title"] == "前に止まった回"
    assert "前に止まった回" in client.get("/").get_data(as_text=True)


def test_shortage_keeps_a_reserve(tmp_path, monkeypatch):
    free_space(monkeypatch, 64 + 2 * 5)
    assert storage_space.shortage(tmp_path, 5) == ""
    assert storage_space.shortage(tmp_path, 6)
    free_space(monkeypatch, 1)
    (tmp_path / "images").mkdir()
    save_json(tmp_path / "edits.json", {"version": 1, "edits": []})
    png(tmp_path / "images/diagram_001.png")
    with pytest.raises(image_edit.EditError, match="空き"):
        image_edit.request_edit(tmp_path, "diagram_001.png", "flip")


# ===== 画像 AI の失敗 =====
def broken_client(message):
    call = Mock(side_effect=RuntimeError(message))
    return call, SimpleNamespace(images=SimpleNamespace(generate=call), models=SimpleNamespace(generate_content=call))


@pytest.mark.parametrize("message,asked,waited", [
    (BUSY, 3, [30, 60, 0]),
    (QUOTA, 1, []),                                                    # 料金の上限は、待っても直らない
    ("Error code: 400 - rejected by the safety system", 1, []),
    ("Error code: 401 - Incorrect API key provided", 1, []),
    ("Error code: 404 - The model does not exist", 1, []),
    ("failed to generate image: internal error", 3, [3, 5, 0]),        # 以前は「rate」の字があるだけで混雑とみなした
    ("Request timed out.", 3, [3, 5, 0]),
])
@pytest.mark.parametrize("provider", ["openai", "gemini"])
def test_waits_match_the_kind_of_failure(tmp_path, monkeypatch, provider, message, asked, waited):
    waits = []
    monkeypatch.setattr(generator, "wait_or_cancel", lambda seconds, check=None: waits.append(seconds))
    call, fake = broken_client(message)
    draw = generator._sync_generate_image_openai if provider == "openai" else generator._sync_generate_image_gemini
    ok, error = draw(fake, "prompt", tmp_path / "out.png")
    assert not ok and error
    assert (call.call_count, waits) == (asked, waited)


def test_brief_failures_are_drawn_once_more_after_the_others(studio):
    def draw(output, attempt):
        if output.name == "diagram_002.png" and attempt == 1:
            return False, "Request timed out."
        if output.name == "diagram_003.png":
            return False, POLICY
        png(output)
        return True, ""
    studio.use(draw)
    _, state, items = studio.finished(studio.start())
    assert studio.calls == [f"diagram_{i:03d}.png" for i in (1, 2, 3, 4, 5, 2)]
    assert [i["status"] for i in items] == ["ok", "ok", "failed", "ok", "ok"]
    assert state["status"] == "completed" and (state["succeeded"], state["failed"]) == (4, 1)
    assert "描けなかった理由：画像AIの安全の決まり" in state["message"] and "No.3" in state["message"]


def test_second_failure_is_left_for_people(studio):
    studio.use(lambda output, attempt: (False, "Request timed out.") if output.name == "diagram_002.png" else (png(output), (True, ""))[1])
    _, state, items = studio.finished(studio.start())
    assert studio.calls.count("diagram_002.png") == 2
    assert items[1]["status"] == "failed" and "時間内に届きませんでした" in items[1]["error"]


def test_many_failures_are_not_drawn_again():
    results = [{"index": i, "success": False, "error": BUSY} for i in range(1, 9)]
    drawn, notes = Mock(side_effect=AssertionError("描き直さない")), []
    assert generator.redo_brief_failures(results, rows(8), drawn, notes.append) == results
    assert "自動の描き直しは行いません" in notes[0]


def test_stopping_during_the_wait_does_not_draw_again(monkeypatch):
    def stopped(seconds, check=None):
        raise JobCancelled()
    monkeypatch.setattr(generator, "wait_or_cancel", stopped)
    results = [{"index": 1, "success": False, "error": BUSY}]
    drawn = Mock(side_effect=AssertionError("描き直さない"))
    assert generator.redo_brief_failures(results, rows(1), drawn, None, lambda: None) == results


def test_nothing_drawn_is_an_error_with_the_reason(studio):
    studio.use(lambda output, attempt: (False, "insufficient_quota: " + QUOTA))
    job_id, state, items = studio.finished(studio.start())
    assert state["status"] == "error"
    assert "1枚も作れませんでした" in state["message"] and "利用の上限（料金か1日の回数）" in state["message"]
    assert "Error code" not in state["message"]
    plan = studio.client.get(f"/api/retry-missing/{job_id}").json
    assert plan["enabled"] and plan["count"] == 5


def test_screen_shows_plain_words_and_keeps_the_original(studio):
    studio.use(lambda output, attempt: (False, POLICY) if output.name == "diagram_001.png" else (png(output), (True, ""))[1])
    job_id, _, items = studio.finished(studio.start())
    assert items[0]["error"].startswith("画像AIの安全の決まりに触れたため")
    assert "rejected by the safety system" in items[0]["error_detail"]
    assert "content policy blocked" in load_json(studio.root / job_id / "images_progress.json")["items"][0]["error"]


@pytest.mark.parametrize("raw,expected", [
    (BUSY, "混み合っている"), (QUOTA, "料金"), (POLICY, "安全の決まり"), ("invalid API key: x", "設定"),
    ("429 RESOURCE_EXHAUSTED: Quota exceeded for metric GenerateRequestsPerDayPerProjectPerModel", "1日の回数"),
    ("429 RESOURCE_EXHAUSTED: Your prepayment credits are depleted", "料金"),
    ("HTTPSConnectionPool: Read timed out", "時間内"), ("no image in response", "絵を返しませんでした"),
    ("Error code: 503 - overloaded", "通信が途切れました"), ("something odd", "もう一度"),
    ("左右反転に失敗: cannot identify image file", "左右反転できませんでした"), ("画像の保存先を確認できません", "画像の保存先を確認できません")])
def test_reasons_are_short_japanese(raw, expected):
    text = image_errors.plain(raw)
    assert expected in text and "Error" not in text and "cannot" not in text


# ===== 原稿の読み取り・図の設計 =====
def test_silent_ai_stops_before_the_image_ai(studio, monkeypatch):
    monkeypatch.setattr(pipeline, "generate_all_prompts", prompter.generate_all_prompts)
    asked = Mock(side_effect=SubscriptionUnavailable("worker offline"))
    monkeypatch.setattr(prompter, "claude_query", asked)
    _, state, _ = studio.finished(studio.start())
    assert state["status"] == "error" and state["message"] == pipeline.AI_STOPPED
    assert studio.calls == []


def design_reply(numbers):
    return "[" + ",".join(f'{{"index": {n}, "prompt": "designed {n}"}}' for n in numbers) + "]"


def test_missing_designs_are_asked_once_more(monkeypatch):
    replies = iter([design_reply([1, 2, 4]), design_reply([3])])
    asked = Mock(side_effect=lambda *a, **k: next(replies))
    monkeypatch.setattr(prompter, "claude_query", asked)
    result = prompter.generate_all_prompts(object(), rows(4), "題", max_workers=1)
    assert asked.call_count == 2
    assert [r["index"] for r in result] == [1, 2, 3, 4]
    assert all("designed" in r["prompt"] and not r.get("fallback") for r in result)


def test_a_few_missing_designs_are_marked_on_the_screen(studio, monkeypatch):
    monkeypatch.setattr(pipeline, "generate_all_prompts", prompter.generate_all_prompts)
    replies = iter([design_reply([1, 2, 3, 4]), design_reply([])])
    monkeypatch.setattr(prompter, "claude_query", lambda *a, **k: next(replies))
    _, state, items = studio.finished(studio.start())
    assert state["status"] == "completed" and len(studio.calls) == 5
    assert [bool(i.get("fallback")) for i in items] == [False] * 4 + [True]
    assert generator.FALLBACK_NOTE in items[4]["notes"]


def test_mostly_missing_designs_stop_before_the_image_ai(studio, monkeypatch):
    monkeypatch.setattr(pipeline, "generate_all_prompts", prompter.generate_all_prompts)
    monkeypatch.setattr(prompter, "claude_query", lambda *a, **k: design_reply([1]))
    _, state, _ = studio.finished(studio.start())
    assert state["status"] == "error" and "画像の料金はかかっていません" in state["message"]
    assert studio.calls == []


def test_numbers_returned_as_text_still_match_their_items(monkeypatch):
    """AI が "1" のように文字で返すと、全部の設計を捨てて、抜粋だけの簡単な指示で描いていた。"""
    asked = Mock(return_value='[{"index": "1", "prompt": "designed 1"}, {"index": " 2 ", "prompt": "designed 2"}]')
    monkeypatch.setattr(prompter, "claude_query", asked)
    result = prompter.generate_all_prompts(object(), rows(2), "題", max_workers=1)
    assert [(r["index"], r["prompt"]) for r in result] == [(1, "designed 1"), (2, "designed 2")]
    assert asked.call_count == 1


@pytest.mark.parametrize("empty", ['"prompt": ""', '"prompt": "  "', '"prompt": null', '"variants": [{"variant": "a", "prompt": ""}]', '"variants": {}'])
def test_an_empty_design_is_asked_once_more(monkeypatch, empty):
    replies = iter([f'[{{"index": 1, {empty}}}, {{"index": 2, "prompt": "designed 2"}}]', design_reply([1])])
    asked = Mock(side_effect=lambda *a, **k: next(replies))
    monkeypatch.setattr(prompter, "claude_query", asked)
    result = prompter.generate_all_prompts(object(), rows(2), "題", max_workers=1)
    assert asked.call_count == 2
    assert [r["prompt"] for r in result] == ["designed 1", "designed 2"]


def test_a_map_from_data_needs_a_map_spec(monkeypatch):
    """実データの地図は、英文の指示では描けない。国の指定が返らなければ頼み直し、それでも無ければ別の種類で描く。"""
    figure, item = rows(2)
    item["type"] = "map"
    english = '[{"index": 1, "prompt": "designed 1"}, {"index": 2, "type": "map", "prompt": "a map of Japan"}]'
    spec = '[{"index": 2, "type": "map", "map_spec": {"focus": ["JPN"]}}]'

    def design(place, *replies):
        monkeypatch.setattr(prompter, "claude_query", Mock(side_effect=replies))
        return prompter.generate_all_prompts(object(), [figure, place], "題", max_workers=1, map_mode="data")[1]
    drawn = design(item, english, spec)
    assert drawn["map_spec"] == {"focus": ["JPN"]} and not drawn.get("fallback")
    for alternative, expected in [("diagram", "diagram"), (None, "illustration")]:
        other = design({**item, **({"map_alt": alternative} if alternative else {})}, english, "[]")
        assert other["fallback"] and other["type"] == expected


def extract(monkeypatch, *replies, target=6):
    queue = iter(replies)

    def reply(*args, **kwargs):
        value = next(queue)
        if isinstance(value, Exception):
            raise value
        return value
    monkeypatch.setattr(extractor, "claude_query", reply)
    return extractor.extract_visual_points(object(), SCRIPT, {"title": "題", "sections": ["第1章"]}, target)


def points(*numbers):
    return "[" + ",".join(f'{{"index": {n}, "excerpt": "抜粋{n}", "type": "diagram", "keypoint": "要点"}}' for n in numbers) + "]"


def test_extraction_continues_when_only_the_supplement_fails(monkeypatch):
    found = extract(monkeypatch, points(1, 2, 3), SubscriptionUnavailable("busy"))
    assert [f["excerpt"] for f in found] == ["抜粋1", "抜粋2", "抜粋3"]  # 題名だけの項目で埋めない


def test_extraction_stops_when_less_than_half_was_found_and_the_ai_is_gone(monkeypatch):
    with pytest.raises(SubscriptionUnavailable):
        extract(monkeypatch, points(1, 2), SubscriptionUnavailable("offline"))
    found = extract(monkeypatch, points(1, 2), "[]", "[]", "[]")  # AI は答えていて、原稿にこれだけしか無い
    assert len(found) == 2


def test_the_ending_tells_when_fewer_points_were_found_than_asked(studio):
    _, state, _ = studio.finished(studio.start(target_count="20"))
    assert "成功 5 / 5 枚。頼んだ20箇所のうち、原稿から抜き出せたのは5箇所でした。" in state["message"]
    _, state, _ = studio.finished(studio.start())
    assert state["status"] == "completed" and "頼んだ" not in state["message"]


def test_extraction_with_nothing_usable_stops(monkeypatch):
    with pytest.raises(RuntimeError, match="画像の料金はかかっていません"):
        extract(monkeypatch, '[{"index": 1, "excerpt": ""}]', "[]", "[]", "[]")


# ===== 開始 =====
@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "cp932", "utf-16"])
def test_old_text_files_are_read_correctly(client, tmp_path, monkeypatch, encoding):
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-only")
    use_threads(monkeypatch, service, Parked)
    response = start(client, manuscript_text="", manuscript_file=(io.BytesIO(SCRIPT.encode(encoding)), "原稿.txt"))
    assert response.status_code == 200
    assert (tmp_path / response.json["job_id"] / "manuscript.txt").read_text(encoding="utf-8") == SCRIPT


@pytest.mark.parametrize("raw", [b"\x80\xff\x00\xa0" * 200, b"PK\x03\x04" + bytes(range(256)) * 4])
def test_unreadable_files_are_refused(client, tmp_path, monkeypatch, raw):
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-only")
    use_threads(monkeypatch, service, Parked)
    response = start(client, manuscript_text="", manuscript_file=(io.BytesIO(raw), "原稿.docx"))
    assert response.status_code == 400 and "文字を読めませんでした" in response.json["error"]
    assert [d for d in tmp_path.iterdir() if d.is_dir()] == []


def test_a_slightly_broken_utf8_file_is_still_read():
    assert decode_text(SCRIPT.encode("utf-8")[:-1]) == SCRIPT[:-1]  # 末尾の1文字だけ欠けている


def test_pressing_start_again_opens_the_same_job(client, tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-only")
    use_threads(monkeypatch, service, Parked)
    first = start(client, start_key="same-key-0001").json
    again = start(client, start_key="same-key-0001").json
    assert again["job_id"] == first["job_id"] and again["repeated"]
    service._STARTED.clear()  # 再起動した後も、回の記録から分かる
    assert start(client, start_key="same-key-0001").json["job_id"] == first["job_id"]
    assert start(client, start_key="another-key-1").json["job_id"] != first["job_id"]
    assert len({start(client).json["job_id"] for _ in range(2)}) == 2  # 番号の無い古い画面は、今までどおり


@pytest.mark.parametrize("status", ["error", "cancelled", "interrupted"])
def test_a_stopped_job_is_not_reopened(client, tmp_path, monkeypatch, status):
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-only")
    use_threads(monkeypatch, service, Parked)
    first = start(client, start_key="same-key-0001").json["job_id"]
    service._jobs.clear()
    save_json(tmp_path / first / "job.json", {**load_json(tmp_path / first / "job.json"), "status": status})
    assert start(client, start_key="same-key-0001").json["job_id"] != first


def test_a_job_whose_record_was_never_written_is_not_reopened(client, tmp_path, monkeypatch):
    """回の記録だけ書けずに断られた後、同じ番号で押すと、始まっていない回の画面が開いていた。"""
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-only")
    use_threads(monkeypatch, service, Parked)
    first = start(client, start_key="same-key-0001").json["job_id"]
    service._jobs.clear()
    (tmp_path / first / "job.json").unlink()
    again = start(client, start_key="same-key-0001").json
    assert again["job_id"] != first and not again.get("repeated")


def test_the_same_request_in_flight_is_not_started_twice(client, tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-only")
    use_threads(monkeypatch, service, Parked)
    inside = []
    original = service._start_job

    def slow(key):
        inside.append(start(client, start_key="same-key-0001"))
        return original(key)
    monkeypatch.setattr(service, "_start_job", slow)
    with client.session_transaction() as session:
        session["authenticated"] = True
    assert start(client, start_key="same-key-0001").status_code == 200
    assert inside[0].status_code == 409 and "受け付けている途中" in inside[0].json["error"]


def test_a_refused_start_can_be_pressed_again(client, tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-only")
    use_threads(monkeypatch, service, Parked)
    assert start(client, start_key="same-key-0001", manuscript_text="短い").status_code == 400
    assert start(client, start_key="same-key-0001").status_code == 200


# ===== 採用・手直しの記録 =====
@pytest.fixture
def saved(client, tmp_path):
    root = tmp_path / JOB
    for number in (1, 2):
        png(root / f"images/diagram_00{number}.png")
    save_json(root / "job.json", {"status": "completed"})
    return root


def adopt(client, name, adopted=True):
    return client.post(f"/api/adopt/{JOB}", json={"filename": name, "adopted": adopted, "group": 1})


@pytest.mark.parametrize("broken", ['{"version": 1, "adopted": {"diagram_0', "[]", '{"version": 1, "adopted": []}'])
def test_unreadable_adoption_is_never_overwritten(client, saved, broken):
    (saved / "adoption.json").write_text(broken, encoding="utf-8")
    response = adopt(client, "diagram_001.png")
    assert response.status_code >= 400 and "記録を読めません" in response.json["error"]
    assert (saved / "adoption.json").read_text(encoding="utf-8") == broken


def test_adoption_waits_out_a_moment_of_unreadable_storage(client, saved, monkeypatch):
    assert adopt(client, "diagram_001.png").status_code == 200
    real, failures = Path.read_text, [OSError("temporarily unavailable")]

    def read(self, *args, **kwargs):
        if self.name == "adoption.json" and failures:
            raise failures.pop()
        return real(self, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", read)
    assert sorted(adopt(client, "diagram_002.png").json["adopted"]) == ["diagram_001.png", "diagram_002.png"]


def test_adoption_and_edits_always_arrive_together(client, saved):
    """採用だけを返すと、ほかの人が直してその版を採用したことを、画面が知らないままになる。"""
    first = client.post(f"/api/edit/{JOB}", json={"source": "diagram_001.png", "action": "flip"}).json
    assert first["adopted"] == [] and [e["output"] for e in first["edits"]] == ["diagram_001__e1.png"]
    adopt(client, "diagram_001__e1.png")
    answer = adopt(client, "diagram_002.png").json
    assert answer["adopted"] == ["diagram_001__e1.png", "diagram_002.png"]
    assert [e["output"] for e in answer["edits"]] == ["diagram_001__e1.png"]
    assert sorted(answer["adopted_at"]) == answer["adopted"]
    assert answer["adopted_at"]["diagram_001__e1.png"] >= answer["edits"][0]["finished_at"]
    assert client.get(f"/api/edits/{JOB}").json == answer
    shown = client.get(f"/api/items/{JOB}").json
    assert {key: shown[key] for key in answer} == answer


@pytest.mark.parametrize("broken", ['{"version": 1, "edits": ["x", null, 3]}', '{"version": 1, "edits": {"a": 1}}',
                                    '{"version": 1, "edits": null}', '{"edits": [[]]}', "[1]", '"x"'])
def test_a_broken_edit_record_does_not_close_the_list(client, saved, broken):
    (saved / "edits.json").write_text(broken, encoding="utf-8")
    assert client.get(f"/api/items/{JOB}").json["edits"] == []
    assert client.get(f"/api/edits/{JOB}").json["edits"] == []
    assert adopt(client, "diagram_001.png").status_code == 200


def test_a_click_waits_for_another_persons_save(client, saved):
    """鍵は全部の回で1つ。同じ瞬間に当たっただけで「保存データの整理中です」と断られていた。"""
    with client.session_transaction() as session:
        session.update(authenticated=True, cancel_csrf="fixture-csrf")
    for send in (lambda: client.post(f"/api/selection/{JOB}", json={"filename": "diagram_001.png", "needed": True},
                                     headers={"X-CSRF-Token": "fixture-csrf"}),
                 lambda: client.post(f"/api/edit/{JOB}", json={"source": "diagram_001.png", "action": "flip"})):
        lock = retention._acquire_lock(saved.parent)
        threading.Timer(0.3, lock.unlink).start()
        assert send().status_code == 200
    held = retention._acquire_lock(saved.parent)
    assert retention.wait_lock(saved.parent, 0.1) is None  # 整理が続いている間は、待ち続けずに断る
    held.unlink()


def test_flip_answers_at_once_even_when_every_slot_is_taken(client, saved):
    held = [image_resources.image_task_now() for _ in range(image_resources.IMAGE_TASK_LIMIT)]
    assert all(held) and image_resources.image_task_now() is None
    try:
        answer = client.post(f"/api/edit/{JOB}", json={"source": "diagram_001.png", "action": "flip"}).json
        assert answer["edit"]["status"] == "queued"
        assert image_edit.running_edits() == 1
    finally:
        for slot in held:
            with slot:
                pass
    for thread in [t for t in threading.enumerate() if t.name.startswith("zukai-edit-")]:
        thread.join(10)
    assert image_edit.running_edits() == 0
    assert image_edit.load_edits(saved)[0]["status"] == "ok"
    assert (saved / "images/diagram_001__e1.png").is_file()


def test_flip_is_finished_in_the_answer_when_a_slot_is_free(client, saved):
    answer = client.post(f"/api/edit/{JOB}", json={"source": "diagram_001.png", "action": "flip"}).json
    assert answer["edit"]["status"] == "ok" and image_edit.running_edits() == 0


def test_an_edit_whose_ending_was_not_saved_does_not_stay_running(client, saved, monkeypatch):
    write, failing = image_edit._write, []

    def flaky(path, data):
        if failing and any(e.get("status") == "ok" for e in data.get("edits", [])):
            raise OSError(errno.ENOSPC, "No space left on device")
        write(path, data)
    monkeypatch.setattr(image_edit, "_write", flaky)
    failing.append(True)
    answer = client.post(f"/api/edit/{JOB}", json={"source": "diagram_001.png", "action": "flip"}).json
    assert answer["edit"]["status"] == "ok"
    assert load_json(saved / "edits.json")["edits"][0]["status"] == "running"  # 書けていない
    assert client.get(f"/api/items/{JOB}").json["edits"][0]["status"] == "ok"  # 画面には終わりを出す
    failing.clear()
    client.post(f"/api/edit/{JOB}", json={"source": "diagram_002.png", "action": "flip"})
    assert [e["status"] for e in load_json(saved / "edits.json")["edits"]] == ["ok", "ok"]  # 次に書けた時に直る


def test_failed_edit_reason_is_plain_on_the_screen(client, saved, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-only")
    monkeypatch.setattr(generator, "_sync_edit_image_openai", lambda *a, **k: (False, BUSY))
    use_threads(monkeypatch, image_edit, Inline)
    edits = client.post(f"/api/edit/{JOB}", json={"source": "diagram_001.png", "action": "remove_text"}).json["edits"]
    assert "混み合っている" in edits[0]["error"] and "429" in edits[0]["error_detail"]


def test_broken_image_from_the_ai_is_not_reported_as_a_storage_problem(tmp_path):
    whole = io.BytesIO()
    Image.effect_noise((400, 300), 60).convert("RGB").save(whole, format="PNG")
    broken = base64.b64encode(whole.getvalue()[: len(whole.getvalue()) // 2]).decode()
    answer = SimpleNamespace(data=[SimpleNamespace(b64_json=broken, url=None)])
    fake = SimpleNamespace(images=SimpleNamespace(generate=Mock(return_value=answer)))
    ok, error = generator._sync_generate_image_openai(fake, "prompt", tmp_path / "out.png", attempts=1)
    assert not ok and "保存" not in image_errors.plain(error)


def test_version_tells_how_full_the_storage_is(client, tmp_path):
    save_json(tmp_path / service.retention.STATE_NAME, {"usage_ratio": 0.73, "at": "2026-12-24T01:00:00", "warning": "x"})
    storage = service.app.test_client().get("/version").json["image_storage"]
    assert (storage["usage_ratio"], storage["measured_at"]) == (0.73, "2026-12-24T01:00:00")
    # 見張りは、いまの空きと「ここを切ると頼む前に断る」線を見て、あと何日かを出す
    assert 0 < storage["free_bytes"] <= storage["total_bytes"]
    assert storage["stops_below_bytes"] == service.storage_space.RESERVE_BYTES


def test_version_still_answers_when_the_storage_cannot_be_read(client, monkeypatch):
    def broken(_root):
        raise OSError("no such device")
    monkeypatch.setattr(service.storage_space.shutil, "disk_usage", broken)
    answer = service.app.test_client().get("/version")
    assert answer.status_code == 200 and "free_bytes" not in answer.json["image_storage"]
