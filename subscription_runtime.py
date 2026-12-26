"""Subscription-only Claude/Codex execution. Canonical copy: subsk-worker.

No metered LLM API is called unless a tool is explicitly switched (SUBSK_API_TOOLS / api_switch.json;
default off, 2026-09-28). There is no automatic fallback to the API. Vendored copies are hash-checked.
Prompts/checkpoints stay in ignored local state; notices contain metadata only.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import functools
import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from types import SimpleNamespace

POLICY_VERSION = "2026-09-06-cli-only-v1"
ROUTING_VERSION = "2026-09-07-editorial-v2"
# 2026-12-08 社長「全体として共通システムは新しいモデルを呼び出して使えるようにしておいてほしい。エラーが起きないように」:
# 系列ごとの最新。道具に書かれた古い名前はここへ置き換えて呼ぶ（resolve_route）。新しいモデルが出たらここだけ直す。
# 12/8 に各系列の応答を確認。Astra 6.3 は 12/13 に Codex CLI 0.177.4 の ChatGPT 契約で確認。
# 2026-12-22 社長「5.6 に替える」「他にも5.5で使っているシステムなどがあれば、変更お願いします」: Opus 5.6・Sonnet 5.6
# （12/21 公開・5.5 と同じ料金）へ。Claude CLI 2.1.354 で応答を確認。Haiku は 5.5 が最新のまま。
LATEST_CLAUDE_MODELS = {"opus": "claude-opus-5-6", "sonnet": "claude-sonnet-5-6", "haiku": "claude-haiku-5-5",
                        "fable": "claude-fable-5-2"}
LATEST_CODEX_MODELS = {"astra": "gpt-6.3-astra", "terra": "gpt-6.1-terra", "luna": "gpt-6-luna"}
# Explicit stages only. A workload never overrides a caller's explicit model.
WORKLOAD_PROFILES = {
    "classification": {"model": "haiku", "effort": "low"},
    "standard": {"model": "sonnet", "effort": "medium"},
    "claude_review": {"model": LATEST_CLAUDE_MODELS["fable"], "effort": "high"},
    **{name: {"model": LATEST_CODEX_MODELS["astra"], "effort": "high"} for name in (
        "research_selection", "manuscript_structure", "manuscript_rewrite",
        "assets_plan", "assets_review", "system_design", "academy_design",
        "publishing_design", "briefing_judgment", "channel_structure",
        "material_synthesis", "material_review", "sentence_planning",
        "manuscript_draft", "manuscript_integration", "diagram_selection")},
}
ASSISTANT_ROOM_ID = 433846285  # Verified by Chatwork GET /rooms on 2026-09-06.
ATTEMPTS_PER_PROVIDER = 3
RETRY_DELAYS = (5, 15)
# 2026-09-10 社長指示: 利用上限(usage limit / rate limit / 429)は同じCLIで待機してから再試行する。
# 図解検査 20260910_065100 では Codex の上限応答が約97秒後に解けており、即停止だと1バッチ分が未確認になった。
# 待機後も継続できなければ、呼出側が許可している場合だけ他方のサブスクCLIへ移る。従量APIへは切り替えない。
USAGE_LIMIT_DELAYS = (30, 90)
# 2026-09-25: PCワーカーのハートビートが古い時は、止めて通知する前に合計45秒（0・5・20・45秒の4回）確かめる。
# 同日10:37〜11:37、PCのメモリ・TCPポート不足でハートビートの書き込みが一時的に遅れ、
# 旧設定（合計20秒）ではワーカーが処理を続けていたのに worker_unavailable の通知が7件出た。
WORKER_CHECK_DELAYS = (5, 15, 25)
WORKER_HEARTBEAT_FRESH_SEC = 60
# A running CLI may survive a temporary relay outage. Keep polling the same
# request for five minutes after the first stale heartbeat; never resubmit it.
WORKER_DISCONNECT_GRACE_SEC = 300
BUCKET = "subsk-gateway"
JOB_ID = contextvars.ContextVar("subscription_job_id", default="")
# 作業中の案件（Trello カードの短いID 8文字）。routing.jsonl に残し、制作の進行ハブが案件に結び付ける(2026-10-22)。
CARD = contextvars.ContextVar("subscription_card", default="")
_CARD_THREADS_LOCK = threading.Lock()
_CARD_THREADS = False
_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
_PUMP_THREAD = None


class RequestCancelled(RuntimeError):
    """An explicit user stop, never a routing failure or a failure notification."""


class SubscriptionUnavailable(RuntimeError):
    def __init__(self, reason, *, attempts=None, request_id="", checkpoint="", notified=False):
        self.reason = reason
        self.attempts = attempts or []
        self.request_id = request_id
        self.checkpoint = checkpoint
        self.notified = notified
        super().__init__(f"サブスクCLIで処理を継続できません ({reason}, id={request_id})。API自動切替なし。")


class CliFailure(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def state_dir():
    configured = os.environ.get("SUBSK_STATE_DIR")
    if configured:
        path = Path(configured)
    elif os.name == "nt" and Path(r"I:\AI_Workspace\subsk-worker").is_dir():
        path = Path(r"I:\AI_Workspace\subsk-worker\state")
    else:
        path = Path(__file__).resolve().parent / ".subscription-state"
    path.mkdir(parents=True, exist_ok=True)
    return path


def clean_env(source=None):
    env = dict(os.environ if source is None else source)
    exact = {"OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_ORG_ID", "OPENAI_PROJECT_ID",
             "CODEX_API_KEY", "CODEX_BASE_URL", "CODEX_ACCESS_TOKEN", "AZURE_OPENAI_API_KEY",
             "AZURE_OPENAI_ENDPOINT", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR"}
    for key in list(env):
        if key in exact or key.startswith("ANTHROPIC_") or key.startswith("CLAUDE_CODE_USE_"):
            env.pop(key, None)
    return env


def _run(command, *, env, cwd=None, stdin="", timeout=60):
    """Kill the child process group/tree so timed-out CLI calls cannot linger."""
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, env=env, cwd=cwd,
                               creationflags=_CREATE_NO_WINDOW, start_new_session=os.name != "nt")
    try:
        out, err = process.communicate(stdin.encode("utf-8"), timeout=timeout)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                           capture_output=True, creationflags=_CREATE_NO_WINDOW, timeout=15)
        else:
            import signal
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        process.communicate()
        raise CliFailure("timeout") from None
    return process.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


@functools.lru_cache(maxsize=1)
def _registered_codex_cli(refresh_slot):
    """Windows の定期処理でも、現在登録されている Store 版の CLI を探す。"""
    powershell = Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    try:
        code, out, _ = _run([str(powershell), "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
                             "-Command", "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
                             "(Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1).InstallLocation"],
                            env=clean_env(), timeout=8)
        root = Path(out.strip())
        if not code and root.is_absolute() and root.name.startswith("OpenAI.Codex_"):
            return root / "app/resources/codex.exe"
    except (OSError, CliFailure, subprocess.SubprocessError):
        pass
    return None


def cli_path(provider):
    if provider == "codex" and os.name == "nt":
        # LocalAppData の古い 0.167 では Astra 6.3 が拒否される。常駐中の更新にも追従する。
        slot = int(time.monotonic() // 300)
        desktop = _registered_codex_cli(slot)
        if desktop is not None and not desktop.is_file():
            _registered_codex_cli.cache_clear()
            desktop = _registered_codex_cli(slot)
        if desktop is not None and desktop.is_file():
            return str(desktop)
        bundled = Path(os.environ.get("LOCALAPPDATA", "")) / "OpenAI" / "Codex" / "bin"
        candidates = list(bundled.glob("*/codex.exe")) if bundled.is_dir() else []
        if candidates:
            return str(max(candidates, key=lambda p:p.stat().st_mtime))
    if provider == "claude" and os.name == "nt":
        # 2026-12-22: PATH の CLI（AI_Runtime の 2.1.302）は Opus 5.6 を知らず、別名 opus/sonnet が 5.5 のままになる。
        # Desktop が自動で更新する同梱の CLI・AI_Runtime・PATH のうち版番号が最大のものを使う（SUBSK_CLAUDE_CLI で固定も可）。
        pinned = os.environ.get("SUBSK_CLAUDE_CLI", "").strip()
        if pinned and Path(pinned).is_file():
            return pinned
        newest = _newest_claude_cli()
        if newest:
            return newest
    return shutil.which(provider)


def _cli_version(path):
    """パスの中の版番号（…/claude-code/2.1.354/<ハッシュ>/claude.exe・…/claude/2.1.302/claude.exe）。無ければ (0,)"""
    found = re.findall(r"(?<![\d.])(\d+\.\d+\.\d+)(?![\d.])", str(path))
    return tuple(int(x) for x in found[-1].split(".")) if found else (0,)


def _claude_cli_globs(include_runtime=True):
    import glob
    home = Path.home()
    roaming = Path(os.environ.get("APPDATA") or str(home/"AppData"/"Roaming"))
    local = Path(os.environ.get("LOCALAPPDATA") or str(home/"AppData"/"Local"))
    patterns = [roaming/"Claude"/"claude-code"/"*"/"claude.exe",
                local/"Packages"/"Claude_*"/"LocalCache"/"Roaming"/"Claude"/"claude-code"/"*"/"claude.exe",
                local/"Claude-Data"/"*"/"claude-code"/"*"/"*"/"claude.exe"]  # 新PC の Desktop（2026-12-22 確認）
    if include_runtime:
        patterns.append(home/"AI_Runtime"/"claude"/"*"/"claude.exe")
    return [p for pattern in patterns for p in glob.glob(str(pattern))]


def _newest_claude_cli():
    try:
        found = _claude_cli_globs()
        on_path = shutil.which("claude")
        if on_path:
            found.append(on_path)
        found = [p for p in found if Path(p).is_file()]
        return max(found, key=_cli_version) if found else None
    except Exception:
        return None


def check_auth(provider, env=None):
    env = clean_env(env)
    cli = cli_path(provider)
    if not cli:
        raise CliFailure("cli_missing")
    args = [cli, "auth", "status", "--json"] if provider == "claude" else [cli, "login", "status"]
    try:
        code, out, err = _run(args, env=env, timeout=30)
    except CliFailure as exc:
        # 2026-09-28: 同時処理が多いとログイン確認そのものが30秒を超える(センテンス 20260928_023118 は
        # 制限180秒の処理が約42秒で timeout 扱いになり、再試行されずに停止通知)。本物の処理時間切れと分け、再試行させる。
        if exc.code == "timeout":
            raise CliFailure("auth_timeout") from None
        raise
    if code:
        raise CliFailure("auth_unavailable")
    if provider == "claude":
        try:
            status = json.loads(out)
        except ValueError:
            raise CliFailure("auth_invalid") from None
        if not (isinstance(status, dict) and status.get("loggedIn") is True
                and status.get("authMethod") == "claude.ai"
                and status.get("apiProvider") == "firstParty"
                and status.get("subscriptionType") in {"max", "pro", "team", "enterprise"}):
            raise CliFailure("subscription_auth_required")
    elif "Logged in using ChatGPT" not in out + err:
        raise CliFailure("subscription_auth_required")
    return {"provider":provider, "authentication":"subscription"}


def readiness():
    status = {}
    for provider in ("claude", "codex"):
        try:
            status[provider] = {"ready":True, **check_auth(provider)}
        except (CliFailure, OSError) as exc:
            status[provider] = {"ready":False, "reason":getattr(exc,"code","launch_failed")}
    return {"policy_version":POLICY_VERSION, "routing_version":ROUTING_VERSION, "api_fallback":False,
            "ready":any(s["ready"] for s in status.values()), "providers":status, "api_switch":api_switch_status()}


def _safe_label(value, limit=160):
    return re.sub(r"[\x00-\x1f\[\]]", " ", str(value or ""))[:limit]


def _env_secret(name):
    value = os.environ.get(name, "").strip()
    if not value and os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
                value = str(winreg.QueryValueEx(key, name)[0]).strip()
        except OSError:
            pass
    return value


@contextlib.contextmanager
def _notice_db():
    db = sqlite3.connect(state_dir() / "notifications.sqlite3", timeout=15)
    db.execute("CREATE TABLE IF NOT EXISTS notices (id TEXT PRIMARY KEY, body TEXT NOT NULL, "
               "created REAL NOT NULL, sent TEXT, tries INTEGER NOT NULL DEFAULT 0, next REAL NOT NULL DEFAULT 0)")
    try:
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def enqueue_notice(request, attempts, reason, *, test=False):
    job = request.get("job_id") or request["id"]
    # A job's parallel failures produce one notice. Without a job id, use the call id.
    notice_id = hashlib.sha256((request.get("tool", "") + ":" + job).encode()).hexdigest()[:20]
    routes = ", ".join(f"{a['provider']}#{a['attempt']}:{a['reason']}" + (f"({a['heartbeat']})" if a.get("heartbeat") else "")
                       + (f"/{int(a['elapsed_s'])}秒" if isinstance(a.get("elapsed_s"), (int, float)) else "")
                       for a in attempts)
    title = "CLI障害通知の接続テスト" if test else "サブスクCLI処理停止・要確認"
    body = (f"[info][title]{title}[/title]\n"
            f"ツール: {_safe_label(request.get('tool'))}\n"
            f"工程: {_safe_label(request.get('label') or request.get('workload') or 'CLI処理')}\n"
            f"ジョブ: {_safe_label(job)}\n"
            f"状態: {_safe_label(reason)}\n"
            f"試行: {_safe_label(routes, 320)}\n"
            "従量課金LLM APIへの切替は行っていません。再開用の入力を保存しました。\n"
            f"通知ID: {notice_id}\n[/info]")
    with _notice_db() as db:
        db.execute("INSERT OR IGNORE INTO notices(id,body,created) VALUES(?,?,?)", (notice_id,body,time.time()))
    return notice_id


def _chatwork_request(token, method, path, body=None):
    data = None if body is None else urllib.parse.urlencode(body).encode("utf-8")
    req = urllib.request.Request("https://api.chatwork.com/v2" + path, data=data,
                                 headers={"X-ChatWorkToken":token}, method=method)
    with urllib.request.urlopen(req, timeout=20) as response:
        raw = response.read()
        return json.loads(raw) if raw else []


def flush_notifications(limit=3):
    """Retry delivery independently of LLM generation. Reconcile ambiguous POSTs by notice id."""
    token = _env_secret("CHATWORK_BOT_API_TOKEN") or _env_secret("CHATWORK_API_TOKEN")
    relay = not token and bool(_gateway_conf())
    if not token and not relay:
        return {"sent":0, "pending":True, "reason":"chatwork_token_missing"}
    delivered = 0
    for _ in range(limit):
        with _notice_db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id,body,tries FROM notices WHERE sent IS NULL AND next <= ? ORDER BY created LIMIT 1",
                             (time.time(),)).fetchone()
            if row is None:
                break
            ident, body, tries = row
            db.execute("UPDATE notices SET next=?,tries=tries+1 WHERE id=?", (time.time()+120,ident))
        try:
            existing = []
            if relay:
                result = _relay_notice(ident,body)
                mid = str(result.get("message_id") or "")
                if not mid:
                    raise OSError("notification relay delivery pending")
            elif tries:
                existing = _chatwork_request(token, "GET", f"/rooms/{ASSISTANT_ROOM_ID}/messages?force=1")
            if not relay:
                mid = next((str(m["message_id"]) for m in existing if f"通知ID: {ident}" in m.get("body", "")), "")
                if not mid:
                    result = _chatwork_request(token, "POST", f"/rooms/{ASSISTANT_ROOM_ID}/messages",
                                              {"body":body,"self_unread":"1"})
                    mid = str(result["message_id"])
            with _notice_db() as db:
                db.execute("UPDATE notices SET sent=? WHERE id=?", (mid,ident))
            # Existing Chatwork assistant excludes messages listed here; avoid a bot reply loop.
            _record_sent_message(mid)
            delivered += 1
        except Exception:
            # Keep the outbox entry and never regenerate the LLM work on notification failure.
            with _notice_db() as db:
                db.execute("UPDATE notices SET next=? WHERE id=?", (time.time()+min(3600,60*2**min(tries,5)),ident))
    return {"sent":delivered}


def relay_auth_key():
    conf=_gateway_conf()
    return hashlib.sha256(("subscription-cli-notice-v1:"+conf[1]).encode()).hexdigest() if conf else ""


def _relay_notice(ident,body):
    url=os.environ.get("SUBSK_NOTIFY_URL","https://otona-manabi-tv-v2.onrender.com/api/subscription-notice")
    if urllib.parse.urlparse(url).scheme!="https":raise ValueError("HTTPS notification relay required")
    payload=json.dumps({"id":ident,"body":body},ensure_ascii=False).encode()
    req=urllib.request.Request(url,data=payload,method="POST",headers={
        "Content-Type":"application/json", "X-Subsk-Notify":relay_auth_key()})
    with urllib.request.urlopen(req,timeout=60) as response:return json.loads(response.read())


def receive_relay_notice(value):
    """Called only after the web application's constant-time authentication check."""
    if not (_env_secret("CHATWORK_BOT_API_TOKEN") or _env_secret("CHATWORK_API_TOKEN")):
        raise RuntimeError("Notification sender is not configured")
    ident,body=value.get("id",""),value.get("body","")
    if not re.fullmatch(r"[a-f0-9]{20}",str(ident)) or not isinstance(body,str) or len(body)>3000:
        raise ValueError("Invalid notice")
    with _notice_db() as db:
        db.execute("INSERT OR IGNORE INTO notices(id,body,created) VALUES(?,?,?)",(ident,body,time.time()))
    start_notification_pump()
    flush_notifications()
    with _notice_db() as db:
        row=db.execute("SELECT sent FROM notices WHERE id=?",(ident,)).fetchone()
    return {"queued":True,"message_id":row[0] if row else None}


