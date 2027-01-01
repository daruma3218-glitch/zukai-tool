import io
import json
import threading
import time
from unittest.mock import Mock
from types import SimpleNamespace

import pytest

from deploy_guard import CONTROL_PATH, DeployGuard, signature

SHA = "a" * 40


@pytest.fixture
def guard(tmp_path):
    def app(env, start):
        start("200 OK", [])
        return [b"ok"]
    return DeployGuard(app, tmp_path, "test-only", "b" * 40, "old",
                       Mock(return_value=False), hook="test-hook", clock=lambda: 1000,
                       trigger=Mock())


def request(guard, method="POST", path="/start", **extra):
    statuses = []
    body = b"".join(guard({"REQUEST_METHOD": method, "PATH_INFO": path, **extra},
                         lambda status, headers: statuses.append(status)))
    return statuses[0], body


def test_signed_control_rejects_password_session_and_stale_requests(guard):
    body = json.dumps({"target": SHA}).encode()
    for stamp, secret in [(1000, "wrong"), (900, "test-only")]:
        status, _ = request(guard, path=CONTROL_PATH, CONTENT_LENGTH=str(len(body)),
            **{"wsgi.input": io.BytesIO(body), "HTTP_X_DEPLOY_TIME": str(stamp),
               "HTTP_X_DEPLOY_SIGNATURE": signature(secret, stamp, body)})
        assert status == "403 Forbidden"
    assert not guard.file.exists()
    status, result = request(guard, path=CONTROL_PATH, CONTENT_LENGTH=str(len(body)),
        **{"wsgi.input": io.BytesIO(body), "HTTP_X_DEPLOY_TIME": "1000",
           "HTTP_X_DEPLOY_SIGNATURE": signature("test-only", "1000", body)})
    assert status == "200 OK"
    assert json.loads(result)["ready"]


def test_idle_is_sealed_until_matching_replacement(guard):
    assert guard.drain(SHA)["ready"]
    assert request(guard)[0] == "503 Service Unavailable"
    assert request(guard, "GET")[0] == "200 OK"
    assert request(guard, path="/login")[0] == "200 OK"
    # Old worker restart or rollback must not reopen production accidentally.
    for commit, instance in [(SHA, "old"), ("b" * 40, "new")]:
        DeployGuard(guard.application, guard.root, "test-only", commit, instance, lambda: False)
        assert guard.file.exists()
    DeployGuard(guard.application, guard.root, "test-only", SHA, "new", lambda: False)
    assert not guard.file.exists()


def test_waiting_deploy_allows_cancel_but_sealed_deploy_does_not(guard):
    guard.jobs_busy.return_value = True
    guard.drain(SHA)
    assert request(guard)[0] == "503 Service Unavailable"
    assert request(guard, path="/api/cancel/20261004_100000_abcdef")[0] == "200 OK"
    assert request(guard, path="/api/cancel/../escape")[0] == "503 Service Unavailable"
    assert guard.writes == 0
    guard.jobs_busy.return_value = False
    guard.drain(SHA)
    assert request(guard, path="/api/cancel/20261004_100000_abcdef")[0] == "503 Service Unavailable"


def installed(tmp_path, monkeypatch, **extra):
    from deploy_guard import install
    monkeypatch.setenv("SECRET_KEY", "test-only")
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)
    module = SimpleNamespace(app=Mock(), _jobs_lock=threading.RLock(), _jobs={}, _active_jobs=set(),
                             OUTPUT_DIR=tmp_path / "output", _run_pipeline_thread=Mock(), **extra)
    module.OUTPUT_DIR.mkdir()
    return module, install(module, tmp_path)


def test_completed_job_with_running_image_edit_still_blocks_deploy(tmp_path, monkeypatch):
    import image_edit
    monkeypatch.setattr(image_edit, "_LIVE", set())
    module, guard = installed(tmp_path, monkeypatch)
    assert not guard._busy()
    image_edit._LIVE.add("edit")  # 終わった回の画像を、いま直している
    assert guard._busy()
    image_edit._LIVE.clear()
    module._active_jobs.add("20261004_100000")
    assert guard._busy()
    module._active_jobs.clear()
    assert not guard._busy()


