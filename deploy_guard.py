"""Drain generation before Render replaces this single-worker service.

Only Render, using the existing server-side SECRET_KEY, can request a drain.
No project data or credentials are returned by the control endpoint.
"""
import functools
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
import urllib.request

CONTROL_PATH = "/_ops/deploy/drain"
# 入れ替えの直前に作業が始まっていた時、Render の側で終わりを待つ長さ。過ぎたら保留で終わり、動いている方が後で出し直す。
# 待つ間も Render のビルド時間を使うので、短い作業（出典の読み込み・1枚の直しなど）が終わる長さまでにする（2027-01-01）
PREDEPLOY_WAIT_SECONDS = 5 * 60
PREDEPLOY_POLL_SECONDS = 10
RETRY_AFTER_SECONDS = 90
MESSAGE = "更新を準備しています。実行中の生成が完了するまで待機し、自動で更新します。保存済みの結果は閲覧・ダウンロードできます。"
SEALED_MESSAGE = "スタジオを新しい版に入れ替えています（5分ほど）。保存済みの内容は見られます。終わってから、もう一度お試しください。"
STUCK_MESSAGE = "更新がうまく進まず、受付を止めています。30分ほどで自動で元に戻ります。急ぐ時は管理者に連絡してください。"
# 入れ替えの直前に受付を止めてから、この時間が過ぎても新しい版に替わらなければ、入れ替えは失敗したとみて受付を開け直す。
# 開け直した後に遅れて入れ替えが来ても、Pre-Deploy がもう一度ここへ聞きに来て、動いている仕事の終わりを待つ
REOPEN_SECONDS = 30 * 60
# 入れ替えを待っている間（ほかの人の生成が終わるまで）も受ける、短く終わる保存と中止。直前（sealed）は全部断る
_JOB = r"[A-Za-z0-9_-]+"
SHORT_SAVES = re.compile(rf"/api/(?:cancel|adopt|selection)/{_JOB}|/production-history/{_JOB}")
ONE_IMAGE = re.compile(rf"/api/edit/{_JOB}")
# 更新を待つ間に、同時に受け持つ手直しの数（全員の合計）。限らないと、別の種類の作り直しを30件まとめて頼まれた時に、
# 生成が終わった後もその全部を待つことになり、更新もほかの人の新しい生成も始まらなかった（2026-12-24）
EDITS_WHILE_WAITING = 4
EDITS_MESSAGE = (f"更新を待っている間は、手直しを{EDITS_WHILE_WAITING}件ずつ受け付けています。"
                 "いま頼んである手直しが終わってから、もう一度押してください。")


def signature(secret, timestamp, body):
    message = b"sentence-deploy-v1\n" + str(timestamp).encode() + b"\n" + body
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def call_hook(url):
    # Never send this credential to a user-selected host or follow redirects.
    from urllib.parse import urlsplit, parse_qs
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.netloc != "api.render.com"
            or not re.fullmatch(r"/deploy/srv-[a-z0-9]+", parsed.path)
            or set(parse_qs(parsed.query)) != {"key"}):
        raise ValueError("Invalid Render deploy hook configuration")
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None
    req = urllib.request.Request(url, data=b"", method="POST")
    with urllib.request.build_opener(NoRedirect).open(req, timeout=20) as response:
        if response.status not in {200, 202}:
            raise RuntimeError("Render did not accept the deployment retry")