def start_notification_pump():
    global _PUMP_THREAD
    if _PUMP_THREAD is not None and _PUMP_THREAD.is_alive():return
    def pump():
        while True:
            time.sleep(30)
            with contextlib.suppress(Exception):flush_notifications()
    _PUMP_THREAD=threading.Thread(target=pump,name="subscription-notice-delivery",daemon=True)
    _PUMP_THREAD.start()


async def guarded_agent_query(prompt, options, query):
    """Keep an existing SDK tool session on subscription auth, without replaying writes.

    Stateless Messages requests use the full dual-CLI router. An interrupted session
    that may have posted or edited needs operator recovery, not a second execution.
    """
    request={"id":uuid.uuid4().hex,"job_id":JOB_ID.get(),"tool":"chatwork-agent",
             "label":"対話型ツール実行", "system":getattr(options,"system_prompt", ""),"query":prompt}
    attempts=[]
    for index in range(3):
        if index:await asyncio.sleep(RETRY_DELAYS[index-1])
        tools_started=False
        completed=False
        try:
            await asyncio.to_thread(check_auth,"claude")
            async for msg in query(prompt=prompt,options=options):
                for block in getattr(msg,"content",[]) or []:
                    if getattr(block,"type","")=="tool_use" or type(block).__name__=="ToolUseBlock":tools_started=True
                if type(msg).__name__=="ResultMessage":
                    if getattr(msg,"is_error",False):raise CliFailure("agent_result_error")
                    completed=True
                yield msg
            if not completed:raise CliFailure("agent_incomplete")
            return
        except Exception as exc:
            attempts.append({"provider":"claude","attempt":index+1,"reason":getattr(exc,"code","agent_execution_error")})
            if tools_started:break
    # Codex cannot replay Claude SDK session/tool IDs or prove that a previous write did not occur.
    try:
        await asyncio.to_thread(check_auth,"codex")
        reason="stateful_tool_session_not_replayable"
    except Exception:
        reason="auth_unavailable"
    attempts.append({"provider":"codex","attempt":1,"reason":reason})
    _terminal(request,attempts,"agent_requires_recovery")


def _record_sent_message(mid):
    bot_log = Path(r"I:\AI_Workspace\chatwork-agent\sent_message_ids.jsonl")
    if os.name == "nt" and bot_log.parent.is_dir():
        with contextlib.suppress(OSError):
            with bot_log.open("a",encoding="utf-8") as handle:
                handle.write(json.dumps({"message_id":mid,"room_id":ASSISTANT_ROOM_ID,"ts":time.time()})+"\n")


def _write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    temp.write_text(json.dumps(value,ensure_ascii=False),encoding="utf-8")
    with contextlib.suppress(OSError):
        temp.chmod(0o600)
    os.replace(temp,path)


def clean_card(value):
    """Trello カードの短いID(8文字)だけを返す。カードのURLも受け取る。それ以外は空文字。"""
    value=str(value or "").strip()
    match=re.fullmatch(r"https://trello\.com/c/([A-Za-z0-9]{8})(?:/[^?#]*)?/?",value)
    value=match[1] if match else value
    return value if re.fullmatch(r"[A-Za-z0-9]{8}",value) else ""


