#!/usr/bin/env python3
"""図解スタジオ（旧 図解つくーる） - Flask Web アプリケーション

シンプルな1機能アプリ:
  原稿アップロード → N 枚の図解画像を並列生成 → ZIP ダウンロード
"""

import functools
import json
import os
import re
import secrets
import shutil
import tempfile
import threading
import zipfile
from collections import OrderedDict
from io import BytesIO
from datetime import datetime, timedelta
from pathlib import Path

from flask import (
    Flask,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    send_file,
    send_from_directory,
    session,
    url_for,
)

from utils import decode_text, load_env, load_json, save_json, saved_title
from pipeline import DiagramPipeline
from job_control import Cancellation, JobCancelled
from generator import (PROVIDER_NANOBANANA, PROVIDER_GPT_IMAGE, VALID_PROVIDERS,
                       OPENAI_IMAGE_MODEL_CHOICES, DEFAULT_GEMINI_MODEL, resolve_openai_image_model, resolve_edit_model)
from prompter import CANDIDATE_MODES, MAP_MODES
import card_preview
import cloudflare_access
import director_routes
import image_edit
import image_errors
import map_renderer
import photo_frame
import retention
import resource_diagnostics
import retry_missing
import storage_space
import subscription_runtime
import job_health
from image_resources import IMAGE_TASK_LIMIT
from safe_paths import job_directory, contained_path


PROJECT_ROOT = Path(__file__).parent


def _resolve_output_root() -> Path:
    """生成物の保存先ルート。Render Disk があればそちらを使う（再起動しても消えない）。

    優先順: DATA_DIR 環境変数 → /data（Render Disk の標準マウント先）→ プロジェクト直下。
    ディスク未接続の環境（ローカル等）では従来どおり動く。
    """
    env_dir = os.environ.get("DATA_DIR", "").strip()
    if env_dir:
        p = Path(env_dir)
        p.mkdir(parents=True, exist_ok=True)
        return p
    p = Path("/data")
    if p.exists():
        return p
    return PROJECT_ROOT


OUTPUT_DIR = _resolve_output_root() / "output"
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

# .env をロード
load_env(PROJECT_ROOT)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024  # 20MB
app.secret_key = os.environ.get("SECRET_KEY", secrets.token_hex(32))
# 放置してもログアウトされないように（家事等の合間の運用向け）。
# ※Render 側で SECRET_KEY を設定しないと、再起動時に全セッションが無効化される点に注意
app.permanent_session_lifetime = timedelta(hours=12)

APP_PASSWORD = os.environ.get("APP_PASSWORD", "")

# ジョブ状態（メモリ）
_jobs: dict[str, dict] = {}
_job_logs: dict[str, list] = {}
_jobs_lock = threading.RLock()
_active_jobs = set()  # The production service uses one Gunicorn worker, eight threads.
TERMINAL_STATUSES = {"completed", "error", "cancelled", "interrupted"}
_recovery_lock = threading.Lock()
_recovered_roots = set()


# ====== 認証 ======
@app.before_request
def accept_cloudflare_access():
    """旧入口を閉じ、画面・APIのすべてでCloudflareの証明を毎回検証する。"""
    return cloudflare_access.enforce_studio_access(
        "https://zukai.apprendre.jp", health_paths=("/version", "/api/subsk-health"))


@app.before_request
def validate_job_path():
    job_id = (request.view_args or {}).get("job_id")
    if job_id is not None and job_directory(OUTPUT_DIR, job_id) is None:
        return jsonify({"error": "ジョブが見つかりません"}), 404


def login_required(f):
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        if not APP_PASSWORD:
            return f(*args, **kwargs)
        if not session.get("authenticated"):
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated


import first_use
import production_history
production_history.install(app, login_required, lambda: OUTPUT_DIR, diagram=True)


@app.route("/settings/api-usage")
@app.route("/api/key-attribution")
@login_required
def key_attribution():
    """ログイン後の課金先診断。キー本体は返さない。"""
    if not APP_PASSWORD:
        return jsonify({"error": "診断にはアプリのログイン設定が必要です。"}), 403
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    data = {
        "service": "zukai-tool", "provider": "gemini", "configured": bool(key),
        "key_suffix": key[-4:] if len(key) > 4 else "",
        "source_env": "GEMINI_API_KEY" if key else None,
    }
    if request.path == "/settings/api-usage":
        response = make_response(render_template("api_usage.html", audit=data))
    else:
        response = jsonify(data)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/version")
def version():
    """Render が実際にどの版を動かしているかの軽量診断（認証不要・秘密情報なし）。"""
    from extractor import CLAUDE_MODEL as EXTRACTOR_MODEL, MAP_SHARE_LIMIT
    from prompter import CLAUDE_MODEL as PROMPTER_MODEL
    import retype
    import subscription_runtime
    from PIL import __version__ as pillow_version
    storage = retention.load_state(OUTPUT_DIR)
    return jsonify({
        "production_history": {"policy": production_history.PURPOSE, "published_days": 30,
                               "include_adopted": True, "keep_instructions": True},
        "service": "zukai-tool",
        "pillow_version": pillow_version,
        "file_boundary_version": 1,
        "git_commit": os.environ.get("RENDER_GIT_COMMIT", ""),
        "openai_image_models": [m for m, _ in OPENAI_IMAGE_MODEL_CHOICES],
        "routing_version": subscription_runtime.ROUTING_VERSION,
        "editorial_models": {"selection": EXTRACTOR_MODEL, "design": PROMPTER_MODEL},
        "image_review_enabled": False,
        "pipeline_phases": 3,
        "partial_download_enabled": True,
        "grid_preview_max_side": card_preview.MAX_SIDE,
        "realphoto_frame": {"aspect": "16:9", "legacy_export": True},
        "memory_safety": {"version": 3, "image_task_limit": IMAGE_TASK_LIMIT,
                          "scope": "process", "explicit_image_close": True,
                          "terminal_cache_release": True, "resource_logging": True,
                          "edit_pixel_limit": 1, "edit_response_streaming": True,
                          "collect_after_image": True, "return_unused_pages": True},
        "restart_recovery": {"version": 1, "preserves_images": True, "automatic_resume": False},
        "edit_queue": {"version": 1, "owner_tracking": True, "request_timeout_seconds": 180},
        "job_cancellation": {"version": 1, "whole_job": True, "preserves_images": True,
                             "restart_settings": True, "inflight_requests_may_finish": True},
        "missing_image_retry": {"version": 1, "preserves_completed": True, "confirmation_required": True},
        "wait_guidance": {"version": 1, "after_seconds": job_health.WAIT_SECONDS, "automatic_cancel": False},
        "selection_workflow": {"version": 1, "chapter_filter": True, "unselected_groups": True,
                               "revision_marks": True, "browser_resume": True},
        # 地図の出しすぎ対策と、別の種類で作り直すボタン（2026-10-14）
        "map_fit": {"version": 1, "map_share_limit": MAP_SHARE_LIMIT, "place_name_alone_is_not_map": True,
                    "retype_targets": list(retype.TARGETS), "retype_concurrency": image_edit.RETYPE_CONCURRENCY,
                    "learns_from_retype": True},
        "diagram_regeneration": {"version": 1, "alternative_composition": True, "preserves_original": True},
        # 画像の保存先の使用率（直近の計測・0〜1）と、いまの空き。満ちる前に気づけるよう、数字だけを出す
        "image_storage": {"usage_ratio": storage.get("usage_ratio"), "measured_at": storage.get("at"),
                          **storage_space.numbers(OUTPUT_DIR)},
        "llm_billing": "subscription_cli_only", "llm_api_fallback": False,
        # 従量APIへの明示の切り替え（既定オフ・2026-09-28）。ツール名・環境変数の名前・真偽値だけ
        "llm_api_switch": subscription_runtime.api_switch_status(),
        "default_image_model": resolve_openai_image_model(),
        "edit_image_model": resolve_edit_model(),
        "director_tools": {"candidates": list(CANDIDATE_MODES), "map_renderer": map_renderer.enabled(),
                           "retention_days": 30, "retention_keeps_adopted": False,
                           "edits": sorted(image_edit.ACTIONS), "adoption": True},
    })