@pytest.mark.parametrize("name,text", [
    ("job.json", json.dumps({"status": "running"})), ("job.json", "{broken"),
    ("edits.json", json.dumps({"edits": [{"status": "queued"}, {"status": "running"}]})), ("edits.json", "{broken")])
def test_leftover_records_do_not_keep_the_update_waiting(tmp_path, monkeypatch, name, text):
    # 前のプロセスが残した「作成中」や読めない記録が1つあるだけで、更新が始まらず受付も止まったままだった
    import image_edit
    monkeypatch.setattr(image_edit, "_LIVE", set())
    module, guard = installed(tmp_path, monkeypatch)
    job = module.OUTPUT_DIR / "20261004_100000"
    job.mkdir()
    (job / name).write_text(text, encoding="utf-8")
    assert guard.drain(SHA)["ready"]


def test_generation_waits_without_render_timeout_then_retries_once(guard):
    guard.jobs_busy.return_value = True
    assert not guard.drain(SHA)["ready"]
    guard.clock = lambda: 10000  # Longer than Render's 30-minute pre-deploy limit.
    guard.tick()
    guard.trigger.assert_not_called()
    guard.jobs_busy.return_value = False
    guard.tick()
    guard.tick()
    guard.trigger.assert_called_once_with("test-hook")
    assert guard._read()["phase"] == "sealed"
    assert request(guard)[0] == "503 Service Unavailable"


def test_missing_retry_thread_is_counted_until_it_returns(tmp_path, monkeypatch):
    import image_edit
    monkeypatch.setattr(image_edit, "_LIVE", set())
    observations = []
    def retry():
        observations.append(guard._busy())
    module, guard = installed(tmp_path, monkeypatch, _run_missing_thread=retry)
    module._run_missing_thread()
    assert observations == [True]
    assert not guard._busy()


def test_synchronous_regeneration_and_background_tail_are_protected(guard):
    entered, release = threading.Event(), threading.Event()
    def app(env, start):
        entered.set()
        assert release.wait(5)
        start("200 OK", [])
        return [b"ok"]
    guard.application = app
    worker = threading.Thread(target=lambda: request(guard))
    worker.start()
    assert entered.wait(5)
    assert not guard.drain(SHA)["ready"]
    release.set()
    worker.join(5)
    assert not worker.is_alive()
    entered.clear()
    release.clear()
    @guard.background_task
    def pipeline_tail():
        entered.set()
        assert release.wait(5)
    worker = threading.Thread(target=pipeline_tail)
    worker.start()
    assert entered.wait(5)
    assert not guard.drain(SHA)["ready"]
    release.set()
    worker.join(5)
    assert guard.drain(SHA)["ready"]


def test_job_io_errors_and_invalid_state_fail_closed(guard):
    guard.jobs_busy.side_effect = ValueError("partial JSON write")
    assert not guard.drain(SHA)["ready"]
    guard.file.write_text("{incomplete", encoding="utf-8")
    assert request(guard)[0] == "503 Service Unavailable"
    assert not guard.drain(SHA)["ready"]


def test_failed_hook_is_bounded_and_never_reopens_writes(guard):
    guard.jobs_busy.return_value = True
    guard.drain(SHA)
    guard.jobs_busy.return_value = False
    guard.trigger.side_effect = RuntimeError("sensitive hook must not be logged")
    for now in [1100, 2000, 3000, 4000]:
        guard.clock = lambda: now
        guard.tick()
    assert guard.trigger.call_count == 3
    assert guard._read()["phase"] == "error"
    assert request(guard)[0] == "503 Service Unavailable"


def test_newer_successful_build_replaces_pending_commit(guard):
    guard.jobs_busy.return_value = True
    guard.drain(SHA)
    guard.jobs_busy.return_value = False
    newer = "c" * 40
    assert guard.drain(newer)["ready"]
    assert guard._read()["target"] == newer


def test_iteration_error_releases_request_counter(guard):
    def app(env, start):
        raise RuntimeError("handler failed")
    guard.application = app
    with pytest.raises(RuntimeError):
        request(guard)
    assert guard.writes == 0