def set_card(value):
    """この処理と、ここから始めるスレッドの AI 呼び出しに案件のカードを付ける。

    スタジオはジョブの処理の頭で呼ぶ。スレッドとスレッドプールにも同じカードを引き継ぐ
    (contextvars はスレッドへ自動では渡らないため)。戻り値は CARD.reset に渡せる。"""
    _carry_card_into_threads()
    return CARD.set(clean_card(value))


def _carry_card_into_threads():
    global _CARD_THREADS
    with _CARD_THREADS_LOCK:
        if _CARD_THREADS:
            return
        import concurrent.futures
        start=threading.Thread.start
        submit=concurrent.futures.ThreadPoolExecutor.submit
        def start_with_card(self,*args,**kwargs):
            card=CARD.get()
            if card and not getattr(self,"_subscription_card",""):
                self._subscription_card=card
                run=self.run
                def run_with_card():
                    CARD.set(card)
                    return run()
                self.run=run_with_card
            return start(self,*args,**kwargs)
        def submit_with_card(self,fn,/,*args,**kwargs):
            card=CARD.get()
            def call():
                # 使い回しのスレッドに前の案件を残さないよう、仕事ごとに付け直して戻す。
                token=CARD.set(card)
                try:
                    return fn(*args,**kwargs)
                finally:
                    CARD.reset(token)
            return submit(self,call)
        threading.Thread.start=start_with_card
        concurrent.futures.ThreadPoolExecutor.submit=submit_with_card
        _CARD_THREADS=True


def _record(request, **fields):
    row = {"ts":time.time(), "policy_version":POLICY_VERSION, "request_id":request["id"],
           "job_id":request.get("job_id", ""),"tool":request.get("tool", ""),
           "label":request.get("label", ""),"channel":request.get("channel", ""), **fields}
    card = clean_card(request.get("card"))
    if card:
        row["card"] = card
    try:
        with (state_dir()/"routing.jsonl").open("a",encoding="utf-8") as handle:
            handle.write(json.dumps(row,ensure_ascii=False)+"\n")
    except OSError:
        pass


def _terminal(request, attempts, reason, *, already_notified=False):
    checkpoint = ""
    try:
        checkpoint = state_dir()/"failed"/(request["id"]+".json")
        _write_json(checkpoint,{"request":request,"attempts":attempts,"reason":reason,"created":time.time()})
    except OSError:
        checkpoint = ""
        reason += ":checkpoint_write_failed"
    queued = already_notified
    # 2026-09-28: 判定役を2つ並べる検品などは、1つの失敗で止めても結果が出る。呼び出し側が notify=False を渡した時は
    # 記録だけ残して通知しない(全部の判定役が失敗した時は呼び出し側が notify_group_stopped で1件だけ通知する)。
    suppressed = not queued and request.get("notify", True) is False
    if not queued and not suppressed:
        try:
            enqueue_notice(request,attempts,reason,test=bool(request.get("notification_test")))
            queued = True
            flush_notifications()
        except (OSError,sqlite3.Error):
            pass
    _record(request,outcome="stopped",reason=reason,attempts=attempts,notification_queued=queued,
            **({"notification_suppressed":True} if suppressed else {}))
    raise SubscriptionUnavailable(reason,attempts=attempts,request_id=request["id"],
                                  checkpoint=str(checkpoint),notified=queued)


def flatten(value):
    """Keep role delimiters and reject unsupported content instead of silently dropping it."""
    if isinstance(value,str):
        return value
    if isinstance(value,list):
        pieces = []
        for block in value:
            if not isinstance(block,dict):
                raise ValueError("Unsupported message block")
            if "role" in block:
                pieces.append(f"<{block['role']}>\n{flatten(block.get('content',''))}\n</{block['role']}>")
            elif block.get("type") in ("text", "input_text") or "text" in block:
                pieces.append(str(block.get("text", "")))
            elif block.get("type") in ("image", "document"):
                continue  # attachments are handled separately by messages_create
            elif block.get("type") in ("tool_use", "tool_result"):
                pieces.append(json.dumps(block,ensure_ascii=False))
            else:
                raise ValueError("Unsupported message block")
        return "\n".join(pieces)
    if value is None:
        return ""
    raise ValueError("Unsupported message format")


def _failure_messages(out, err):
    """失敗を伝える文だけを順に返す。CLI の記録（uuid・所要時間・本文・検索結果）は含めない。"""
    for line in (out+"\n"+err).splitlines():
        message = line.strip()
        if not message:
            continue
        if message.startswith("{"):
            try:
                event = json.loads(message)
            except ValueError:
                event = None
            if isinstance(event, dict):
                if event.get("type") in {"error", "turn.failed"} or event.get("is_error") is True:
                    error = event.get("error") or event.get("message") or event.get("result") or ""
                    message = error.get("message", "") if isinstance(error, dict) else str(error)
                    if event.get("api_error_status"):
                        message += " (status "+str(event["api_error_status"])+")"
                else:
                    continue
        yield message


def _failure_detail(out, err):
    """失敗理由が分かる行だけを短く返す(routing.jsonl の診断用。通知本文には載せない)。"""
    keywords = ("usage limit", "rate limit", "quota", "hit your limit", "429", "unauthorized", "authentication",
                "not logged in", "login required", "billing", "credit balance", "api key", "error")
    for message in _failure_messages(out, err):
        if any(word in message.lower() for word in keywords):
            return message[:200]
    return ""


# 2026-12-08: 提供の終わったモデル・知らないモデルの応答（実測の文面）。run_local_request が使えるモデルに替えて続ける
_MODEL_UNAVAILABLE_MARKS = ("issue with the selected model", "may not exist or you may not have access",
                            "unrecognized_model", "model is not supported", "model_not_found")


# CLI が API に届かなかった時の文（11/24・12/11 の記録の実測と、Node・Rust の通信エラーの名前）
_NETWORK_MARKS = ("can't reach the api server", "check your internet", "enotfound", "eai_again", "econnrefused",
                  "econnreset", "etimedout", "enetunreach", "getaddrinfo", "dns error", "connection error",
                  "connection refused", "error sending request", "stream disconnected")


def _status_in(text, number):
    """文の中の状態コード。uuid・金額・所要時間の中の同じ数字には当てない。"""
    return re.search(r"(?<![\w.\-])"+number+r"(?![\w\-]|\.\d)", text) is not None


def _failure_code(code, out, err):
    # 2026-12-23: 記録の全文から "429"・"401" を探すと、uuid の中の数字に当たり、通信断を「利用上限」「認証切れ」と
    # 取り違えていた（同じ通信断が、回ごとに違う理由で残った）。失敗を伝える文だけを見て、通信断は分ける。
    if any(s in (out+"\n"+err).lower() for s in _MODEL_UNAVAILABLE_MARKS):
        return "model_unavailable"
    combined = "\n".join(_failure_messages(out, err)).lower()
    if any(s in combined for s in ("usage limit","rate limit","quota","hit your limit")) or _status_in(combined,"429"):
        return "usage_limit"
    if any(s in combined for s in _NETWORK_MARKS):
        return "network_unavailable"
    if any(s in combined for s in ("unauthorized","authentication","not logged in","login required")) or _status_in(combined,"401"):
        return "auth_unavailable"
    if any(s in combined for s in ("billing","credit balance","api key")):
        return "billing_route_rejected"
    return "cli_exit_"+str(code) if code else "invalid_output"


def _parse_claude(out):
    try:
        data = json.loads(out)
    except ValueError:
        events=[]
        for line in out.splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
        data = next((e for e in reversed(events) if isinstance(e,dict) and e.get("type")=="result"),None)
        if data is None:
            raise CliFailure("incomplete_output")
        # A search loop may emit a long document over multiple assistant turns.
        # The terminal result contains only the final turn. Preserve all distinct turns.
        turns={}
        for event in events:
            if event.get("type")!="assistant" or event.get("parent_tool_use_id"):continue
            message=event.get("message") or {}
            ident=message.get("id") or event.get("uuid") or str(len(turns))
            part="".join(b.get("text","") for b in message.get("content",[]) if b.get("type")=="text")
            if part:turns[ident]=part
        if turns:
            data["result"]="\n".join(turns.values())
    if not isinstance(data,dict) or data.get("is_error") or not str(data.get("result","")).strip():
        raise CliFailure(_failure_code(0,out,""))
    providers = {x.get("provider") for x in (data.get("modelUsage") or {}).values()
                 if isinstance(x,dict) and x.get("provider")}
    if providers and providers != {"firstParty"}:
        raise CliFailure("billing_route_rejected")
    return str(data["result"]).strip(),data


def _parse_codex(out):
    events=[]
    try:
        events=[json.loads(line) for line in out.splitlines() if line.strip()]
    except ValueError:
        raise CliFailure("invalid_output") from None
    completed = next((e for e in reversed(events) if e.get("type")=="turn.completed"),None)
    if any(e.get("type") in {"turn.failed","error"} for e in events) or completed is None:
        raise CliFailure(_failure_code(0,out,""))
    texts=[e.get("item",{}).get("text","") for e in events if e.get("type")=="item.completed"
           and e.get("item",{}).get("type")=="agent_message"]
    if not texts or not texts[-1].strip():
        raise CliFailure("empty_output")
    return texts[-1].strip(), {"usage":completed.get("usage",{}),"result":texts[-1],"is_error":False}


def is_sol_model(model):
    """Recognize retired Sol names, including old requests and dated model IDs."""
    return bool(re.fullmatch(r"(?:gpt-(?:\d+(?:\.\d+)*-)?)?sol(?:-\d{4}-?\d{2}-?\d{2})?",
                             str(model).strip(), re.IGNORECASE))


def _model_for_codex(request):
    requested = request.get("model","")
    if requested.startswith(("gpt-","o3","o4")) or is_sol_model(requested):
        return requested
    configured = os.environ.get("SUBSK_CODEX_MODEL", "")
    if not configured:
        tier = _model_tier(requested)
        configured = {"low": LATEST_CODEX_MODELS["luna"], "medium": LATEST_CODEX_MODELS["astra"],
                      "high": LATEST_CODEX_MODELS["astra"]}.get(tier, "")
    if not configured:
        try:
            import tomllib
            home=Path(os.environ.get("CODEX_HOME",str(Path.home()/".codex")))
            configured=tomllib.loads((home/"config.toml").read_text(encoding="utf-8")).get("model","")
        except (OSError,ValueError,ImportError):
            pass
    return configured if re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}",configured or "") else ""