@app.route("/api/trello-source")
@login_required
def api_trello_source():
    """ハブの案件から開いた時、カードにある原稿の本文を読む（原稿欄に入れるだけ・生成はしない・2026-10-22）。"""
    import trello_source
    card = subscription_runtime.clean_card(request.args.get("card", ""))
    try:
        data = trello_source.load("russia", cloudflare_access.verified_email(request.headers),
                                  "https://trello.com/c/" + card if card else "",
                                  resource=request.args.get("resource", "")[:500])
        resp = jsonify(ok=True, **data)
    except trello_source.SourceError as exc:
        resp = jsonify(ok=False, error=str(exc))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/api/subsk-health")
def api_subsk_health():
    """サブスクLLMゲートウェイの状態確認 (2026-08-13・shiryou-tool と同型)。真偽値のみ。

    gateway_enabled = SUPABASE_URL/KEY が設定済みか (Render環境変数の反映確認)
    worker_alive    = 社長PCのワーカーのハートビートが60秒以内か (転送路の生存確認)
    """
    try:
        from subsk_gateway import _conf, _worker_alive
        import subscription_runtime
        enabled = _conf() is not None
        return jsonify({
            "gateway_enabled": enabled,
            "worker_alive": _worker_alive() if enabled else False,
            "routing_version": subscription_runtime.ROUTING_VERSION,
            "llm_billing": "subscription_cli_only", "llm_api_fallback": False,
        })
    except Exception as e:
        return jsonify({"gateway_enabled": False, "worker_alive": False,
                        "error": type(e).__name__})