def test_predeploy_fails_closed_on_endpoint_error(monkeypatch):
    import urllib.request
    from deploy_guard import predeploy
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://example.onrender.com")
    monkeypatch.setenv("RENDER_GIT_COMMIT", SHA)
    monkeypatch.setenv("SECRET_KEY", "test-only")
    opener = Mock()
    opener.open.side_effect = OSError("no network")
    monkeypatch.setattr(urllib.request, "build_opener", lambda *args: opener)
    with pytest.raises(SystemExit, match="keeping existing instance"):
        predeploy()


class RunningServer:
    """Pre-Deploy から見た、いま動いているサーバー。聞かれるたびに、本物の DeployGuard の入口へ渡す。"""

    def __init__(self, monkeypatch, guard, ends_at, offline=()):
        import urllib.request
        self.guard, self.ends_at, self.offline, self.now, self.asked = guard, ends_at, set(offline), 1000, []
        guard.clock = lambda: self.now
        guard.jobs_busy.side_effect = lambda: self.now < self.ends_at
        monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://example.onrender.com")
        monkeypatch.setenv("RENDER_GIT_COMMIT", SHA)
        monkeypatch.setenv("SECRET_KEY", "test-only")
        monkeypatch.setattr(urllib.request, "build_opener", lambda *args: self)

    def open(self, sent, timeout):
        self.asked.append(self.now)
        if len(self.asked) in self.offline:
            raise OSError("no network")
        status, body = request(self.guard, path=CONTROL_PATH, CONTENT_LENGTH=str(len(sent.data)),
            **{"wsgi.input": io.BytesIO(sent.data), "HTTP_X_DEPLOY_TIME": sent.headers["X-deploy-time"],
               "HTTP_X_DEPLOY_SIGNATURE": sent.headers["X-deploy-signature"]})
        assert status == "200 OK"  # 署名は1分で切れる。待っている間も、毎回通ること
        return io.BytesIO(body)

    def sleep(self, seconds):  # 待つ間も、動いている方の見張りは15秒ごとに回っている
        self.now += seconds
        self.guard.tick()

    def predeploy(self):
        from deploy_guard import predeploy
        predeploy(clock=lambda: self.now, sleep=self.sleep)


def test_predeploy_waits_for_short_work_instead_of_failing(monkeypatch, guard):
    """2027-01-01 10:41 の失敗メール：1〜2分で終わる作業に当たっただけで、入れ替えを失敗にしていた。"""
    server = RunningServer(monkeypatch, guard, ends_at=1000 + 135, offline={3})
    server.predeploy()
    assert server.asked[0] == 1000 and 1135 <= server.asked[-1] <= 1150
    assert guard._read()["phase"] == "sealed"
    guard.trigger.assert_not_called()  # 待っている間に、動いている方がもう1つの入れ替えを頼まない


def test_predeploy_gives_up_on_long_work_and_the_server_retries_once(monkeypatch, guard):
    from deploy_guard import PREDEPLOY_WAIT_SECONDS
    server = RunningServer(monkeypatch, guard, ends_at=1000 + 1800)
    with pytest.raises(SystemExit, match="postponed: automatic retry"):
        server.predeploy()
    assert server.asked[-1] - 1000 == PREDEPLOY_WAIT_SECONDS <= 600  # Render の中で長く待たない
    guard.trigger.assert_not_called()
    server.now = 2800
    guard.tick()
    guard.tick()
    guard.trigger.assert_called_once_with("test-hook")


def test_predeploy_does_not_wait_for_what_only_a_person_can_fix(monkeypatch, guard):
    guard.file.write_text("broken", encoding="utf-8")
    server = RunningServer(monkeypatch, guard, ends_at=0)
    with pytest.raises(SystemExit, match="operator review required"):
        server.predeploy()
    assert len(server.asked) == 1


def test_predeploy_stops_at_once_when_the_server_never_answered(monkeypatch, guard):
    server = RunningServer(monkeypatch, guard, ends_at=0, offline={1})
    with pytest.raises(SystemExit, match="keeping existing instance"):
        server.predeploy()
    assert len(server.asked) == 1 and not guard.file.exists()


@pytest.mark.parametrize("status", [200, 202])
def test_hook_accepts_started_or_queued_without_ref(monkeypatch, status):
    import urllib.request
    from deploy_guard import call_hook
    response = Mock(status=status)
    opener = Mock()
    opener.open.return_value.__enter__ = Mock(return_value=response)
    opener.open.return_value.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *args: opener)
    call_hook("https://api.render.com/deploy/srv-test?key=fixture")
    with pytest.raises(ValueError):
        call_hook("https://api.render.com/deploy/srv-test?key=fixture&ref=" + SHA)