def _model_tier(model):
    model = str(model).lower()
    if any(word in model for word in ("haiku", "luna", "mini", "spark")):
        return "low"
    if any(word in model for word in ("opus", "astra", "fable")) or model.startswith(("o3", "o4")):
        return "high"
    if any(word in model for word in ("sonnet", "sol", "terra")):
        return "medium"
    return None


_CLAUDE_XHIGH_RE = re.compile(
    r"^claude-(?:opus-(?:4-[78]|[5-9])|fable-[5-9]|mythos-[5-9]|sonnet-[5-9]|haiku-[5-9])")


def _claude_supports_xhigh(model):
    """2026-12-08: Claude CLI 2.1.30x は --effort xhigh を受け付ける。xhigh に対応するモデルだけ xhigh を通し、
    それ以外（Sonnet 4.6・Opus 4.6・Haiku 4.5 など）は従来どおり high に下げる。
    対応＝Opus 4.7/4.8/5.x・Fable 5.x・Mythos 5.x・Sonnet 5.x・Haiku 5.x と、別名 opus/sonnet/haiku（CLI が最新の
    Opus 5.5・Sonnet 5.5・Haiku 5.5 に解決する。2026-12-08 実測）。9/7 の Astra の経路づくりで入れた一律の
    xhigh→high を、素材スタジオの構図（Opus 5.5）で緩め、同日の社長「SONNETもHAIKUも…5.5…Xハイでもいい」で広げた。"""
    model = str(model).lower()
    return model in ("opus", "sonnet", "haiku") or bool(_CLAUDE_XHIGH_RE.match(model))


# 2026-12-08 社長「共通のシステムは SONNETもHAIKUももう5.5…にあわせましょうか」→ 同日「ロシア解体新書の批評と事実確認は
# 新しいモデルにしておいて。というか全体として共通システムは新しいモデルを呼び出して使えるようにしておいてほしい。
# エラーが起きないように」: 道具に書かれた古いモデル名を、共通の仕組みで系列ごとの最新（LATEST_*）に置き換える
# （claude-sonnet-4-20250514 は提供が終わり、X自動ポスト通知の Claude が 11/24〜毎回失敗していた）。ロシア解体新書も対象。
# 古い指定を残したい道具だけ、環境変数 SUBSK_KEEP_LEGACY_MODEL_TOOLS（道具名をカンマ区切り）で除く。
_LEGACY_CLAUDE_UPGRADES = (
    (re.compile(r"^claude-(?:opus-4(?:[-.@].*)?|opus-5(?:-5)?(?:-\d{8})?|3-opus.*)$"), "opus"),  # 12/22 5.5→5.6
    (re.compile(r"^claude-(?:sonnet-4(?:[-.@].*)?|sonnet-5(?:-5)?(?:-\d{8})?|3-(?:5-|7-)?sonnet.*)$"), "sonnet"),
    (re.compile(r"^claude-(?:haiku-4(?:[-.@].*)?|3-(?:5-)?haiku.*)$"), "haiku"),
    (re.compile(r"^claude-fable-5(?:-1)?(?:-\d{8})?$"), "fable"),
)
_CODEX_MODEL_RE = re.compile(r"^gpt-(\d+(?:\.\d+)*)-(astra|terra|luna)$")


def _keeps_legacy_model(request):
    keep = {x.strip() for name in ("SUBSK_KEEP_LEGACY_MODEL_TOOLS", "SUBSK_KEEP_LEGACY_CLAUDE_TOOLS")
            for x in os.environ.get(name, "").split(",") if x.strip()}
    return (request or {}).get("tool") in keep


def _upgrade_legacy_claude_model(model, request=None):
    if _keeps_legacy_model(request):
        return model
    lowered = str(model).lower()
    for pattern, family in _LEGACY_CLAUDE_UPGRADES:
        if pattern.match(lowered):
            return LATEST_CLAUDE_MODELS[family]
    return model


def _version_tuple(text):
    return tuple(int(x) for x in str(text).split("."))


def _upgrade_legacy_codex_model(model, request=None):
    """gpt-<版>-<系列> が系列の最新より古ければ最新へ（新しい版の指定はそのまま）。"""
    # 12/13 社長指定。Sol は旧版維持指定を含めすべて Astra へ。推論量は元の依頼から取る。
    if is_sol_model(model):
        return LATEST_CODEX_MODELS["astra"]
    match = _CODEX_MODEL_RE.match(str(model).lower())
    if not match or (match.group(2) != "astra" and _keeps_legacy_model(request)):
        return model
    latest = LATEST_CODEX_MODELS[match.group(2)]
    newest = _CODEX_MODEL_RE.match(latest).group(1)
    return latest if _version_tuple(match.group(1)) < _version_tuple(newest) else model


def _model_unavailable_fallback(provider, model):
    """Claude は系列の別名、Codex は Astra。CLI の既定に任せて Sol に戻ることを防ぐ。"""
    if provider == "claude":
        lowered = str(model).lower()
        alias = "haiku" if "haiku" in lowered else "sonnet" if "sonnet" in lowered else "opus"
        return alias if alias != lowered else None
    astra = LATEST_CODEX_MODELS["astra"]
    return astra if model and model != astra else None


def resolve_route(request, provider):
    """Return the selected CLI model/effort, including the fallback route."""
    workload = request.get("workload") or ""
    if workload and workload not in WORKLOAD_PROFILES:
        raise ValueError("Unknown subscription workload: " + workload)
    profile = WORKLOAD_PROFILES.get(workload, {})
    requested = str(request.get("model") or profile.get("model", "sonnet"))
    fallback = request.get("fallback_model") if request.get("primary") != provider else None
    override = request.get("_model_override_" + provider)  # モデルが使えなかった時の代わり（run_local_request が付ける）
    if provider == "codex":
        model = str(override or fallback or _model_for_codex({**request, "model": requested}))
        model = _upgrade_legacy_codex_model(model, request)
        effort = request.get("codex_effort") or request.get("effort") or profile.get("effort") or _model_tier(requested) or "high"
        allowed = {"low", "medium", "high", "xhigh", "max"}
    elif provider == "claude":
        model = str(fallback or requested)
        if model.startswith(("gpt-", "o3", "o4")):
            model = os.environ.get("SUBSK_CLAUDE_MODEL") or {"low": "haiku", "high": "opus"}.get(_model_tier(model), "sonnet")
        if not model.startswith("claude-"):
            lowered = model.lower()
            model = ("opus" if "opus" in lowered else "haiku" if "haiku" in lowered
                     else LATEST_CLAUDE_MODELS["fable"] if "fable" in lowered else "sonnet")
        model = _upgrade_legacy_claude_model(model, request)
        if override:
            model = str(override)
        # Keep existing Claude effort unless the caller explicitly selects a profile/effort.
        effort = request.get("claude_effort") or request.get("effort") or profile.get("effort") or "high"
        if effort == "xhigh" and not _claude_supports_xhigh(model):
            effort = "high"
        allowed = {"low", "medium", "high", "xhigh", "max"}
    else:
        raise ValueError("provider must be claude or codex")
    if effort not in allowed:
        raise ValueError("Unsupported reasoning effort: " + str(effort))
    if model and not re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", model):
        raise ValueError("Invalid model name")
    return {"model": model, "effort": effort, "workload": workload, "routing_version": ROUTING_VERSION}


def _desktop_claude_cli():
    """Claude Desktop 同梱の claude.exe(2.1.251+ で claude-fable-5-1 等の完全IDが使える)。無ければ None"""
    # 2026-09-24: MSIX 版 Desktop が自動更新する CLI の実体は %LOCALAPPDATA%\Packages\Claude_*\LocalCache\Roaming\Claude\claude-code。
    # パッケージ内のプロセスには %APPDATA%\Claude\claude-code として見えるが、タスクスケジューラ起動の常駐(subsk-worker 等)には見えず、
    # npm 版が知らない完全なモデルID(claude-opus-5-5)の再実行が空振りした → 両方を探し、版番号が最大のものを使う。
    # 2026-12-22: 新PC の Desktop は %LOCALAPPDATA%\Claude-Data\<id>\claude-code\<版>\<ハッシュ>\claude.exe に置く。
    try:
        cands=_claude_cli_globs(include_runtime=False)
        return max(cands,key=_cli_version) if cands else None
    except Exception:
        return None


# 2026-12-25: 添付を読ませる時に AI が読めるのは、頼みごとに作る作業フォルダーの中（渡した添付）だけ。
# 下の2つは必ず一緒に渡す。理由と確かめ方は、ワーカーの README の「添付を読ませる時の範囲」。
# 2026-12-26: 設定（CLAUDE_READ_SETTINGS）は、添付の無い頼みにも同じ形で付ける。
CLAUDE_READ_INSIDE = "Read(./**)"
CLAUDE_READ_SETTINGS = json.dumps({"permissions": {"blockReadsOutsideWorkingDirectories": True}})