@app.route("/login", methods=["GET", "POST"])
def login():
    if not APP_PASSWORD:
        return redirect(url_for("index"))
    if session.get("authenticated"):
        return redirect(url_for("index"))
    error = None
    if request.method == "POST":
        if request.form.get("password", "") == APP_PASSWORD:
            session.permanent = True  # 12時間持続（ブラウザを閉じても維持）
            session["authenticated"] = True
            return redirect(url_for("index"))
        error = "パスワードが正しくありません"
    return render_template("login.html", error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ====== ジョブ管理 ======
@app.before_request
def start_retention_once():
    # 容量の計測のみ。整理は公開確認を受けたときに限る。
    retention.start_scheduler(OUTPUT_DIR)


@app.after_request
def prevent_stale_progress(response):
    if request.path.startswith("/materials/diagram"):
        # The editor stays on its own origin, including every API request.
        response.headers["Content-Security-Policy"] = "frame-ancestors 'self' https://sozai.apprendre.jp"
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Referrer-Policy"] = "same-origin"
    if request.path.startswith(("/api/", "/progress/")) or request.path == "/version":
        response.headers["Cache-Control"] = "no-store"
    return response


def _set_job_state(job_id: str, **kwargs):
    with _jobs_lock:
        state = _get_job_state(job_id)
        if kwargs.get("status") in {"running", "completed"}:
            Cancellation(OUTPUT_DIR / job_id).check()
        if state.get("status") in TERMINAL_STATUSES:
            return
        if any(key in kwargs and kwargs[key] != state.get(key) for key in ("phase", "message", "percent")):
            kwargs.setdefault("last_progress_at", datetime.now().isoformat())
        phase_changed = "phase" in kwargs and kwargs["phase"] != state.get("phase")
        state.update(kwargs)
        state["updated_at"] = datetime.now().isoformat()
        save_json(OUTPUT_DIR / job_id / "job.json", state)
        if state.get("status") in TERMINAL_STATUSES:
            _jobs.pop(job_id, None)
            _job_logs.pop(job_id, None)
        else:
            _jobs[job_id] = state
        if phase_changed:
            resource_diagnostics.record("phase", "generation", active_jobs=len(_active_jobs))


def _job_elapsed_seconds(job_id: str, state: dict):
    """開始から終了（実行中なら今）までの秒数。開始時刻が分からなければ None。"""
    try:
        started_at = state.get("attempt_started_at") or state.get("started_at")
        started = datetime.fromisoformat(started_at) if started_at else datetime.strptime(job_id[:15], "%Y%m%d_%H%M%S")
    except (ValueError, TypeError):
        return None
    end = datetime.now()
    if state.get("status") in TERMINAL_STATUSES and state.get("updated_at"):
        try:
            end = datetime.fromisoformat(state["updated_at"])
        except ValueError:
            pass
    seconds = int((end - started).total_seconds())
    return seconds if 0 <= seconds < 7 * 24 * 3600 else None


def _get_job_state(job_id: str) -> dict:
    # 複数のGunicornワーカーと再起動後も、保存済みの最新状態を優先する。
    state = load_json(OUTPUT_DIR / job_id / "job.json", {})
    if isinstance(state, dict) and state:
        return state
    with _jobs_lock:
        if job_id in _jobs:
            return dict(_jobs[job_id])
    return {}


def _job_dir_for(job_id):
    path = job_directory(OUTPUT_DIR, job_id)
    if path is None or not path.is_dir():
        return None
    return path


def _finish_cancelled(job_id):
    """Called after this job's local workers have drained; keep all saved results."""
    with _jobs_lock:
        if _get_job_state(job_id).get("status") in TERMINAL_STATUSES:
            return
        job_dir = OUTPUT_DIR / job_id
        items = _image_snapshot(job_dir)["items"]
        for item in items:
            if item.get("status") not in {"ok", "failed"}:
                item.update(status="cancelled", success=False)
        succeeded = sum(i.get("status") == "ok" for i in items)
        failed = sum(i.get("status") == "failed" for i in items)
        cancelled = sum(i.get("status") == "cancelled" for i in items)
        save_json(job_dir / "images_progress.json", {"items": items, "updated_at": datetime.now().isoformat()})
        manifest = load_json(job_dir / "manifest.json", {})
        manifest.update(status="cancelled", title=saved_title(job_dir, manifest) or job_id,
                        items=items, succeeded=succeeded, failed=failed, cancelled=cancelled,
                        images_planned=len(items), completed_at=datetime.now().isoformat())
        save_json(job_dir / "manifest.json", manifest)
        _set_job_state(job_id, status="cancelled", title=manifest["title"], succeeded=succeeded,
                       failed=failed, cancelled=cancelled,
                       message=f"中止しました。完成済み {succeeded}枚は保存されています。")
        _add_log(job_id, "system", f"ジョブを中止（完成済み {succeeded}枚を保持）")


def _finish_stopped(job_id: str, message: str):
    """思わぬ失敗で止まった回。題・できた枚数・予定の枚数を残してから「エラー」にする。

    以前は残しておらず、作成画面の履歴でも生成の画面でも、どの原稿の何枚までできた回か分からなかった（2026-12-24）。
    枚数を数えられない・書けない時も、止まったことは必ず書く。
    """
    kept = {}
    try:
        job_dir = OUTPUT_DIR / job_id
        items = _image_snapshot(job_dir)["items"]
        title = saved_title(job_dir, _get_job_state(job_id))
        kept = {"title": title} if title else {}
        if items:
            counts = {"succeeded": sum(i.get("status") == "ok" for i in items),
                      "failed": sum(i.get("status") == "failed" for i in items)}
            kept.update(counts, target_count=len(items))
            manifest = load_json(job_dir / "manifest.json", {})
            if manifest:  # 前に終わりまで進んだ回の「未生成分だけ再生成」。前の枚数のまま残さない
                save_json(job_dir / "manifest.json", {**manifest, **counts})
    except Exception as exc:
        print(f"  [warn] 止まった回の枚数を残せませんでした: {type(exc).__name__}", flush=True)
    _set_job_state(job_id, status="error", message=message, **kept)


def _add_log(job_id: str, category: str, message: str, detail: str = ""):
    entry = {
        "time": datetime.now().strftime("%H:%M:%S"),
        "category": category,
        "message": message,
        "detail": detail,
    }
    with _jobs_lock:
        logs = _job_logs.get(job_id)
        if logs is None:
            logs = load_json(OUTPUT_DIR / job_id / "logs.json", [])
        logs.append(entry)
        try:
            save_json(OUTPUT_DIR / job_id / "logs.json", logs)
        except OSError:
            pass
        if job_id in _active_jobs and _get_job_state(job_id).get("status") not in TERMINAL_STATUSES:
            _job_logs[job_id] = logs
        else:
            _job_logs.pop(job_id, None)


def _release_job_resources(job_id, operation):
    with _jobs_lock:
        _active_jobs.discard(job_id)
        _jobs.pop(job_id, None)
        _job_logs.pop(job_id, None)
        active = len(_active_jobs)
    resource_diagnostics.record("finished", operation, active_jobs=active)


def _recovery_metadata(path, default):
    """During recovery an unreadable file must never be mistaken for an empty one."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    if not isinstance(value, dict):
        raise ValueError(f"Invalid object in {path.name}")
    items = value.get("items")
    if items is not None and (not isinstance(items, list) or any(not isinstance(item, dict) for item in items)):
        raise ValueError(f"Invalid items in {path.name}")
    return value


def _recover_interrupted_job(directory):
    state = _recovery_metadata(directory / "job.json", {})
    if directory.name in _active_jobs or state.get("status") not in {"queued", "running", "cancelling"}:
        return False
    manifest = _recovery_metadata(directory / "manifest.json", {})
    items = _image_snapshot(directory, read_metadata=_recovery_metadata)["items"]
    for item in items:
        if item.get("status") not in {"ok", "failed"}:
            item.update(status="interrupted", success=False)
    succeeded = sum(i.get("status") == "ok" for i in items)
    failed = sum(i.get("status") == "failed" for i in items)
    # Preserve the exact pre-recovery metadata before replacing any of the records.
    history = directory / "recovery_history" / secrets.token_hex(8)
    history.mkdir(parents=True)
    for name in ("job.json", "images_progress.json", "manifest.json"):
        source = directory / name
        if source.is_file():
            shutil.copy2(source, history / name)
    now = datetime.now().isoformat()
    save_json(directory / "images_progress.json", {"items": items, "updated_at": now})
    manifest.update(status="interrupted", items=items, succeeded=succeeded, failed=failed,
                    images_planned=len(items), interrupted_at=now)
    save_json(directory / "manifest.json", manifest)
    state.update(status="interrupted", updated_at=now, interrupted_at=now,
                 succeeded=succeeded, failed=failed,
                 message=f"サーバーの再起動で中断しました。完成済み {succeeded}枚は保存されています。未生成分の再生成、または設定を直した作り直しを選べます。")
    save_json(directory / "job.json", state)
    _add_log(directory.name, "system", "サーバー再起動による中断を検出。完成画像を保持しました。")
    _release_job_resources(directory.name, "startup")
    return True


def recover_interrupted_jobs():
    """Run once at worker startup, before accepting requests (one worker only).

    A new worker has no surviving pipeline/edit threads. Do not infer a restart
    from elapsed time, and never restart paid work automatically.
    """
    root = OUTPUT_DIR.resolve()
    with _recovery_lock, _jobs_lock:
        identity = (os.getpid(), root)
        if identity in _recovered_roots:
            return
        image_edit.bind_worker()
        image_edit.release_previous_worker_lock(root / retention.LOCK_NAME)
        recovered_jobs = recovered_edits = 0
        for directory in sorted(root.iterdir()):
            if directory.is_symlink() or not directory.is_dir():
                continue
            try:
                recovered_edits += image_edit.recover_interrupted_edits(directory)
                recovered_jobs += int(_recover_interrupted_job(directory))
            except (OSError, ValueError, TypeError, KeyError) as exc:
                job_id = directory.name if retention.JOB_ID_RE.fullmatch(directory.name) else "(unknown)"
                app.logger.warning("Skipped recovery for job %s (%s)", job_id, type(exc).__name__)
        _recovered_roots.add(identity)
        resource_diagnostics.record("recovered", "startup", recovered_jobs=recovered_jobs,
                                    recovered_edits=recovered_edits)


def _completed_images(result_dir: Path) -> list[Path]:
    """保存が完了した画像だけを列挙する。書き込み途中の.tmpは含めない。"""
    images_dir = contained_path(result_dir, "images")
    if images_dir is None or not images_dir.is_dir():
        return []
    return sorted(path for path in images_dir.iterdir()
                  if path.is_file() and not path.is_symlink()
                  and path.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")
                  and path.stat().st_size > 0)


def _image_snapshot(result_dir: Path, images=None, *, read_metadata=load_json) -> dict:
    """状態保存が途切れた旧ジョブも、残っている画像から表示・DLを復元する。"""
    images = _completed_images(result_dir) if images is None else images
    snapshot = read_metadata(result_dir / "images_progress.json", {})
    items = snapshot.get("items") or read_metadata(result_dir / "manifest.json", {}).get("items") or []
    if not items:
        items = read_metadata(result_dir / "prompts.json", {}).get("items", [])
    items = [dict(item) for item in items]
    available = {path.name for path in images}
    for item in items:
        if item.get("filename") in available:
            item["status"] = "ok"
        elif item.get("status") == "ok" or item.get("success"):
            item["status"] = "failed"
    by_index = {item.get("index"): item for item in items}
    known = {item.get("filename") for item in items}
    for path in images:
        if path.name in known or image_edit.is_edit_file(path.name):
            continue  # 手直しした版は edits.json で元画像にひも付けて表示する
        match = _IMAGE_NAME_RE.match(path.stem)
        variant = match.group(2) if match else None
        if match and variant:  # 候補（diagram_004_b.png）: 抜粋番号＋案で探す
            group = int(match.group(1))
            item = next((i for i in items if i.get("group") == group and i.get("variant") == variant), None)
            if item is None:
                item = {"index": max(by_index, default=0) + 1, "group": group, "variant": variant}
                items.append(item)
                by_index[item["index"]] = item
        else:
            suffix = path.stem.rsplit("_", 1)[-1]
            idx = int(suffix) if suffix.isdigit() else max(by_index, default=0) + 1
            item = by_index.get(idx)
            if item is None:
                item = {"index": idx}
                items.append(item)
                by_index[idx] = item
        item.update(filename=path.name, status="ok", success=True)
    trimmed = result_dir.is_dir() and retention.is_trimmed(result_dir)
    adoption = image_edit.load_adoption(result_dir)  # 手直しより先に読む（採用した版の記録が必ず一緒に入る）
    edits = image_edit.load_edits(result_dir)
    if trimmed:  # 保存期限の整理後: 残した（採用した）画像と、その版だけを並べる
        items = [item for item in items if item.get("filename") in available]
        edits = [e for e in edits if e.get("output") in available]
    snapshot["items"] = sorted(items, key=lambda item: item.get("index", 0))
    snapshot["available_images"] = len(images)
    snapshot["edits"] = edits
    snapshot.update(image_edit.adoption_view(adoption))
    snapshot["needs_revision"] = sorted(image_edit.load_revision_marks(result_dir))
    snapshot["retention"] = {"days": 30, "trimmed": trimmed, "expires_at": None, "basis": "published",
                             **_release_note(result_dir)}
    return snapshot


def _release_note(result_dir: Path) -> dict:
    """公開済みと分かった回の、公開日と絵を片付ける日。記録を読めなくても、制作の画面は開けるようにする。"""
    try:
        if production_history.pinned(result_dir):
            return {"pinned": True}
        found = production_history.link_info(result_dir)
        return {} if found.get("conflict") or not found.get("due") else {"published": found["day"], "due": found["due"]}
    except (ValueError, KeyError, TypeError, OSError):
        return {}


def _retention_notice():
    return retention.load_state(OUTPUT_DIR).get("warning")


_IMAGE_NAME_RE = re.compile(r"^diagram_(\d{3})(?:_([a-c]))?$")


def _set_job_card(job_id: str) -> None:
    """案件（Trello カード）を、このジョブの AI 呼び出しの記録に付ける。

    制作の進行ハブから ?card=<8文字> で開いた時だけ request.json に残る。PC のワーカーの記録
    routing.jsonl に入り、ハブが案件に結び付ける（2026-10-22）。読めなくてもジョブは止めない。"""
    try:
        subscription_runtime.JOB_ID.set(job_id)
        subscription_runtime.set_card(load_json(OUTPUT_DIR / job_id / "request.json", {}).get("card", ""))
    except Exception as exc:
        print(f"[card] 案件のカードを付けられませんでした（処理は続けます）: {type(exc).__name__}", flush=True)


def _why_missing(manifest: dict) -> str:
    """描けなかった画像の理由。終わりの知らせに足す（全部描けた時は空）。"""
    found = image_errors.reasons(manifest.get("items") or [])
    return "描けなかった理由：" + " ／ ".join(found) if found else ""


def _run_pipeline_thread(job_id: str, manuscript_text: str, target_count: int,
                         user_instructions: str, concurrency: int,
                         provider: str = PROVIDER_NANOBANANA,
                         openai_quality: str = "medium",
                         worldview_preset: str = "",
                         no_text_mode: bool = False,
                         openai_model: str = "",
                         candidate_mode: str = "single",
                         map_mode: str = "data"):
    job_dir = OUTPUT_DIR / job_id
    cancellation = Cancellation(job_dir)
    _set_job_card(job_id)
    resource_diagnostics.record("started", "generation", active_jobs=len(_active_jobs))
    provider_label = "nanobanana (Gemini)" if provider == PROVIDER_NANOBANANA else f"gpt-image (OpenAI / {openai_quality})"
    try:
        _set_job_state(job_id, status="running", phase=0, message="開始しています...", percent=0)
        _add_log(job_id, "system",
                 f"ジョブ {job_id} を開始（{provider_label} / 目標 {target_count} 枚 / 並列 {concurrency}）")

        def on_progress(phase, msg, pct):
            _set_job_state(job_id, status="running", phase=phase, message=msg, percent=pct)

        def on_log(category, message, detail=""):
            _add_log(job_id, category, message, detail)
            if category in {"extractor", "prompter", "analyze", "generator"}:
                _set_job_state(job_id, last_progress_at=datetime.now().isoformat())

        def on_item(info):
            # 個別画像の進捗は images_progress.json 経由でフロントへ
            pass

        pipeline = DiagramPipeline(
            manuscript_text=manuscript_text,
            output_dir=job_dir,
            target_count=target_count,
            user_instructions=user_instructions,
            worldview_preset=worldview_preset,
            no_text_mode=no_text_mode,
            concurrency=concurrency,
            provider=provider,
            openai_quality=openai_quality,
            openai_model=openai_model or None,
            progress_callback=on_progress,
            log_callback=on_log,
            item_callback=on_item,
            candidate_mode=candidate_mode,
            map_mode=map_mode,
            cancel_check=cancellation.check,
            title_callback=lambda title: _set_job_state(job_id, title=title),
        )
        manifest = pipeline.run()
        cancellation.check()
        planned = manifest.get("images_planned") or manifest.get("target_count", 0)
        groups = manifest.get("groups") or planned
        message = f"完了: 成功 {manifest['succeeded']} / {planned} 枚"
        if groups != planned:
            message += f"（{groups}箇所の候補）"
        if groups < target_count:  # 経過の記録を開かないと、頼んだ数より少ないことに気づけなかった（2026-12-24）
            message += f"。頼んだ{target_count}箇所のうち、原稿から抜き出せたのは{groups}箇所でした。"
        nothing = bool(planned) and not manifest.get("succeeded")
        if nothing:  # 1枚も無いのに「完了」と知らせない
            message = "画像を1枚も作れませんでした。設計は残っているので、「未生成分だけ再生成」で続きから作れます。"
        if manifest.get("failed"):
            message = f"{message} {_why_missing(manifest)}".strip()
        _set_job_state(
            job_id,
            status="error" if nothing else "completed",
            phase=3,
            message=message,
            percent=100,
            title=manifest.get("title", ""),
            succeeded=manifest.get("succeeded", 0),
            failed=manifest.get("failed", 0),
            target_count=planned,
        )
        _add_log(job_id, "system", f"全フェーズ完了（成功 {manifest['succeeded']} / 失敗 {manifest['failed']}）")
    except JobCancelled:
        _finish_cancelled(job_id)
    except Exception as e:
        import traceback
        traceback.print_exc()
        with _jobs_lock:
            if cancellation.requested():
                _finish_cancelled(job_id)
            else:
                _finish_stopped(job_id, image_errors.run_message(e))
                _add_log(job_id, "error", "パイプライン実行エラー", str(e)[:300])
    finally:
        _release_job_resources(job_id, "generation")
        retention.run_in_background(OUTPUT_DIR)  # 新しい画像が増えた直後に容量を確かめる


# ====== ルート ======
@app.route("/materials/diagram/history", endpoint="material_history")
@app.route("/materials/diagram", endpoint="material_new")
@app.route("/")
@login_required
def index():
    material_mode = request.endpoint in {"material_new", "material_history"}
    history_only = request.endpoint == "material_history"
    card = subscription_runtime.clean_card(request.args.get("card", ""))
    # 過去ジョブ一覧
    past_jobs, counted = [], []  # counted：最初の絵をそのまま使えた割合の表に出す回
    last_run = None  # 直近の完了ジョブの実績（作成画面の所要時間の目安に使う）
    if OUTPUT_DIR.exists():
        for d in sorted(OUTPUT_DIR.iterdir(), reverse=True):
            if not d.is_dir() or job_directory(OUTPUT_DIR, d.name) is None:
                continue
            retired = production_history.retired(d)
            if retired and not (history_only and first_use.kept(d)):
                continue
            manifest = load_json(d / "manifest.json", {})
            job_state = load_json(d / "job.json", {})
            if not isinstance(manifest, dict):
                manifest = {}
            if not isinstance(job_state, dict):
                job_state = {}
            if not manifest and not job_state:
                continue
            title = saved_title(d, manifest, job_state) or d.name
            if history_only:
                counted.append({"id": d.name, "title": title, **first_use.count(d), "href": (
                    "/production-history/" + d.name if retired else url_for("material_progress", job_id=d.name))})
            if retired:  # 公開後に画像を片付けた回。一覧には出さず、割合の表にだけ残す
                continue
            # Only a public card ID is needed to find existing work. Do not
            # send manuscripts, prompts or authentication data to the host.
            job_card = ""
            if material_mode:
                settings = load_json(d / "request.json", {})
                if isinstance(settings, dict):
                    job_card = subscription_runtime.clean_card(settings.get("card"))
            past_jobs.append({
                "id": d.name,
                "card": job_card,
                "title": title,
                "status": job_state.get("status", "unknown"),
                "succeeded": manifest.get("succeeded", job_state.get("succeeded", 0)),
                # 候補モードは「箇所数」ではなく予定の枚数と比べる（19/10 ではなく 19/20）
                "target": manifest.get("images_planned") or manifest.get("target_count", job_state.get("target_count", 0)),
                "date": d.name[:8] if len(d.name) >= 8 else "",
            })
            seconds = _job_elapsed_seconds(d.name, job_state) if job_state.get("status") == "completed" else None
            if last_run is None and seconds:
                last_run = {"places": manifest.get("groups") or manifest.get("target_count") or 0,
                            "images": manifest.get("images_planned") or manifest.get("succeeded") or 0,
                            "minutes": max(1, round(seconds / 60))}
    resp = make_response(render_template(
        "upload.html",
        hub_card=card,
        material_mode=material_mode, history_only=history_only,
        openai_image_models=[{"id": m, "label": l} for m, l in OPENAI_IMAGE_MODEL_CHOICES],
        default_openai_model=resolve_openai_image_model(),
        past_jobs=past_jobs if history_only else past_jobs[:30],
        first_use=first_use.table(counted),
        last_run=last_run,
        image_task_limit=IMAGE_TASK_LIMIT,
        has_anthropic=bool(os.environ.get("ANTHROPIC_API_KEY")),
        has_gemini=bool(os.environ.get("GEMINI_API_KEY")),
        has_openai=bool(os.environ.get("OPENAI_API_KEY")),
        retention_notice=_retention_notice(),
    ))
    # デプロイ後に古いフォーム（新しい入力欄が無い）が使われ続けるのを防ぐ
    resp.headers["Cache-Control"] = "no-store"
    return resp


_START_KEY = re.compile(r"[A-Za-z0-9_-]{8,80}")
_STARTED = OrderedDict()  # 画面が付けた番号 → 受け付けた回（受け付けている途中は None）
_STARTED_LOCK = threading.Lock()


def _started_job(key: str) -> str:
    """同じ番号で受け付けた回。再起動の後も分かるよう、新しい回の記録を見る。"""
    names = sorted((d.name for d in OUTPUT_DIR.iterdir() if d.name[:1].isdigit() and d.is_dir()), reverse=True)
    for name in names[:20]:
        settings = load_json(OUTPUT_DIR / name / "request.json", {})
        if isinstance(settings, dict) and settings.get("start_key") == key:
            return name
    return ""


@app.route("/start", methods=["POST"])
@login_required
def start_job():
    """生成の開始。通信が切れて同じ内容のまま押し直した時は、同じ回を2つ作らず、受け付け済みの回を返す（2026-12-24）。"""
    key = request.form.get("start_key", "")
    if not _START_KEY.fullmatch(key):
        return _start_job("")
    with _STARTED_LOCK:
        known = _STARTED[key] if key in _STARTED else _started_job(key)
        if known and (_job_dir_for(known) is None
                      or _get_job_state(known).get("status") in {None, "error", "cancelled", "interrupted"}):
            _STARTED.pop(key, None)  # もう無い回・始まらなかった回・止まった回は開かず、新しく始める
            known = ""
        if known:
            return jsonify(job_id=known, redirect=f"/progress/{known}", repeated=True)
        if key in _STARTED:
            return jsonify(error="同じ原稿を受け付けている途中です。10秒ほど待って、もう一度押してください。"), 409
        _STARTED[key] = None
        while len(_STARTED) > 200:
            _STARTED.popitem(last=False)
    job_id = None
    try:
        response = app.make_response(_start_job(key))
        job_id = (response.get_json(silent=True) or {}).get("job_id")
        return response
    finally:
        with _STARTED_LOCK:
            if job_id:
                _STARTED[key] = job_id
            else:
                _STARTED.pop(key, None)


def _start_job(start_key: str):
    # provider を先に取得
    provider = request.form.get("provider", PROVIDER_NANOBANANA)
    if provider not in VALID_PROVIDERS:
        provider = PROVIDER_NANOBANANA
    openai_quality = request.form.get("openai_quality", "medium")
    if openai_quality not in ("low", "medium", "high"):
        openai_quality = "medium"
    openai_model = resolve_openai_image_model(request.form.get("openai_model"))

    # API キー確認（プロバイダ別）
    missing = []
    pass  # Subscription CLI does not require an Anthropic API key.
    if provider == PROVIDER_NANOBANANA and not os.environ.get("GEMINI_API_KEY"):
        missing.append("GEMINI_API_KEY")
    if provider == PROVIDER_GPT_IMAGE and not os.environ.get("OPENAI_API_KEY"):
        missing.append("OPENAI_API_KEY")
    if missing:
        return jsonify({"error": f"{', '.join(missing)} が設定されていません"}), 400

    # 原稿取得
    manuscript_text = ""
    if "manuscript_file" in request.files and request.files["manuscript_file"].filename:
        # 以前は UTF-8 で読めない字を捨てていて、Shift_JIS の原稿が日本語0字のまま生成に進んだ（2026-12-24）
        manuscript_text = decode_text(request.files["manuscript_file"].read())
        if manuscript_text is None:
            return jsonify({"error": "原稿のファイルの文字を読めませんでした。テキスト（.txt・.md）で保存し直すか、本文を貼り付けてください。"}), 400
    elif request.form.get("manuscript_text"):
        manuscript_text = request.form["manuscript_text"]
    else:
        return jsonify({"error": "原稿が入力されていません"}), 400

    if len(manuscript_text.strip()) < 100:
        return jsonify({"error": "原稿が短すぎます（100文字以上必要）"}), 400

    # オプション
    try:
        target_count = int(request.form.get("target_count", "50"))
    except ValueError:
        target_count = 50
    target_count = max(5, min(target_count, 200))

    try:
        concurrency = int(request.form.get("concurrency", str(IMAGE_TASK_LIMIT)))
    except ValueError:
        concurrency = IMAGE_TASK_LIMIT
    concurrency = max(1, min(concurrency, IMAGE_TASK_LIMIT))

    user_instructions = request.form.get("user_instructions", "").strip()
    worldview_preset = request.form.get("worldview_preset", "").strip()
    no_text_mode = request.form.get("no_text_mode") == "on"
    candidate_mode = request.form.get("candidate_mode", "single")
    if candidate_mode not in CANDIDATE_MODES:
        candidate_mode = "single"
    map_mode = request.form.get("map_mode", "data")
    if (request.form.get("studio_mode") == "diagram" and map_mode == "data"
            and not map_renderer.enabled()):
        return jsonify(error="地図データを利用できないため、生成を開始していません。時間をおいてお試しください。"), 409
    if map_mode not in MAP_MODES or not map_renderer.enabled():
        map_mode = "ai" if not map_renderer.enabled() else "data"

    short = storage_space.shortage(OUTPUT_DIR, target_count * (1 if candidate_mode == "single" else 2))
    if short:
        return jsonify({"error": short + "生成は始めていません。"}), 507

    # ジョブ作成
    job_id = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + secrets.token_hex(3)
    job_dir = OUTPUT_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=False)
    (job_dir / "manuscript.txt").write_text(manuscript_text, encoding="utf-8")
    if user_instructions:
        (job_dir / "user_instructions.txt").write_text(user_instructions, encoding="utf-8")
    # Immutable input settings: result target_count may later become the image count.
    save_json(job_dir / "request.json", {
        "target_count": target_count, "concurrency": concurrency, "provider": provider,
        "openai_quality": openai_quality, "openai_model": openai_model,
        "worldview_preset": worldview_preset, "no_text_mode": no_text_mode,
        "user_instructions": user_instructions, "candidate_mode": candidate_mode, "map_mode": map_mode,
        "gemini_model": os.environ.get("GEMINI_IMAGE_MODEL") or DEFAULT_GEMINI_MODEL,
        # ハブの案件から開いた時の Trello カード（8文字）。作り直しにも引き継ぐ。
        "card": subscription_runtime.clean_card(request.form.get("card", "")),
        **({"start_key": start_key} if start_key else {}),
    })

    _set_job_state(
        job_id,
        status="queued",
        phase=0,
        message="キューに追加しました",
        percent=0,
        started_at=datetime.now().isoformat(),
        target_count=target_count,
        concurrency=concurrency,
        provider=provider,
        openai_quality=openai_quality if provider == PROVIDER_GPT_IMAGE else None,
        openai_model=openai_model if provider == PROVIDER_GPT_IMAGE else None,
        candidate_mode=candidate_mode,
        map_mode=map_mode,
    )

    thread = threading.Thread(
        target=_run_pipeline_thread,
        args=(job_id, manuscript_text, target_count, user_instructions, concurrency, provider, openai_quality,
              worldview_preset, no_text_mode, openai_model, candidate_mode, map_mode),
        daemon=True,
    )
    with _jobs_lock:
        _active_jobs.add(job_id)
    try:
        thread.start()
    except Exception:
        with _jobs_lock:
            _active_jobs.discard(job_id)
        _set_job_state(job_id, status="error", message="開始できませんでした。設定を確認して作り直してください。")
        raise
    return jsonify({"job_id": job_id, "redirect": f"/progress/{job_id}"})


@app.route("/materials/diagram/jobs/<job_id>", endpoint="material_progress")
@app.route("/progress/<job_id>")
@login_required
def progress_page(job_id):
    root = _job_dir_for(job_id)
    material_mode = request.endpoint == "material_progress"
    if not root:
        if material_mode:
            return render_template("material_missing.html"), 404
        return "ジョブが見つかりません", 404
    token = session.setdefault("cancel_csrf", secrets.token_hex(32))
    legacy = photo_frame.legacy_photos(load_json(root / "manifest.json", {}))
    mode = "full" if legacy and request.args.get("photo") == "full" else "original"
    return render_template("progress.html", job_id=job_id, cancel_csrf=token, material_mode=material_mode,
                           legacy_photos=bool(legacy), photo_mode=mode)


@app.route("/api/cancel/<job_id>", methods=["POST"])
@login_required
def cancel_job(job_id):
    expected = session.get("cancel_csrf", "")
    if not request.is_json or not expected or not secrets.compare_digest(expected, request.headers.get("X-CSRF-Token", "")):
        return jsonify({"error": "画面を再読み込みしてから中止してください。"}), 403
    job_dir = _job_dir_for(job_id)
    if job_dir is None:
        return jsonify({"error": "ジョブが見つかりません"}), 404
    with _jobs_lock:
        state = _get_job_state(job_id)
        if not state:
            return jsonify({"error": "ジョブの状態が見つかりません"}), 404
        if state.get("status") in TERMINAL_STATUSES:
            return jsonify(state)
        if not Cancellation(job_dir).requested():
            save_json(job_dir / "cancel_requested.json", {"requested_at": datetime.now().isoformat()})
            _add_log(job_id, "system", "利用者がジョブ全体の中止を要求しました")
        _set_job_state(job_id, status="cancelling",
                       message="中止処理中です。送信済みの画像を保存して終了します。")
        if job_id not in _active_jobs:
            # An old queued/running record left by a server restart has no local worker.
            _finish_cancelled(job_id)
        state = _get_job_state(job_id)
    return jsonify(state), 202 if state.get("status") == "cancelling" else 200


@app.route("/api/restart-settings/<job_id>")
@login_required
def restart_settings(job_id):
    job_dir = _job_dir_for(job_id)
    if job_dir is None:
        return jsonify({"error": "元のジョブが見つかりません"}), 404
    try:
        manuscript = (job_dir / "manuscript.txt").read_text(encoding="utf-8")
    except OSError:
        return jsonify({"error": "元の原稿が残っていません。原稿をもう一度入力してください。"}), 404
    settings = load_json(job_dir / "request.json", {})
    if not settings:  # Earlier jobs: completed manifests contain the original place count.
        settings = {**_get_job_state(job_id), **load_json(job_dir / "manifest.json", {})}
        instructions = job_dir / "user_instructions.txt"
        if instructions.is_file():
            settings["user_instructions"] = instructions.read_text(encoding="utf-8")
    keys = ("target_count", "concurrency", "provider", "openai_quality", "openai_model",
            "worldview_preset", "no_text_mode", "user_instructions", "candidate_mode", "map_mode", "card")
    return jsonify({"manuscript_text": manuscript, "settings": {k: settings[k] for k in keys if k in settings}})


def _run_missing_thread(job_id, plan):
    job_dir = OUTPUT_DIR / job_id
    _set_job_card(job_id)
    resource_diagnostics.record("started", "missing_retry", active_jobs=len(_active_jobs))
    try:
        _set_job_state(job_id, status="running", phase=3, message="不足分の画像を再生成しています。", percent=50)
        manifest = retry_missing.generate(job_dir, plan,
            lambda phase, msg, pct: _set_job_state(job_id, status="running", phase=phase, message=msg, percent=pct))
        message = f"再生成完了: 保存済み {manifest['succeeded']}/{manifest['images_planned']}枚（失敗 {manifest['failed']}枚）"
        if manifest["failed"]:
            message = f"{message} {_why_missing(manifest)}".strip()
        _set_job_state(job_id, status="completed" if manifest["succeeded"] else "error", percent=100,
                       title=manifest.get("title", ""), succeeded=manifest["succeeded"], failed=manifest["failed"],
                       cancelled=0, message=message)
        _add_log(job_id, "system", f"不足分の再生成が完了（画像AI {plan.public['ai_images']}枚・地図 {plan.public['maps']}枚が対象）")
    except JobCancelled:
        _finish_cancelled(job_id)
    except Exception as exc:
        if Cancellation(job_dir).requested():
            _finish_cancelled(job_id)
        else:
            _finish_stopped(job_id, "再生成を停止しました。" + image_errors.run_message(
                exc, "完成画像は残っています。少し待って、もう一度お試しください。"))
            _add_log(job_id, "error", "不足分の再生成エラー", str(exc)[:200])
    finally:
        _release_job_resources(job_id, "missing_retry")
        retention.run_in_background(OUTPUT_DIR)


@app.route("/api/retry-missing/<job_id>", methods=["GET", "POST"])
@login_required
def retry_missing_images(job_id):
    post = request.method == "POST"
    if post:
        expected = session.get("cancel_csrf", "")
        if not request.is_json or not expected or not secrets.compare_digest(expected, request.headers.get("X-CSRF-Token", "")):
            return jsonify({"error": "画面を再読み込みしてから操作してください。"}), 403
    with _jobs_lock:
        # Share the retention lock until the job is marked active, so cleanup cannot
        # select it as a finished job while a new attempt is being prepared.
        cleanup_lock = retention._acquire_lock(OUTPUT_DIR) if post else None
        if post and cleanup_lock is None:
            return jsonify({"error": "保存データの整理中です。少し待ってからもう一度お試しください。"}), 409
        try:
            job_dir = _job_dir_for(job_id)
            if job_dir is None:
                return jsonify({"error": "ジョブが見つかりません"}), 404
            state = _get_job_state(job_id)
            if job_id in _active_jobs or state.get("status") not in TERMINAL_STATUSES:
                result = {"enabled": False, "code": "active", "reason": "実行中のジョブです。終了または中止後に操作してください。"}
                return jsonify(result), 409 if post else 200
            try:
                plan = retry_missing.plan(job_dir, state)
            except retry_missing.RetryUnavailable as exc:
                return jsonify({"enabled": False, "code": exc.code, "reason": str(exc)}), 409 if post else 200
            if not post:
                return jsonify(plan.public)
            body = request.get_json(silent=True)
            supplied = body.get("plan_token") if isinstance(body, dict) else None
            if not isinstance(supplied, str) or not re.fullmatch(r"[a-f0-9]{64}", supplied) or not secrets.compare_digest(plan.public["plan_token"], supplied):
                return jsonify({"error": "対象や設定が変わりました。もう一度、枚数と設定を確認してください。"}), 409
            short = storage_space.shortage(OUTPUT_DIR, plan.public["count"])
            if short:
                return jsonify({"error": short}), 507
            run_id = secrets.token_hex(8)
            history = job_dir / "retry_history" / run_id
            history.mkdir(parents=True, exist_ok=False)
            for name in ("job.json", "images_progress.json", "manifest.json", "cancel_requested.json"):
                source = job_dir / name
                if source.is_file():
                    shutil.copy2(source, history / name)
            save_json(history / "retry_plan.json", plan.public)
            (job_dir / "cancel_requested.json").unlink(missing_ok=True)
            now = datetime.now().isoformat()
            new_state = dict(state, status="queued", phase=3, percent=50, run_id=run_id,
                             attempt_started_at=now, last_progress_at=now, updated_at=now,
                             concurrency=plan.settings["concurrency"],
                             retry_count=int(state.get("retry_count", 0)) + 1,
                             retry_missing_count=plan.public["count"],
                             message=f"不足分 {plan.public['count']}枚の再生成を準備しています。")
            save_json(job_dir / "job.json", new_state)
            _jobs[job_id] = new_state
            _active_jobs.add(job_id)
            try:
                thread = threading.Thread(target=_run_missing_thread, args=(job_id, plan), daemon=True)
                thread.start()
            except Exception:
                _active_jobs.discard(job_id)
                _set_job_state(job_id, status="error", message="再生成を開始できませんでした。もう一度お試しください。")
                return jsonify({"error": "再生成を開始できませんでした。少し待ってからもう一度お試しください。"}), 503
            _add_log(job_id, "system", f"不足分 {plan.public['count']}枚の再生成を受付（完成済み {plan.public['kept']}枚を保持）")
            return jsonify({"status": "queued", "run_id": run_id, "redirect": f"/progress/{job_id}"}), 202
        finally:
            if cleanup_lock is not None:
                cleanup_lock.unlink(missing_ok=True)


@app.route("/api/status/<job_id>")
@login_required
def api_status(job_id):
    state = _get_job_state(job_id)
    if not state:
        return jsonify({"status": "not_found"}), 404
    wait = job_health.wait_info(OUTPUT_DIR / job_id, state, job_id in _active_jobs)
    if not state.get("title") and state.get("status") in TERMINAL_STATUSES:
        state = dict(state, title=saved_title(OUTPUT_DIR / job_id))
    return jsonify(dict(state, elapsed_seconds=_job_elapsed_seconds(job_id, state), wait=wait))


@app.route("/api/items/<job_id>")
@login_required
def api_items(job_id):
    """画像の生成状況スナップショット"""
    snapshot = _image_snapshot(OUTPUT_DIR / job_id)
    for key in ("items", "edits"):  # 失敗の理由は、画面に出す時だけ短い日本語にする
        snapshot[key] = [image_errors.shown(entry) for entry in snapshot[key]]
    return jsonify(snapshot)


@app.route("/api/logs/<job_id>")
@login_required
def api_logs(job_id):
    since = int(request.args.get("since", 0))
    with _jobs_lock:
        logs = list(_job_logs.get(job_id, []))
    if not logs:
        logs = load_json(OUTPUT_DIR / job_id / "logs.json", [])
    return jsonify({"logs": logs[since:], "total": len(logs)})


@app.route("/api/manifest/<job_id>")
@login_required
def api_manifest(job_id):
    manifest = load_json(OUTPUT_DIR / job_id / "manifest.json", {})
    return jsonify(manifest)


@app.route("/results/<job_id>/<path:filename>")
@login_required
def serve_results(job_id, filename):
    """画像など結果ファイルを配信"""
    result_dir = _job_dir_for(job_id)
    path = contained_path(result_dir, filename) if result_dir else None
    if path is None or not path.is_file():
        return "結果が見つかりません", 404
    if filename == f"images/{path.name}" and not path.is_symlink():
        strip_bands = (request.args.get("photo") == "full" and
                       path.name in photo_frame.legacy_photos(load_json(result_dir / "manifest.json", {})))
        if request.args.get("preview") == "card" and path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
            preview = card_preview.get(path, strip_bands)
            if preview is not None:
                response = make_response(preview)
                response.mimetype = "image/webp"
                response.headers["Cache-Control"] = "private, no-cache"
                response.add_etag()
                return response.make_conditional(request)
        if strip_bands:
            data = photo_frame.legacy_png(path)
            if data is not None:
                return send_file(BytesIO(data), mimetype="image/png", download_name=path.name)
    return send_from_directory(str(result_dir), filename)


@app.route("/download/<job_id>")
@login_required
def download_zip(job_id):
    result_dir = _job_dir_for(job_id)
    if result_dir is None:
        return "結果が見つかりません", 404

    images = _completed_images(result_dir)
    if not images:
        return "ダウンロードできる画像はまだありません。生成が終わるまでお待ちください。", 409

    manifest = load_json(result_dir / "manifest.json", {})
    photos = photo_frame.legacy_photos(manifest) if request.args.get("photo") == "full" else set()
    if not manifest:
        snapshot = _image_snapshot(result_dir, images)
        manifest = {
            "title": load_json(result_dir / "analysis.json", {}).get("title", job_id),
            "partial": True,
            "succeeded": len(images),
            "items": snapshot["items"],
        }
    title = manifest.get("title", job_id)
    safe_title = "".join(c for c in title if c not in r'\/:*?"<>|').strip()[:50] or job_id

    # 画像は圧縮済みなので再圧縮せず、一時ファイルから配信してメモリ消費を抑える。
    archive = tempfile.TemporaryFile(mode="w+b")
    try:
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as zf:
            for img in images:
                photo_frame.write_image(zf, img, f"images/{img.name}", photos)
            zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2),
                        compress_type=zipfile.ZIP_DEFLATED)
            ms_path = contained_path(result_dir, "manuscript.txt")
            if ms_path is not None and ms_path.is_file():
                zf.write(ms_path, "manuscript.txt", compress_type=zipfile.ZIP_DEFLATED)

        size = archive.tell()
        archive.seek(0)
        suffix = "_実写風16x9" if photos else ""
        response = send_file(archive, mimetype="application/zip", as_attachment=True,
                             download_name=f"{safe_title}_{job_id}{suffix}.zip")
        response.content_length = size
        response.headers["Cache-Control"] = "no-store"
        response.call_on_close(archive.close)
        return response
    except Exception:
        archive.close()
        raise


# 手直し・採用・採用分ZIP（ディレクター向けの追加API）
director_routes.register(app, login_required, lambda: OUTPUT_DIR,
                         lambda job_dir: _image_snapshot(job_dir)["items"])


if __name__ == "__main__":
    recover_interrupted_jobs()
    port = int(os.environ.get("PORT", 3001))
    print("\n" + "=" * 50)
    print("  図解スタジオ 起動中...")
    print(f"  http://localhost:{port}")
    print("=" * 50 + "\n")
    app.run(host="0.0.0.0", port=port, debug=False)