# ----- 入れ替えを待っている間・受付を止めた後（2026-12-24） -----
def refused(guard, **extra):
    status, body = request(guard, **extra)
    return json.loads(body)["error"] if status == "503 Service Unavailable" else None


def test_short_saves_continue_while_waiting_for_a_running_generation(guard):
    guard.jobs_busy.return_value = True
    guard.generating = Mock(return_value=True)
    guard.drain(SHA)
    job = "20261004_100000_abcdef"
    for path in (f"/api/cancel/{job}", f"/api/adopt/{job}", f"/api/selection/{job}", f"/production-history/{job}", f"/api/edit/{job}"):
        assert refused(guard, path=path) is None, path
    for path in ("/start", f"/api/retry-missing/{job}", f"/api/adopt/{job}/more", "/api/adopt/", f"/delete/{job}"):
        assert "更新を準備しています" in refused(guard, path=path), path
    assert refused(guard, method="DELETE", path=f"/api/adopt/{job}")
    # 生成が終わった後まで1枚の手直しを受け続けると、入れ替えがいつまでも始まらない
    guard.generating.return_value = False
    assert refused(guard, path=f"/api/edit/{job}")
    assert refused(guard, path=f"/api/adopt/{job}") is None


def test_edits_are_taken_a_few_at_a_time_while_waiting(tmp_path, monkeypatch):
    """別の種類の作り直しを30件まとめて頼まれると、生成が終わった後もその全部を待ち、更新が始まらなかった。"""
    import image_edit
    monkeypatch.setattr(image_edit, "_LIVE", {"e1", "e2", "e3"})
    module, guard = installed(tmp_path, monkeypatch)
    module.app.side_effect = lambda env, start: (start("200 OK", []), [b"ok"])[1]
    module._active_jobs.add("20261004_100000")
    guard.drain(SHA)
    job = "20261004_100000_abcdef"
    assert refused(guard, path=f"/api/edit/{job}") is None
    image_edit._LIVE.add("e4")
    assert "手直しを4件ずつ受け付けています" in refused(guard, path=f"/api/edit/{job}")
    assert refused(guard, path=f"/api/adopt/{job}") is None
    image_edit._LIVE.discard("e1")
    assert refused(guard, path=f"/api/edit/{job}") is None


def test_each_stage_tells_people_what_to_expect(guard):
    guard.drain(SHA)
    assert "新しい版に入れ替えています" in refused(guard, path="/api/adopt/20261004_100000_abcdef")
    state = guard._read()
    guard._save({**state, "phase": "error"})
    assert "自動で元に戻ります" in refused(guard)


@pytest.mark.parametrize("phase", ["sealed", "error"])
def test_intake_reopens_when_the_replacement_never_comes(guard, phase):
    guard.drain(SHA)
    guard._save({**guard._read(), "phase": phase})
    guard.clock = lambda: 1000 + 30 * 60
    guard.tick()
    assert refused(guard)
    guard.clock = lambda: 1000 + 30 * 60 + 1
    guard.tick()
    assert refused(guard) is None
    # 遅れて来た入れ替えは、もう一度ここへ聞きに来る。動いている仕事があれば待たせる
    guard.jobs_busy.return_value = True
    assert not guard.drain(SHA)["ready"]


def test_unreadable_state_also_reopens(guard):
    guard.file.write_text("{incomplete", encoding="utf-8")
    written = guard.file.stat().st_mtime
    guard.clock = lambda: written + 60
    guard.tick()
    assert refused(guard)
    guard.clock = lambda: written + 30 * 60 + 1
    guard.tick()
    assert refused(guard) is None


def test_waiting_reopens_only_without_a_way_to_retry(guard):
    guard.jobs_busy.return_value = True
    guard.drain(SHA)
    guard.clock = lambda: 1000 + 3 * 60 * 60
    guard.tick()
    assert guard._read()["phase"] == "waiting"  # 生成が終わりしだい、自分で入れ替えを頼む
    guard.hook = ""
    guard.tick()
    assert guard._read() is None