def _invoke(provider, request):
    route = resolve_route(request, provider)
    env=clean_env()
    # 2026-09-06: CLI の1ターン出力上限(既定 32,000 トークン)を引き上げる。素材レポート等の長い単一応答が
    # "response exceeded the 32000 output token maximum" で落ちた(assets-8cb0fbbd ショート候補提案・32分浪費)
    env.setdefault("CLAUDE_CODE_MAX_OUTPUT_TOKENS", os.environ.get("SUBSK_CLI_MAX_OUTPUT_TOKENS", "64000"))
    auth=check_auth(provider,env)
    cli=cli_path(provider)
    with tempfile.TemporaryDirectory(prefix="subsk-cli-") as raw:
        cwd=Path(raw)
        system=cwd/"system.md"
        system.write_text(request["system"],encoding="utf-8")
        files=[]
        for index, attachment in enumerate(request.get("attachments",[])):
            suffix={"application/pdf":".pdf","image/png":".png","image/jpeg":".jpg","image/webp":".webp"}.get(attachment["media_type"])
            if not suffix:
                raise CliFailure("unsupported_attachment")
            file=cwd/f"input_{index}{suffix}"
            file.write_bytes(base64.b64decode(attachment["data"],validate=True))
            files.append(file)
        prompt=request["query"]
        if request["use_search"]:
            prompt += "\n\n検索を使って根拠を確認し、参照した出典URLを本文に明記してください。"
        if provider=="claude":
            alias=route["model"]
            tools=[]
            if request["use_search"]:
                tools.append("WebSearch")
            if files:
                tools.append("Read")
                prompt="Readツールで次の添付を読み取ってから回答してください:\n"+"\n".join(str(f) for f in files)+"\n\n"+prompt
            args=[cli,"-p","--safe-mode","--no-session-persistence","--setting-sources","",
                  "--output-format","stream-json","--verbose","--permission-mode","dontAsk",
                  "--model",alias,"--effort",route["effort"],"--system-prompt-file",str(system),
                  "--tools",",".join(tools)]
            if tools:
                args += ["--allowedTools",",".join(CLAUDE_READ_INSIDE if name=="Read" else name for name in tools)]
            args += ["--settings",CLAUDE_READ_SETTINGS]
        else:
            args=[cli,"exec","--ignore-user-config","--ephemeral","--skip-git-repo-check","--sandbox","read-only",
                  "--disable","shell_tool","--disable","apps","--disable","plugins","--disable","multi_agent",
                  "--disable","view_image",  # 2026-12-26: 添付は --image で渡すので、絵を開く道具は使わない
                  "-c",'model_provider="openai"',"-c",'forced_login_method="chatgpt"',
                  "-c",'web_search="live"' if request["use_search"] else 'web_search="disabled"',
                  "-c",'model_reasoning_effort="'+route["effort"]+'"',"--json"]
            model=route["model"]
            if model:
                args += ["--model",model]
            for file in files:
                if file.suffix==".pdf":
                    import fitz
                    with fitz.open(file) as document:
                        if len(document)>50:
                            raise CliFailure("attachment_too_long")
                        for page_index,page in enumerate(document):
                            png=cwd/f"{file.stem}_{page_index}.png"
                            page.get_pixmap(matrix=fitz.Matrix(1.5,1.5)).save(png)
                            args += ["--image",str(png)]
                else:
                    args += ["--image",str(file)]
            prompt=("以下の指示に従って最終成果の本文だけを返してください。ファイル編集・投稿はしないでください。\n"
                    "<system_instructions>\n"+request["system"]+"\n</system_instructions>\n\n"+prompt)
            args += ["-"]
        code,out,err=_run(args,env=env,cwd=str(cwd),stdin=prompt,timeout=request["timeout"])
        if provider=="claude" and code and "does not support this model" in (out+err) and _desktop_claude_cli():
            # 古い npm 版 CLI が完全なモデルIDを知らない → Desktop 同梱の新しい CLI で1回だけ再実行
            args[0]=_desktop_claude_cli()
            code,out,err=_run(args,env=env,cwd=str(cwd),stdin=prompt,timeout=request["timeout"])
        if code:
            _record(request,outcome="cli_error",provider=provider,code=code,stderr_tail=(err or out)[-300:],
                    detail=_failure_detail(out,err))
        if "takes precedence over your claude.ai login" in err:
            raise CliFailure("billing_route_rejected")
        if code and "output token maximum" in (out+err):
            # 2026-09-06: 出力上限超過は再試行しても同じ(毎回30分以上浪費) → 同じプロバイダでは再試行しない
            raise CliFailure("output_too_long")
        if code:
            raise CliFailure(_failure_code(code,out,err))
        text,payload = _parse_claude(out) if provider=="claude" else _parse_codex(out)
        if request.get("protocol_tools"):
            _parse_protocol(text,request["protocol_tools"])
        payload.update({"_provider":provider,"_authentication":auth["authentication"],"_policy_version":POLICY_VERSION,
                        "_requested_model":request["model"], "_model":route["model"], "_effort":route["effort"],
                        "_workload":route["workload"], "_routing_version":ROUTING_VERSION})
        return text,payload


def run_local_request(request, cancel_check=None):
    _cancel_checkpoint(cancel_check)
    if not isinstance(request.get("allow_fallback", True), bool):
        raise ValueError("allow_fallback must be a boolean")
    primary=request.get("primary","claude")
    if primary not in {"claude","codex"}:
        raise ValueError("primary must be claude or codex")
    # Validate configuration before retries or failure notifications.
    routes = {provider: resolve_route(request, provider) for provider in ("claude", "codex")}
    attempts=[]
    request_started=time.monotonic()
    providers = (primary,"codex" if primary=="claude" else "claude") if request.get("allow_fallback", True) else (primary,)
    for provider in providers:
        for index in range(ATTEMPTS_PER_PROVIDER):
            _cancel_checkpoint(cancel_check)
            if index:
                # 直前が利用上限・通信断なら長め(30秒/90秒)に待つ。一時的な 429 や回線の途切れは、この間に戻ることが多い。
                delays=USAGE_LIMIT_DELAYS if attempts and attempts[-1].get("reason") in ("usage_limit","network_unavailable") else RETRY_DELAYS
                _cancel_wait(delays[index-1], cancel_check)
            started=time.monotonic()
            try:
                text,payload=_invoke(provider,request)
            except Exception as exc:
                _cancel_checkpoint(cancel_check)
                reason=getattr(exc,"code","local_execution_error")
                # 2026-09-28: 経過秒数を残す(制限時間まで待った時間切れか、途中の失敗かを数字で見分ける)
                item={"provider":provider,"attempt":index+1,"reason":reason,
                      "elapsed_s":round(time.monotonic()-started,1), **routes[provider]}
                attempts.append(item)
                # 2026-12-23: 決まった理由の付かない例外は、名前と文を残す（local_execution_error だけでは原因を追えなかった）
                known={} if isinstance(exc,CliFailure) else {"detail":(type(exc).__name__+": "+str(exc))[:200]}
                _record(request,outcome="retry_failed",**item,**known)
                if reason=="model_unavailable":
                    # 2026-12-08: 指定のモデルが使えない（提供終了・名前の誤り）。同じモデルで繰り返さず、Claude は系列の別名
                    # （CLI が最新に解決）、Codex は Astra。Astra 自体の失敗は許可された経路だけで続ける。
                    key="_model_override_"+provider
                    substitute=None if key in request else _model_unavailable_fallback(provider,routes[provider]["model"])
                    if substitute is None:
                        break
                    request={**request,key:substitute}
                    routes[provider]=resolve_route(request,provider)
                    continue
                if reason in {"cli_missing","unsupported_attachment","attachment_too_long","billing_route_rejected","output_too_long",
                              "timeout"}:
                    break
            else:
                _cancel_checkpoint(cancel_check)
                _record(request,outcome="completed",provider=provider,attempt=index+1,
                        elapsed_s=round(time.monotonic()-started,1),total_elapsed_s=round(time.monotonic()-request_started,1),
                        requested_model=request.get("model"), **routes[provider], usage=payload.get("usage",{}))
                payload["_attempts"]=attempts
                return text,payload
    _cancel_checkpoint(cancel_check)
    _terminal(request,attempts,"both_cli_unavailable" if len(providers)==2 else "primary_cli_unavailable")


# ── 中継の置き場所（2026-10-19 社長「進めよう」）──
# 中継の箱は、素材の保存に使う Supabase とは別の Cloudflare R2 に置ける。優先は
#   1) SUBSK_GW_R2_ACCOUNT_ID / SUBSK_GW_R2_ACCESS_KEY_ID / SUBSK_GW_R2_SECRET_ACCESS_KEY（箱の名前は SUBSK_GW_R2_BUCKET・既定 subsk-gateway）
#   2) SUBSK_GW_SUPABASE_URL / SUBSK_GW_SUPABASE_KEY（中継だけの Supabase プロジェクト）
#   3) 従来の SUPABASE_URL / SUPABASE_KEY
# 1) か 2) の設定が一部だけの時は中継を止める（古い置き場所へ黙って戻らない）。
# 呼び出す側は Supabase Storage の REST の形（/storage/v1/object/...）のままで、R2 の時は relay_storage が読み替える。
R2_ENV = ("SUBSK_GW_R2_ACCOUNT_ID", "SUBSK_GW_R2_ACCESS_KEY_ID", "SUBSK_GW_R2_SECRET_ACCESS_KEY")
R2_SCHEME = "r2://"


def relay_r2_conf(source=None):
    """R2 の設定。無ければ None、一部だけ・形が違えば False、そろっていれば dict。"""
    env = os.environ if source is None else source
    vals = [str(env.get(k, "") or "").strip() for k in R2_ENV]
    if not any(vals):
        return None
    if not all(vals):
        return False
    bucket = str(env.get("SUBSK_GW_R2_BUCKET", "") or "").strip() or BUCKET
    if not re.fullmatch(r"[0-9a-f]{32}", vals[0]) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", bucket):
        return False
    return {"account": vals[0], "access_key": vals[1], "secret": vals[2], "bucket": bucket}