class DeployGuard:
    def __init__(self, application, root, secret, commit, instance, jobs_busy,
                 hook="", clock=time.time, trigger=call_hook, generating=lambda: False, editing=lambda: 0):
        self.application = application
        self.root = Path(root)
        self.file = self.root / ".deploy-guard.json"
        self.secret, self.commit, self.instance = secret, commit, instance
        self.jobs_busy, self.hook = jobs_busy, hook
        self.clock, self.trigger = clock, trigger
        self.generating, self.editing = generating, editing
        self.lock = threading.RLock()
        self.writes = self.background = 0
        with self.lock:
            state = self._read()
            if (state and state.get("phase") == "sealed"
                    and state.get("target") == commit
                    and state.get("source_instance") != instance):
                self.file.unlink()

    def _read(self):
        try:
            data = json.loads(self.file.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("phase") not in {"waiting", "sealed", "error"}:
                raise ValueError("Invalid deployment state")
            return data
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            return {"phase": "error", "reason": "unreadable_state"}

    def _save(self, state):
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        os.replace(tmp, self.file)

    def _busy(self):
        if self.writes or self.background:
            return True
        try:
            return self.jobs_busy()
        except Exception:
            # Corrupt/unavailable job metadata must never be treated as idle.
            return True

    def background_task(self, function):
        @functools.wraps(function)
        def wrapped(*args, **kwargs):
            with self.lock:
                self.background += 1
            try:
                return function(*args, **kwargs)
            finally:
                with self.lock:
                    self.background -= 1
        return wrapped

    def drain(self, target):
        with self.lock:
            state = self._read()
            if state and state.get("reason") == "unreadable_state":
                return {"ready": False, "retry": False, "reason": "unreadable_state"}
            if not state or state.get("target") != target:
                state = {"target": target, "phase": "waiting", "attempts": 0,
                         "source_instance": self.instance, "requested_at": self.clock()}
            # Pre-Deploy が問い合わせを続けている間は、こちらから出し直さない（入れ替えが二重に走らないように）
            state["retry_after"] = max(state.get("retry_after", 0), self.clock() + RETRY_AFTER_SECONDS)
            ready = not self._busy()
            if ready:
                state.update(phase="sealed", closed_at=self.clock())
            self._save(state)
            return {"ready": ready, "retry": bool(self.hook), "phase": state["phase"]}

    def _abandoned(self, state):
        """受付を止めたまま、入れ替えが来なくなっているか。

        以前は、受付を止めた後に入れ替えが失敗すると、人が気づいて出し直すまで誰も使えなかった（2026-12-24）。
        """
        if state["phase"] == "waiting":  # 自分で出し直す手段が無い時だけ。有れば、生成が終わりしだい出し直す
            since = None if self.hook else state.get("requested_at")
        elif state.get("reason") == "unreadable_state":  # 記録そのものが読めない時は、最後に書かれた時刻から数える
            try:
                since = self.file.stat().st_mtime
            except OSError:
                since = None
        else:
            since = state.get("closed_at")
        return isinstance(since, (int, float)) and self.clock() - since > REOPEN_SECONDS

    def tick(self):
        with self.lock:
            state = self._read()
            if state and self._abandoned(state):
                self.file.unlink(missing_ok=True)
                logging.error("The update did not arrive after intake was closed; intake reopened on the current version")
                return
            if (not state or state["phase"] != "waiting" or not self.hook
                    or self.clock() < state["retry_after"] or self._busy()):
                return
            # Seal before requesting replacement; never admit a job between
            # the idle check and the platform accepting a deploy.
            state.update(phase="sealed", closed_at=self.clock())
            state["attempts"] += 1
            self._save(state)
        try:
            self.trigger(self.hook)
            logging.info("Generation finished; queued Render deployment retried")
        except Exception:
            # Don't log exception text: network errors can contain hook keys.
            logging.error("Deployment retry failed; existing service remains protected")
            with self.lock:
                current = self._read()
                if current == state:
                    current["phase"] = "waiting" if state["attempts"] < 3 else "error"
                    current["retry_after"] = self.clock() + 120 * state["attempts"]
                    self._save(current)

    def watch(self):
        while True:
            time.sleep(15)
            try:
                self.tick()
            except Exception:
                logging.error("Deployment state check failed; manual inspection required")

    def _refusal(self, state, method, path):
        """入れ替えのために断る理由。受けてよい保存なら空。1枚の手直しは、一括の生成がまだ続いている間に、数件ずつ受ける
        （どのみち入れ替えは始まらない。生成が終わった後まで受けると、入れ替えがいつまでも始まらない）。
        ログイン・送信元・回の有無は、通した先のアプリが確かめる。"""
        if state.get("phase") != "waiting":
            return SEALED_MESSAGE if state.get("phase") == "sealed" else STUCK_MESSAGE
        if method == "POST" and SHORT_SAVES.fullmatch(path):
            return ""
        if method == "POST" and ONE_IMAGE.fullmatch(path) and self.generating():
            return "" if self.editing() < EDITS_WHILE_WAITING else EDITS_MESSAGE
        return MESSAGE

    @staticmethod
    def response(start, code, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        start(code, [("Content-Type", "application/json; charset=utf-8"),
                     ("Content-Length", str(len(body))), ("Cache-Control", "no-store"),
                     ("Retry-After", "30")])
        return [body]

    def __call__(self, environ, start):
        method, path = environ.get("REQUEST_METHOD", "GET"), environ.get("PATH_INFO", "")
        if path == CONTROL_PATH:
            try:
                size = int(environ.get("CONTENT_LENGTH", "0"))
                stamp = environ.get("HTTP_X_DEPLOY_TIME", "")
                if method != "POST" or not 0 < size <= 512 or abs(self.clock() - int(stamp)) > 60:
                    raise ValueError()
                body = environ["wsgi.input"].read(size)
                actual = environ.get("HTTP_X_DEPLOY_SIGNATURE", "")
                if not hmac.compare_digest(signature(self.secret, stamp, body), actual):
                    raise ValueError()
                target = json.loads(body)["target"]
                if not isinstance(target, str) or not re.fullmatch(r"[0-9a-f]{40}", target):
                    raise ValueError()
            except (ValueError, TypeError, KeyError):
                return self.response(start, "403 Forbidden", {"error": "forbidden"})
            return self.response(start, "200 OK", self.drain(target))
        mutation = method not in {"GET", "HEAD", "OPTIONS"} and not (method == "POST" and path == "/login")
        if not mutation:
            return self.application(environ, start)
        with self.lock:
            state = self._read()
            refusal = self._refusal(state, method, path) if state else "" if self.root.is_dir() else MESSAGE
            if refusal:
                return self.response(start, "503 Service Unavailable",
                                     {"ok": False, "code": "deployment_pending", "error": refusal})
            self.writes += 1
        def respond():
            result = None
            try:
                result = self.application(environ, start)
                yield from result
            finally:
                try:
                    if hasattr(result, "close"):
                        result.close()
                finally:
                    with self.lock:
                        self.writes -= 1
        return respond()


def install(module, root):
    import image_edit

    def generating():
        with module._jobs_lock:
            return bool(module._active_jobs)

    def jobs_busy():
        """いま、このプロセスが受け持っている生成か手直しがあるか。

        この本番は1プロセスで、前のプロセスが残した「生成中」は起動の時に「中断」へ直してある。だから保存された
        記録ではなく、動いている仕事そのものを数える。以前は全部の回の記録を読んでいて、読めない記録や書き残した
        「生成中」が1つあるだけで、誰も使っていなくても更新がいつまでも始まらず、受付も止まったままだった（2026-12-24）。
        """
        return generating() or image_edit.running_edits() > 0

    guard = DeployGuard(module.app, root, os.environ["SECRET_KEY"],
                        os.environ.get("RENDER_GIT_COMMIT", "local"),
                        os.environ.get("RENDER_INSTANCE_ID", f"local-{os.getpid()}"),
                        jobs_busy, os.environ.get("RENDER_DEPLOY_HOOK", ""), generating=generating,
                        editing=image_edit.running_edits)
    module._run_pipeline_thread = guard.background_task(module._run_pipeline_thread)
    if hasattr(module, "_run_missing_thread"):
        module._run_missing_thread = guard.background_task(module._run_missing_thread)
    threading.Thread(target=guard.watch, daemon=True, name="deployment-guard").start()
    return guard


def predeploy(*, wait=PREDEPLOY_WAIT_SECONDS, clock=time.time, sleep=time.sleep):
    """Ask the running server to close intake; the running server retries on idle if this attempt gives up.

    作業中なら、短い間だけ聞き直して待つ。以前は1回で保留にしていたので、1〜2分で終わる作業に当たっただけで、
    Render が「Deploy failed」のメールを送り、ビルドからやり直していた（2027-01-01 10:41）。
    """
    from urllib.parse import urlsplit
    url = os.environ["RENDER_EXTERNAL_URL"]
    parsed = urlsplit(url)
    # Render supplies this URL. Avoid forwarding a signed control message elsewhere.
    if parsed.scheme != "https" or not (parsed.hostname or "").endswith(".onrender.com") or parsed.username or parsed.password:
        raise RuntimeError("RENDER_EXTERNAL_URL must be the Render HTTPS hostname")
    body = json.dumps({"target": os.environ["RENDER_GIT_COMMIT"]}).encode()
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    def ask():
        stamp = str(int(clock()))  # 署名は1分で切れるので、聞くたびに付け直す
        request = urllib.request.Request(url.rstrip("/") + CONTROL_PATH, data=body,
            headers={"Content-Type": "application/json", "X-Deploy-Time": stamp,
                     "X-Deploy-Signature": signature(os.environ["SECRET_KEY"], stamp, body)})
        with urllib.request.build_opener(NoRedirect).open(request, timeout=30) as response:
            return json.load(response)

    deadline, result = clock() + wait, None
    while True:
        first = result is None
        try:
            result = ask()
        except Exception:
            if first:  # 途中の1回だけつながらない時は、次の問い合わせで確かめる
                raise SystemExit("Deployment guard unavailable; keeping existing instance running") from None
        if result.get("ready") is True:
            break
        if not result.get("retry") or clock() >= deadline:
            reason = "automatic retry queued after generation" if result.get("retry") else "operator review required"
            raise SystemExit("Deployment postponed: " + reason)
        if first:
            print(f"Work is running; asking again for up to {wait // 60} minutes", flush=True)
        sleep(PREDEPLOY_POLL_SECONDS)
    print("Generation drained; new work blocked until replacement is ready")


if __name__ == "__main__":
    predeploy()