def relay_conf(source=None):
    """中継の接続先 (url, key)。R2 は ("r2://<account>/<bucket>", 秘密鍵)。使えなければ None。"""
    env = os.environ if source is None else source
    r2 = relay_r2_conf(env)
    if r2 is False:
        return None
    if r2:
        return (R2_SCHEME + r2["account"] + "/" + r2["bucket"], r2["secret"])
    gw_url = str(env.get("SUBSK_GW_SUPABASE_URL", "") or "").strip().rstrip("/")
    gw_key = str(env.get("SUBSK_GW_SUPABASE_KEY", "") or "").strip()
    if gw_url or gw_key:
        return (gw_url, gw_key) if gw_url and gw_key else None
    url = str(env.get("SUPABASE_URL", "") or "").strip().rstrip("/")
    key = str(env.get("SUPABASE_KEY") or env.get("SUPABASE_SERVICE_KEY")
              or env.get("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
    return (url, key) if url and key else None


def _hmac_sha256(key, text):
    return hmac.new(key, text.encode("utf-8"), hashlib.sha256).digest()


def _sigv4_authorization(method, uri, query, headers, payload_hash, access_key, secret, amz_date, region="auto"):
    """AWS 署名 v4 の Authorization の値。headers は小文字の名前（host を含む）。R2 の地域は auto。"""
    day = amz_date[:8]
    signed = ";".join(sorted(headers))
    canonical = "\n".join([method, uri, query, "".join(f"{k}:{str(headers[k]).strip()}\n" for k in sorted(headers)),
                           signed, payload_hash])
    scope = f"{day}/{region}/s3/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode("utf-8")).hexdigest()])
    k = _hmac_sha256(("AWS4" + secret).encode("utf-8"), day)
    for part in (region, "s3", "aws4_request"):
        k = _hmac_sha256(k, part)
    signature = hmac.new(k, to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, SignedHeaders={signed}, Signature={signature}"


def _r2_request(r2, method, key="", body=None, query=None, timeout=20.0, transport=None):
    """R2 の S3 互換 API を SigV4 で1回呼ぶ。(status, bytes)。標準ライブラリだけで動く。"""
    host = r2["account"] + ".r2.cloudflarestorage.com"
    uri = "/" + r2["bucket"] + ("/" + urllib.parse.quote(key, safe="/-_.~") if key else "")
    q = "&".join(urllib.parse.quote(k, safe="-_.~") + "=" + urllib.parse.quote(str(v), safe="-_.~")
                 for k, v in sorted((query or {}).items()))
    payload = body if isinstance(body, bytes) else (b"" if body is None else str(body).encode("utf-8"))
    payload_hash = hashlib.sha256(payload).hexdigest()
    amz_date = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    headers = {"host": host, "x-amz-content-sha256": payload_hash, "x-amz-date": amz_date}
    if method == "PUT":
        headers["content-type"] = "application/json"
    send = {name: value for name, value in headers.items() if name != "host"}
    send["Authorization"] = _sigv4_authorization(method, uri, q, headers, payload_hash,
                                                 r2["access_key"], r2["secret"], amz_date)
    req = urllib.request.Request("https://" + host + uri + ("?" + q if q else ""),
                                 data=payload if method == "PUT" else None, headers=send, method=method)
    if transport is not None:
        return transport(req, timeout=timeout)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def _r2_list_names(xml_bytes, prefix):
    import xml.etree.ElementTree as ET
    names = []
    for el in ET.fromstring(xml_bytes).iter():
        if el.tag.rsplit("}", 1)[-1] == "Key" and el.text and el.text.startswith(prefix):
            rest = el.text[len(prefix):]
            if rest and "/" not in rest:  # Supabase の一覧と同じく、その下の直接のファイルだけ
                names.append(rest)
    return sorted(names)


def relay_storage(r2, method, path, body=None, timeout=20.0, transport=None):
    """Supabase Storage の REST の形の呼び出しを R2 へ読み替える。(status, bytes)。

    - POST /storage/v1/object/list/<bucket> {"prefix","limit"} → 一覧（[{"name": ...}] の JSON）
    - POST|PUT /storage/v1/object/<bucket>/<key> → 置く（上書き）／ GET → 読む ／ DELETE → 消す（成功は 200 に揃える）
    箱の名前は設定の bucket を使う（path の中の名前は見ない）。
    """
    if not isinstance(r2, dict):
        raise CliFailure("gateway_not_configured")
    options = {"timeout": timeout}
    if transport is not None:
        options["transport"] = transport
    list_prefix, obj_prefix = "/storage/v1/object/list/", "/storage/v1/object/"
    if path.startswith(list_prefix):
        req = body if isinstance(body, dict) else json.loads(body or b"{}")
        prefix = str(req.get("prefix", "") or "")
        if prefix and not prefix.endswith("/"):
            prefix += "/"
        limit = max(1, min(int(req.get("limit", 100) or 100), 1000))
        code, raw = _r2_request(r2, "GET", "", query={"list-type": "2", "prefix": prefix, "max-keys": str(limit)},
                                **options)
        if code != 200:
            return code, raw
        return 200, json.dumps([{"name": n} for n in _r2_list_names(raw, prefix)]).encode("utf-8")
    if not path.startswith(obj_prefix):
        raise ValueError("unsupported relay path")
    rest = path[len(obj_prefix):]
    key = rest.split("/", 1)[1] if "/" in rest else ""
    if not key or ".." in key.split("/"):
        raise ValueError("unsupported relay key")
    if method in {"POST", "PUT"}:
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        return _r2_request(r2, "PUT", key, data, **options)
    if method == "DELETE":
        code, raw = _r2_request(r2, "DELETE", key, **options)
        return (200 if code == 204 else code), raw
    if method == "GET":
        return _r2_request(r2, "GET", key, **options)
    raise ValueError("unsupported relay method")


def _gateway_conf():
    return relay_conf()


def _storage(method,path,body=None):
    conf=_gateway_conf()
    if not conf:
        raise CliFailure("gateway_not_configured")
    url,key=conf
    if url.startswith(R2_SCHEME):
        code,raw=relay_storage(relay_r2_conf(),method,"/storage/v1/object/"+BUCKET+"/"+path,body)
        try:
            return code,(json.loads(raw) if code==200 and raw else {})
        except ValueError:
            return code,{}
    data=json.dumps(body,ensure_ascii=False).encode() if body is not None else None
    req=urllib.request.Request(url+"/storage/v1/object/"+BUCKET+"/"+path,data=data,method=method,
                               headers={"Authorization":"Bearer "+key,"apikey":key,"Content-Type":"application/json","x-upsert":"true"})
    try:
        with urllib.request.urlopen(req,timeout=20) as response:
            raw=response.read()
            return response.status,json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        return exc.code,{}


def _worker_heartbeat(fresh_sec=WORKER_HEARTBEAT_FRESH_SEC):
    """PCワーカーのハートビートを読み、(使えるか, 短い理由) を返す。理由は routing.jsonl と通知の試行欄に残す。"""
    try:
        code,hb=_storage("GET","hb/worker.json")
    except CliFailure as exc:
        return False,str(exc)[:40]
    except (OSError,ValueError) as exc:
        return False,type(exc).__name__
    if code!=200:
        return False,"http"+str(code)
    try:
        age=time.time()-float(hb.get("ts",0))
    except (TypeError,ValueError):
        return False,"bad_ts"
    if hb.get("policy_version")!=POLICY_VERSION or hb.get("routing_version")!=ROUTING_VERSION:
        return False,"version"
    if age>=fresh_sec:
        return False,"age"+str(int(age))+"s"
    return True,""


def _cancel_checkpoint(check):
    if check:
        check()


def _cancel_wait(seconds, check):
    if not check:
        time.sleep(seconds)
        return
    until = time.monotonic() + seconds
    while True:
        check()
        remaining = until - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.25, remaining))


def _gateway_generate(request, cancel_check=None):
    attempts=[]
    for index in range(len(WORKER_CHECK_DELAYS)+1):
        _cancel_checkpoint(cancel_check)
        if index:
            _cancel_wait(WORKER_CHECK_DELAYS[index-1], cancel_check)
        alive,detail=_worker_heartbeat()
        _cancel_checkpoint(cancel_check)
        if alive:
            if attempts:
                # 一瞬の途切れで止めずに済んだ記録（通知は出さない）。
                _record(request,outcome="worker_blink_recovered",attempts=attempts)
            break
        attempts.append({"provider":"worker","attempt":index+1,"reason":"worker_unavailable","heartbeat":detail})
    else:
        _terminal(request,attempts,"worker_unavailable")
    path="req/"+request["id"]+".json"
    payload={**request,"kind":"research" if request["use_search"] else "query","created":time.time(),
             "policy_version":POLICY_VERSION,"max_tokens":request.get("max_tokens",4096)}
    try:
        _cancel_checkpoint(cancel_check)
        code,_=_storage("POST",path,payload)
        _cancel_checkpoint(cancel_check)
        if code not in {200,201}:
            raise CliFailure("queue_write_failed")
        # Worker retries both CLIs. Never time out before that retry budget has elapsed.
        deadline=time.monotonic()+6*(request["timeout"]+30)+2*max(sum(RETRY_DELAYS),sum(USAGE_LIMIT_DELAYS))+600
        last_health=time.monotonic()
        unhealthy_since=None
        health_attempts=[]
        while time.monotonic()<deadline:
            _cancel_wait(3, cancel_check)
            # A completed result is stronger evidence than a delayed heartbeat.
            try:
                code,result=_storage("GET","res/"+request["id"]+".json")
            except OSError:
                code,result=0,{}
            _cancel_checkpoint(cancel_check)
            if code!=200:
                if time.monotonic()-last_health > 30:
                    healthy,detail=_worker_heartbeat(fresh_sec=90)
                    _cancel_checkpoint(cancel_check)
                    last_health=time.monotonic()
                    if healthy:
                        if health_attempts:
                            _record(request,outcome="worker_connection_recovered",attempts=health_attempts)
                        unhealthy_since=None
                        health_attempts=[]
                    else:
                        if unhealthy_since is None:
                            unhealthy_since=last_health
                        health_attempts.append({"provider":"worker","attempt":len(health_attempts)+1,
                                                "reason":"worker_disconnected","heartbeat":detail})
                        if last_health-unhealthy_since>=WORKER_DISCONNECT_GRACE_SEC:
                            _terminal(request,attempts+health_attempts,"worker_disconnected")
                continue
            if result.get("ok") and result.get("text"):
                completed = result.get("payload") or {}
                if (completed.get("_authentication") != "subscription"
                        or completed.get("_provider") not in {"claude", "codex"}
                        or completed.get("_routing_version") != ROUTING_VERSION
                        or (not request.get("allow_fallback", True)
                            and completed.get("_provider") != request["primary"])):
                    _terminal(request,attempts,"billing_route_rejected")
                return result["text"],completed
            _terminal(request,result.get("attempts",[]),result.get("reason","worker_failed"),
                      already_notified=bool(result.get("notification_queued")))
        _terminal(request,attempts,"worker_response_timeout")
    except RequestCancelled:
        # Remove this request only. A worker that already claimed it may finish;
        # its late response cannot advance the cancelled diagram pipeline.
        try:
            _storage("DELETE", path)
        except (OSError, ValueError, CliFailure):
            pass
        raise
    except SubscriptionUnavailable:
        raise
    except (OSError,CliFailure,ValueError):
        _terminal(request,attempts,"gateway_unavailable")


# ── 従量APIへの明示の切り替え（2026-09-28 社長承認「切り替えられるように準備だけ」・既定オフ）──
# スタッフが起動する仕組み（センテンス・図解・ロシア原稿など）を、個人向けサブスクではなく
# 各ツール専用の API キーで動かすためのスイッチ。docs/subscription-terms-review-2026-09.md §6。
# - 指定したツールだけが対象。自動の切り替えではない（サブスクが失敗しても API へは落ちない）。
# - 設定: 環境変数 SUBSK_API_TOOLS（例 "sentence,zukai"・"*"=このプロセスの全ツール）。空なら
#   state_dir()/api_switch.json の {"tools": [...], "openai_key_env": "...", "anthropic_key_env": "..."}。
#   キーの値は、名前で指した環境変数から読む（SUBSK_API_OPENAI_KEY_ENV / SUBSK_API_ANTHROPIC_KEY_ENV）。
# - generate() の入口でだけ判定する。PCワーカー（run_local_request を直接呼ぶ）は対象外のまま。
API_SWITCH_FILE = "api_switch.json"
# 2026-12-08: Sonnet・Haiku も 5.5 に（Haiku 5.5 は Haiku 4.5 より安い・Sonnet 5.5 は Sonnet 5 と同じ料金）
API_CLAUDE_MODELS = {name: LATEST_CLAUDE_MODELS[name] for name in ("opus", "sonnet", "haiku")}
# 旧 API 用の置き換え表。以前 Sol を使っていた Terra の代替先も Astra にそろえる。
# 明示的に API を選んだ場合にも旧 Sol 代替は使わない。スイッチは引き続き既定オフ。
API_OPENAI_MODELS = {"gpt-5.6-luna": "gpt-6-luna", "gpt-5.6-terra": LATEST_CODEX_MODELS["astra"],
                     "gpt-6.1-terra": LATEST_CODEX_MODELS["astra"]}
API_ANTHROPIC_MAX_TOKENS = 64000
API_PAUSE_TURNS = 5


def _api_switch_config():
    conf = {}
    raw = os.environ.get("SUBSK_API_TOOLS", "").strip()
    if not raw:
        try:
            conf = json.loads((state_dir()/API_SWITCH_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            conf = {}
        if not isinstance(conf, dict):
            conf = {}
        tools = conf.get("tools") or []
        raw = ",".join(str(t) for t in tools) if isinstance(tools, list) else ""
    tools = {t.strip() for t in raw.split(",") if t.strip()}
    key_env = {
        "codex": (os.environ.get("SUBSK_API_OPENAI_KEY_ENV") or str(conf.get("openai_key_env") or "")
                  or "SUBSK_OPENAI_API_KEY").strip(),
        "claude": (os.environ.get("SUBSK_API_ANTHROPIC_KEY_ENV") or str(conf.get("anthropic_key_env") or "")
                   or "SUBSK_ANTHROPIC_API_KEY").strip(),
    }
    return {"tools": tools, "key_env": key_env}


def _api_key(conf, provider):
    name = conf["key_env"].get(provider, "")
    return os.environ.get(name, "").strip() if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,99}", name or "") else ""


def api_switch_status():
    """切り替えの状態（真偽値と環境変数の名前だけ。キーの値は返さない）。"""
    conf = _api_switch_config()
    return {"tools": sorted(conf["tools"]),
            "openai_key_env": conf["key_env"]["codex"], "openai_key_present": bool(_api_key(conf, "codex")),
            "anthropic_key_env": conf["key_env"]["claude"], "anthropic_key_present": bool(_api_key(conf, "claude"))}


def _api_enabled_for(request, conf):
    return bool(conf["tools"]) and ("*" in conf["tools"] or request.get("tool") in conf["tools"])


def _api_prompt(request):
    prompt = request["query"]
    if request["use_search"]:
        prompt += "\n\n検索を使って根拠を確認し、参照した出典URLを本文に明記してください。"
    return prompt


def _api_claude(request, route, key):
    import anthropic
    model = API_CLAUDE_MODELS.get(route["model"], route["model"])
    if not model.startswith("claude-"):
        raise CliFailure("api_model_unsupported")
    content = []
    for attachment in request.get("attachments", []):
        kind = "document" if attachment["media_type"] == "application/pdf" else "image"
        content.append({"type": kind, "source": {"type": "base64", "media_type": attachment["media_type"],
                                                   "data": attachment["data"]}})
    content.append({"type": "text", "text": _api_prompt(request)})
    kwargs = {"model": model, "max_tokens": API_ANTHROPIC_MAX_TOKENS,
              "system": [{"type": "text", "text": request["system"] or " ", "cache_control": {"type": "ephemeral"}}],
              "messages": [{"role": "user", "content": content}]}
    extra = {}
    # Haiku 4.5 は adaptive thinking・effort を受け付けない。Haiku 5.5 は受け付ける（2026-12-08）
    if not model.startswith(("claude-haiku-4", "claude-3")):
        effort = route["effort"]
        if effort == "xhigh" and not _claude_supports_xhigh(model):
            effort = "high"
        extra = {"thinking": {"type": "adaptive"}, "output_config": {"effort": effort}}
    if request["use_search"]:
        search_type = "web_search_20250305" if "haiku" in model else "web_search_20260209"
        kwargs["tools"] = [{"type": search_type, "name": "web_search", "max_uses": 10}]
    client = anthropic.Anthropic(api_key=key, timeout=float(request["timeout"]), max_retries=2)
    totals = {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 0,
              "cache_read_input_tokens": 0, "web_search_requests": 0}
    texts = []
    for _ in range(API_PAUSE_TURNS):
        with client.messages.stream(**kwargs, extra_body=extra or None) as stream:
            message = stream.get_final_message()
        usage = message.usage
        for field in ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"):
            totals[field] += int(getattr(usage, field, 0) or 0)
        server = getattr(usage, "server_tool_use", None)
        totals["web_search_requests"] += int(getattr(server, "web_search_requests", 0) or 0)
        if message.stop_reason == "refusal":
            raise CliFailure("api_refusal")
        texts += [block.text for block in message.content if getattr(block, "type", "") == "text"]
        if message.stop_reason != "pause_turn":
            break
        kwargs["messages"] = kwargs["messages"] + [{"role": "assistant", "content": message.content}]
    if message.stop_reason == "max_tokens":
        raise CliFailure("output_too_long")
    text = "".join(texts).strip()
    if not text:
        raise CliFailure("api_empty_response")
    return text, {"usage": totals, "model": model}


def _api_openai(request, route, key):
    import openai
    model = API_OPENAI_MODELS.get(route["model"], route["model"] or LATEST_CODEX_MODELS["astra"])
    content = [{"type": "input_text", "text": _api_prompt(request)}]
    for index, attachment in enumerate(request.get("attachments", [])):
        data_url = "data:" + attachment["media_type"] + ";base64," + attachment["data"]
        if attachment["media_type"] == "application/pdf":
            content.append({"type": "input_file", "filename": f"input_{index}.pdf", "file_data": data_url})
        else:
            content.append({"type": "input_image", "image_url": data_url})
    kwargs = {"model": model, "instructions": request["system"],
              "input": [{"role": "user", "content": content}], "reasoning": {"effort": route["effort"]}}
    if request["use_search"]:
        kwargs["tools"] = [{"type": "web_search"}]
    client = openai.OpenAI(api_key=key, timeout=float(request["timeout"]), max_retries=2)
    response = client.responses.create(**kwargs)
    if getattr(response, "status", "completed") not in ("completed", None):
        raise CliFailure("api_incomplete")
    text = (response.output_text or "").strip()
    if not text:
        raise CliFailure("api_empty_response")
    usage = response.usage
    details = getattr(usage, "input_tokens_details", None)
    out_details = getattr(usage, "output_tokens_details", None)
    return text, {"usage": {"input_tokens": int(usage.input_tokens or 0),
                            "cached_input_tokens": int(getattr(details, "cached_tokens", 0) or 0),
                            "output_tokens": int(usage.output_tokens or 0),
                            "reasoning_output_tokens": int(getattr(out_details, "reasoning_tokens", 0) or 0)},
                  "model": model}


def _api_failure_code(exc):
    if isinstance(exc, CliFailure):
        return exc.code
    status = getattr(exc, "status_code", None)
    if status in (401, 403):
        return "api_auth_failed"
    if status == 429:
        return "usage_limit"
    if status == 400:
        return "api_bad_request"
    if "timeout" in type(exc).__name__.lower():
        return "timeout"
    return "api_error"


def run_api_request(request, conf=None, cancel_check=None):
    """切り替え済みツールの要求を、専用キーの従量APIで実行する。キーが無い提供元は使わない。"""
    conf = conf or _api_switch_config()
    _cancel_checkpoint(cancel_check)
    primary = request.get("primary", "claude")
    other = "codex" if primary == "claude" else "claude"
    providers = [primary] + ([other] if request.get("allow_fallback", True) else [])
    providers = [p for p in providers if _api_key(conf, p)]
    attempts = []
    if not providers:
        attempts.append({"provider": "api", "attempt": 1, "reason": "api_key_missing"})
        _terminal(request, attempts, "api_key_missing")
    started_all = time.monotonic()
    for provider in providers:
        _cancel_checkpoint(cancel_check)
        route = resolve_route(request, provider)
        started = time.monotonic()
        try:
            call = _api_claude if provider == "claude" else _api_openai
            text, result = call(request, route, _api_key(conf, provider))
        except Exception as exc:
            _cancel_checkpoint(cancel_check)
            reason = _api_failure_code(exc)
            item = {"provider": provider, "attempt": 1, "reason": reason, "billing": "api_key",
                    "elapsed_s": round(time.monotonic()-started, 1), "error": type(exc).__name__, **route}
            attempts.append(item)
            _record(request, outcome="retry_failed", **item)
            continue
        _cancel_checkpoint(cancel_check)
        if request.get("protocol_tools"):
            _parse_protocol(text, request["protocol_tools"])
        # outcome は "completed_api"（サブスク利用量の画面は "completed" だけをサブスク分として数える）
        _record(request, outcome="completed_api", provider=provider, attempt=1, billing="api_key",
                elapsed_s=round(time.monotonic()-started, 1), total_elapsed_s=round(time.monotonic()-started_all, 1),
                requested_model=request.get("model"), **{**route, "model": result["model"]}, usage=result["usage"])
        payload = {"usage": result["usage"], "result": text, "is_error": False, "_provider": provider,
                   "_authentication": "api_key", "_billing": "api_key", "_policy_version": POLICY_VERSION,
                   "_requested_model": request.get("model"), "_model": result["model"], "_effort": route["effort"],
                   "_workload": route["workload"], "_routing_version": ROUTING_VERSION, "_attempts": attempts}
        return text, payload
    _cancel_checkpoint(cancel_check)
    _terminal(request, attempts, "api_unavailable")


def generate(system,query,*,model=None,primary=None,use_search=False,timeout=900,
             tool="workflow",label="",channel="",job_id="",attachments=None,effort=None,max_tokens=4096,protocol_tools=None,
              workload="",fallback_model=None,allow_fallback=True,notify=True,cancel_check=None,card=""):
    _cancel_checkpoint(cancel_check)
    if not isinstance(allow_fallback, bool):
        raise ValueError("allow_fallback must be a boolean")
    if primary is not None and primary not in {"claude", "codex"}:
        raise ValueError("primary must be claude or codex")
    if workload and workload not in WORKLOAD_PROFILES:
        raise ValueError("Unknown subscription workload: " + workload)
    model=model or WORKLOAD_PROFILES.get(workload, {}).get("model", "sonnet")
    request={"id":uuid.uuid4().hex,"job_id":job_id or JOB_ID.get(),"system":flatten(system),"query":flatten(query),
             "model":model,"primary":primary or ("codex" if str(model).startswith(("gpt-","o3","o4")) or is_sol_model(model) else "claude"),
             "use_search":bool(use_search),"timeout":max(30,int(timeout or 900)),"tool":tool,"label":label,
             "channel":channel,"card":clean_card(card or CARD.get()),"attachments":attachments or [],"effort":effort,"max_tokens":max_tokens,
             "protocol_tools":protocol_tools or [], "workload":workload, "fallback_model":fallback_model,
              "routing_version":ROUTING_VERSION,"allow_fallback":allow_fallback,"notify":bool(notify)}
    for provider in ("claude", "codex"):
        request[provider+"_effort"]=resolve_route(request, provider)["effort"]
    # Older workers require a non-null --effort. New workers use the provider-specific fields.
    request["effort"]=request["effort"] or request[request["primary"]+"_effort"]
    start_notification_pump()
    conf=_api_switch_config()
    if _api_enabled_for(request,conf):
        return run_api_request(request,conf,cancel_check=cancel_check)
    if cli_path("claude") or cli_path("codex"):
        return run_local_request(request,cancel_check=cancel_check)
    if _gateway_conf():
        return _gateway_generate(request, cancel_check=cancel_check)
    return run_local_request(request,cancel_check=cancel_check)  # records both missing binaries and notifies


def notify_group_stopped(*, tool, label, job_id, reason, attempts):
    """notify=False で個別の通知を止めた呼び出しが、まとめて全部失敗した時に1件だけ通知する(2026-09-28)。"""
    request={"id":uuid.uuid4().hex,"tool":tool,"label":label,"job_id":job_id or ""}
    notice_id=enqueue_notice(request,attempts,reason)
    with contextlib.suppress(OSError,sqlite3.Error):
        flush_notifications()
    _record(request,outcome="group_stopped",reason=reason,attempts=attempts,notification_queued=True)
    return notice_id


def file_attachment(path):
    path=Path(path)
    media={".pdf":"application/pdf",".png":"image/png",".jpg":"image/jpeg",".jpeg":"image/jpeg",".webp":"image/webp"}.get(path.suffix.lower())
    if not media:
        raise ValueError("Unsupported attachment type")
    return {"media_type":media,"data":base64.b64encode(path.read_bytes()).decode("ascii")}


class Response(SimpleNamespace):
    def model_dump(self):
        return {"id":self.id,"type":"message","role":"assistant","model":self.model,"stop_reason":self.stop_reason,
                "content":[vars(b) for b in self.content],"usage":vars(self.usage)}


def _parse_protocol(text,tools):
    try:
        raw=text.strip()
        if raw.startswith("```"):
            raw=re.sub(r"^```(?:json)?\s*|\s*```$","",raw)
        data=json.loads(raw)
        blocks=data["content"]
        if not isinstance(blocks,list) or not blocks:raise ValueError()
        allowed={t["name"]:t for t in tools}
        for block in blocks:
            if block.get("type")=="text" and isinstance(block.get("text"),str):continue
            if (block.get("type")!="tool_use" or block.get("name") not in allowed
                or not isinstance(block.get("input"),dict)):raise ValueError()
            required=allowed[block["name"]].get("input_schema",{}).get("required",[])
            if any(k not in block["input"] for k in required):raise ValueError()
            block["id"]=str(block.get("id") or "cli_tool_"+uuid.uuid4().hex)
        return blocks
    except (ValueError,KeyError,TypeError,AttributeError):
        raise CliFailure("invalid_tool_protocol") from None


def messages_create(*,tool="workflow",label="",channel="",job_id="",**kwargs):
    messages=kwargs.get("messages",[])
    attachments=[]
    for message in messages:
        if not isinstance(message.get("content"),list):
            continue
        for block in message["content"]:
            if block.get("type") in {"image","document"}:
                source=block.get("source",{})
                if source.get("type")!="base64":
                    raise ValueError("Only explicit base64 attachments are supported")
                attachments.append({"media_type":source["media_type"],"data":source["data"]})
    tools=kwargs.get("tools") or []
    custom=[t for t in tools if t.get("input_schema")]
    web=any(str(t.get("type","")).startswith("web_search") for t in tools)
    if any(t not in custom and not str(t.get("type","")).startswith("web_search") for t in tools):
        raise ValueError("Unsupported tool type")
    system=flatten(kwargs.get("system",""))
    if custom:
        system += ('\n\n次のアプリ固有ツールは実行せず、必要な呼び出しをJSONで返してください。'
                   '呼び出しの実行と結果はホストアプリが担当します。'
                   '\nツール定義: '+json.dumps(custom,ensure_ascii=False)+
                   '\n応答形式はJSONオブジェクトのみ: {"content":[{"type":"text","text":"返答"}]}'
                   ' または {"content":[{"type":"tool_use","id":"一意ID","name":"ツール名","input":{}}]}。'
                   '\n実行していない操作を完了したと答えないでください。')
    text,payload=generate(system,messages,model=kwargs.get("model"),primary=kwargs.get("primary"),
                          use_search=web,timeout=kwargs.get("timeout") or 900,
                           workload=kwargs.get("workload", ""),effort=kwargs.get("effort"),fallback_model=kwargs.get("fallback_model"),
                          allow_fallback=kwargs.get("allow_fallback", True),
                          tool=tool,label=label,channel=channel,job_id=job_id,attachments=attachments,max_tokens=kwargs.get("max_tokens",4096),protocol_tools=custom)
    usage=payload.get("usage",{})
    content=[SimpleNamespace(**b) for b in _parse_protocol(text,custom)] if custom else [SimpleNamespace(type="text",text=text)]
    return Response(id="cli-"+uuid.uuid4().hex,content=content,
                    stop_reason="tool_use" if any(b.type=="tool_use" for b in content) else "end_turn",model=payload.get("_provider","cli")+"/subscription",
                    usage=SimpleNamespace(input_tokens=usage.get("input_tokens",0),output_tokens=usage.get("output_tokens",0),
                                          cache_read_input_tokens=usage.get("cache_read_input_tokens",usage.get("cached_input_tokens",0)),
                                          cache_creation_input_tokens=usage.get("cache_creation_input_tokens",0)),
                    _subscription_payload=payload)


class _Stream:
    def __init__(self, kwargs, async_mode=False):
        self.kwargs=kwargs
        self.async_mode=async_mode
    def __enter__(self):
        self.response=messages_create(**self.kwargs)
        self.text_stream=iter([self.response.content[0].text])
        return self
    def __exit__(self,*args):
        return False
    def __iter__(self):
        return iter(())
    def get_final_message(self):
        return self._async_final() if self.async_mode else self.response
    async def _async_final(self):
        return self.response
    async def __aenter__(self):
        self.response=await asyncio.to_thread(messages_create,**self.kwargs)
        return self
    async def __aexit__(self,*args):
        return False
    def __aiter__(self):
        return self
    async def __anext__(self):
        raise StopAsyncIteration


class SubscriptionClient:
    """Small Messages-compatible adapter; api_key is deliberately ignored."""
    def __init__(self,*args,tool="workflow",channel="",**kwargs):
        self.tool=tool
        self.channel=channel
        self.job_id=kwargs.get("job_id") or JOB_ID.get()
        self.options={key:kwargs[key] for key in ("timeout", "workload", "effort", "fallback_model", "primary", "allow_fallback") if key in kwargs}
        self.messages=self
    def _request_kwargs(self,kwargs):
        return {"tool":self.tool,"channel":self.channel,"job_id":self.job_id,
                **self.options,**kwargs}
    def with_options(self,**kwargs):
        return type(self)(tool=self.tool,channel=self.channel,job_id=self.job_id,
                          **{**self.options,**kwargs})
    def create(self,**kwargs):
        return messages_create(**self._request_kwargs(kwargs))
    def stream(self,**kwargs):
        return _Stream(self._request_kwargs(kwargs))
    def close(self):
        pass
    def __enter__(self):
        return self
    def __exit__(self,*args):
        return False


class AsyncSubscriptionClient(SubscriptionClient):
    async def create(self,**kwargs):
        return await asyncio.to_thread(messages_create,**self._request_kwargs(kwargs))
    def stream(self,**kwargs):
        return _Stream(self._request_kwargs(kwargs),async_mode=True)
    async def close(self):
        pass
    async def __aenter__(self):
        return self
    async def __aexit__(self,*args):
        return False


class _JsonResponse:
    status = status_code = 200
    def __init__(self,value):
        self.value=value
    def read(self):
        return json.dumps(self.value,ensure_ascii=False).encode("utf-8")
    def json(self):
        return self.value
    def raise_for_status(self):
        pass
    def __enter__(self):
        return self
    def __exit__(self,*args):
        return False


def urlopen(request,*args,**kwargs):
    """Compatibility for legacy urllib callers. Anthropic Messages never reaches HTTP."""
    url=request.full_url if isinstance(request,urllib.request.Request) else str(request)
    if urllib.parse.urlparse(url).hostname=="api.anthropic.com" and "/messages" in url:
        data=json.loads(request.data.decode("utf-8"))
        caller=sys._getframe(1)
        tool=Path(caller.f_code.co_filename).parent.name+"/"+caller.f_code.co_name
        return _JsonResponse(messages_create(tool=tool,**data).model_dump())
    return urllib.request.urlopen(request,*args,**kwargs)


def requests_post(url,*args,**kwargs):
    if urllib.parse.urlparse(url).hostname=="api.anthropic.com" and "/messages" in url:
        data=kwargs.get("json")
        if data is None:
            data=json.loads(kwargs.get("data") or args[0])
        caller=sys._getframe(1)
        tool=Path(caller.f_code.co_filename).parent.name+"/"+caller.f_code.co_name
        return _JsonResponse(messages_create(tool=tool,**data).model_dump())
    import requests
    return requests.post(url,*args,**kwargs)
