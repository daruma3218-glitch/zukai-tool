#!/usr/bin/env python3
"""1枚ずつの手直しと採用の記録（2026-09-24）。

- 左右反転: AI を使わずその場で作る（費用なし）。
- 文字を全部消す / 各ボックスにアイコンを追加 / 指示して直す: OpenAI の画像編集（既定 gpt-image-2.6-sunburst）。1回で画像1枚分の費用。
- 別の種類で作り直す（2026-10-14・retype.py）: 地図を図解・イラスト・実写風にするなど、同じ抜粋から作り直す。
  生成時と同じ画像モデルで1枚分の費用（地図にする時は画像代なし）。順番待ちで受け付け、同時に進める数を絞る。
- 元の画像は上書きしない。直した画像は diagram_012__e1.png のような別ファイル（版）として保存し、
  edits.json に記録する。
- どの画像を使うかは adoption.json に「採用」として記録し、採用分だけ ZIP で取り出せる。

既存の1 worker運用で複数リクエストが競合しないよう、記録の読み書きはロックする。
"""

import csv
import hashlib
import io
import json
import os
import re
import tempfile
import threading
import time
import uuid
import zipfile
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageOps
from contextlib import closing
from image_resources import SaveFailed, image_task, image_task_now, release_unused_memory

import generator
import resource_diagnostics
import retention
import retype
import photo_frame
import photo_mark
import storage_space
import type_feedback
from safe_images import open_image

EDITS_NAME = "edits.json"
ADOPTION_NAME = "adoption.json"
SELECTION_NAME = "selection.json"
LOCK_TIMEOUT = 10.0
MAX_RUNNING_EDITS_PER_JOB = 3
# 作り直しは何枚もまとめて押されるので、順番待ちで受け付け、同時に進める数だけを絞る。
MAX_ACTIVE_RETYPES_PER_JOB = 30
RETYPE_CONCURRENCY = max(1, min(int(os.environ.get("ZUKAI_RETYPE_CONCURRENCY", "2") or 2), 4))
_RETYPE_SLOTS = threading.BoundedSemaphore(RETYPE_CONCURRENCY)
ACTIVE_EDIT_STATUSES = {"queued", "running"}
# The deployed service has one worker. A fresh worker cannot own old threads.
PROCESS_OWNER = f"{os.getpid()}-{uuid.uuid4().hex}"
PROCESS_STARTED_AT = time.time()
_OWNER_PID = os.getpid()
IMAGE_NAME_RE = re.compile(r"^[A-Za-z0-9_\-]+\.(png|jpg|jpeg|webp)$")
EDIT_SUFFIX_RE = re.compile(r"__e(\d+)$")

REMOVE_TEXT_PROMPT = (
    "Remove every piece of text from this image: letters, words, numbers, labels, captions, "
    "signage text and watermarks, in any language. Do not change anything else. Keep the composition, "
    "objects, people, icons, arrows, colors, lighting and style exactly the same, and fill the areas "
    "where text was removed naturally, as if the text had never been there."
)
INSTRUCT_SUFFIX = (
    "\n\nOnly change what is requested above. Keep everything else in the image exactly the same: "
    "composition, style, colors, other objects and any existing text that is not mentioned."
)
ADD_ICONS_PROMPT = (
    "Add one small, appropriate pictogram inside each existing content box in this diagram. "
    "Choose each icon to explain that box's existing text or meaning, and keep all icons in a "
    "consistent style that matches the original image. Use available empty space without "
    "covering or changing any text. Preserve every existing word, number, box, arrow, connection, "
    "color and the overall layout. Do not add new boxes, labels, facts, national flags or logos. "
    "Keep useful existing icons; do not duplicate them. If a box has no room for an icon, "
    "leave that box unchanged rather than obscuring its content."
)
ACTIONS = {"flip", "remove_text", "add_icons", "instruct", "retype"}
ACTION_LABELS = {"flip": "左右反転", "remove_text": "文字を全部消す", "instruct": "指示して直す",
                 "add_icons": "各ボックスにアイコンを追加",
                 "retype": "別の種類で作り直し"}


class EditError(ValueError):
    pass


UNREADABLE = "保存された記録を読めません。記録を保全しているため更新できません。管理者に連絡してください。"
# このプロセスのスレッドが今も受け持っている手直し。入れ替えの見張り（deploy_guard）が、終わるまで待つために見る
_LIVE = set()
_LIVE_LOCK = threading.Lock()
# 終わったのに記録を書けなかった手直し（番号 → 直す項目）。書けるようになった時の読み書きで反映する。
# 反映しないと「直し中」のまま残り、次の手直しが「3件まで」で断られ続ける
_ENDED = {}


def running_edits() -> int:
    with _LIVE_LOCK:
        return len(_LIVE)


def _settle(edits) -> None:
    for entry in edits if isinstance(edits, list) else []:
        if isinstance(entry, dict) and entry.get("status") in ACTIVE_EDIT_STATUSES and entry.get("id") in _ENDED:
            entry.update(_ENDED[entry["id"]])


# ===== 記録ファイル（ロック付き） =====
class _JobLock:
    def __init__(self, job_dir: Path, name: str):
        self.path = job_dir / f".{name}.lock"

    def __enter__(self):
        deadline = time.time() + LOCK_TIMEOUT
        while True:
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
                return self
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime > 60:
                        self.path.unlink(missing_ok=True)  # 異常終了で残ったロック
                        continue
                except OSError:
                    pass
                if time.time() > deadline:
                    raise TimeoutError("記録ファイルが使用中です。少し待ってからやり直してください。")
                time.sleep(0.05)

    def __exit__(self, *exc):
        self.path.unlink(missing_ok=True)


def _read(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write(path: Path, data) -> None:
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.name}.", suffix=".tmp", delete=False) as temp:
            temp_path = Path(temp.name)
            json.dump(data, temp, ensure_ascii=False, indent=2)
        os.replace(temp_path, path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _current(path: Path, default):
    """書き換える前の記録。ファイルがあるのに読めない時は、空の記録とみなして上書きしない（2026-12-24）。

    以前は、読めない採用の記録に1枚を採用すると、それまでの採用が全部消えていた。
    """
    for last in (False, True):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return default
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict):
            return data
        if not last:
            time.sleep(0.2)
    raise EditError(UNREADABLE)


def _update(job_dir: Path, name: str, default, change):
    with _JobLock(job_dir, name):
        data = _current(job_dir / name, default)
        result = change(data)
        _write(job_dir / name, data)
        return result


def _mark_stale(edits: list, job_dir: Path) -> bool:
    """Only a lost worker ownership proves interruption; elapsed time does not."""
    changed = False
    for entry in edits:
        if entry.get("status") not in ACTIVE_EDIT_STATUSES or entry.get("owner") == PROCESS_OWNER:
            continue
        name = entry.get("output", "")
        path = job_dir / "images" / name if isinstance(name, str) and IMAGE_NAME_RE.fullmatch(name) else None
        saved = path is not None and not path.is_symlink() and path.is_file() and path.stat().st_size > 0
        entry.update(status="ok" if saved else "interrupted",
                     error="" if saved else "サーバーの再起動で中断しました。必要ならもう一度お試しください。",
                     finished_at=datetime.now().isoformat(timespec="seconds"))
        changed = True
    return changed


def bind_worker():
    """Gunicorn may import in its parent; identify the actual serving worker."""
    global PROCESS_OWNER, PROCESS_STARTED_AT, _OWNER_PID
    if _OWNER_PID != os.getpid():
        _OWNER_PID = os.getpid()
        PROCESS_OWNER = f"{_OWNER_PID}-{uuid.uuid4().hex}"
        PROCESS_STARTED_AT = time.time()


def release_previous_worker_lock(path: Path):
    """Startup only: the single old worker is gone; keep this worker's locks."""
    try:
        if not path.is_symlink() and path.stat().st_mtime < PROCESS_STARTED_AT:
            path.unlink()
    except FileNotFoundError:
        pass


def recover_interrupted_edits(job_dir: Path) -> int:
    for name in (EDITS_NAME, ADOPTION_NAME, SELECTION_NAME):
        release_previous_worker_lock(Path(job_dir) / f".{name}.lock")
    path = Path(job_dir) / EDITS_NAME
    if not path.is_file():
        return 0
    with _JobLock(job_dir, EDITS_NAME):
        data = json.loads(path.read_text(encoding="utf-8"))
        edits = data.get("edits", []) if isinstance(data, dict) else None
        if not isinstance(edits, list) or any(not isinstance(edit, dict) for edit in edits):
            raise EditError("手直しの記録を確認できませんでした。")
        count = sum(e.get("status") in ACTIVE_EDIT_STATUSES and e.get("owner") != PROCESS_OWNER for e in edits)
        if _mark_stale(edits, job_dir):
            backup = job_dir / "recovery_history" / f"edits-{uuid.uuid4().hex}"
            backup.mkdir(parents=True)
            (backup / EDITS_NAME).write_bytes(path.read_bytes())
            _write(path, data)
        return count


def load_edits(job_dir: Path) -> list:
    data = _read(Path(job_dir) / EDITS_NAME, {"version": 1, "edits": []})
    edits = data.get("edits", []) if isinstance(data, dict) else []
    edits = [entry for entry in edits if isinstance(entry, dict)] if isinstance(edits, list) else []
    _settle(edits)
    return edits


def load_adoption(job_dir: Path) -> dict:
    data = _read(Path(job_dir) / ADOPTION_NAME, {"version": 1, "adopted": {}})
    adopted = data.get("adopted", {}) if isinstance(data, dict) else {}
    return adopted if isinstance(adopted, dict) else {}


def adoption_view(table: dict) -> dict:
    """画面へ渡す採用の一覧と、採用した時刻。時刻は、採用の後に出来た版・失敗した直しだけを知らせるのに使う。"""
    return {"adopted": sorted(table),
            "adopted_at": {name: entry["at"] for name, entry in table.items()
                           if isinstance(entry, dict) and isinstance(entry.get("at"), str)}}


def load_revision_marks(job_dir: Path) -> dict:
    """Human flags belong to the candidate, independently of adoption and edits."""
    data = _read(Path(job_dir) / SELECTION_NAME, {})
    marks = data.get("needs_revision", {}) if isinstance(data, dict) else {}
    return marks if isinstance(marks, dict) else {}


def set_revision_needed(job_dir: Path, filename: str, needed: bool) -> dict:
    job_dir = Path(job_dir)
    if (not isinstance(filename, str) or not IMAGE_NAME_RE.fullmatch(filename)
            or is_edit_file(filename) or not isinstance(needed, bool)):
        raise EditError("要修正の指定が不正です")
    # Keep retention from removing a candidate during this small metadata write.
    cleanup_lock = retention.wait_lock(job_dir.parent)
    if cleanup_lock is None:
        raise TimeoutError("保存画像を整理中です。少し待ってからやり直してください。")
    try:
        path = _image_path(job_dir, filename)
        if path.is_symlink():
            raise EditError("画像の指定が不正です")
        with _JobLock(job_dir, SELECTION_NAME):
            data = _read(job_dir / SELECTION_NAME, None) if (job_dir / SELECTION_NAME).exists() else {
                "version": 1, "needs_revision": {}}
            if not isinstance(data, dict) or not isinstance(data.get("needs_revision"), dict):
                raise EditError("要修正の記録を読めません。記録を保全しているため更新できません。")
            marks = data["needs_revision"]
            if needed:
                marks[filename] = {"at": datetime.now().isoformat(timespec="seconds")}
            else:
                marks.pop(filename, None)
            _write(job_dir / SELECTION_NAME, data)
            return dict(marks)
    finally:
        cleanup_lock.unlink(missing_ok=True)


# ===== ファイル名 =====
def source_stem(filename: str) -> str:
    """diagram_004_b__e2.png → diagram_004_b（どの元画像の版か）。"""
    return EDIT_SUFFIX_RE.sub("", Path(filename).stem)


def is_edit_file(filename: str) -> bool:
    return bool(EDIT_SUFFIX_RE.search(Path(filename).stem))


def _image_path(job_dir: Path, filename: str) -> Path:
    from safe_paths import contained_path
    if not isinstance(filename, str) or not IMAGE_NAME_RE.fullmatch(filename):
        raise EditError("画像の指定が不正です")
    path = contained_path(job_dir, "images/" + filename)
    if path is None or not path.is_file():
        raise EditError("画像が見つかりません")
    return path


def _next_edit_name(job_dir: Path, source: str, edits: list) -> str:
    stem = source_stem(source)
    used = [int(m.group(1)) for e in edits
            if source_stem(e.get("output", "")) == stem and (m := EDIT_SUFFIX_RE.search(Path(e["output"]).stem))]
    for path in (job_dir / "images").glob(f"{stem}__e*.png"):
        match = EDIT_SUFFIX_RE.search(path.stem)
        if match:
            used.append(int(match.group(1)))
    return f"{stem}__e{max(used, default=0) + 1}.png"


def is_photo(job_dir: Path, filename: str) -> bool:
    """実写風の候補か、その版か。別の種類から実写風に作り直した版も含む。"""
    edits = {e.get("output"): e for e in load_edits(job_dir)}
    while (edit := edits.pop(filename, None)):
        if edit.get("target_type"):
            return edit["target_type"] == "realphoto"
        filename = edit.get("source")
    try:
        return retype.original_type(retype.plan_item(job_dir, filename)) == "realphoto"
    except retype.RetypeError:
        return False  # 設計が残っていない古い回


# ===== 手直し =====
def request_edit(job_dir: Path, source: str, action: str, instruction: str = "",
                 run_async: bool = True, client_factory=None, target_type: str = "",
                 retype_runner=None) -> dict:
    """手直しを受け付け、記録の1件を返す。左右反転は画像の枠が空いていればその場で完了、AIの手直しは別スレッドで進める。

    action="retype" は target_type（diagram / illustration / realphoto / map）の種類で、同じ抜粋から作り直す。
    retype_runner はテスト用（設計と生成の代わり）。
    """
    job_dir = Path(job_dir)
    if action not in ACTIONS:
        raise EditError("手直しの種類が不正です")
    instruction = (instruction or "").strip()
    target_type = (target_type or "").strip() if action == "retype" else ""
    plan = settings = None
    if action == "retype":
        if target_type not in retype.TARGETS:
            raise EditError("作り直す種類が不正です")
        try:
            plan = retype.plan_item(job_dir, source)
            settings = retype.job_settings(job_dir)
        except retype.RetypeError as exc:
            raise EditError(str(exc)) from None
        if retype.original_type(plan) == target_type and target_type != "diagram":
            raise EditError("元の画像と同じ種類です。直したい時は「指示して直す」をお使いください")
        source, instruction = plan["filename"], ""  # 版を指していても、元の候補にひも付ける
    if action == "instruct" and not instruction:
        raise EditError("直してほしい内容を入力してください")
    if len(instruction) > 1000:
        raise EditError("指示は1000文字以内にしてください")
    source_path = _image_path(job_dir, source)
    photo = is_photo(job_dir, source)  # 実写風は、直した絵にも「イメージ」の印を入れる
    if action == "retype":
        model = retype.model_label(target_type, settings)
        key = retype.required_key(target_type, settings)
        if key and not os.environ.get(key) and retype_runner is None:
            raise EditError(f"{key} が設定されていないため、作り直せません")
    else:
        model = "" if action == "flip" else generator.resolve_edit_model()
        if action != "flip" and not os.environ.get("OPENAI_API_KEY") and client_factory is None:
            raise EditError("OPENAI_API_KEY が設定されていないため、AIの手直しは使えません")
    short = storage_space.shortage(job_dir)
    if short:
        raise EditError(short)
    label = f"{retype.LABELS[target_type]}で作り直し" if action == "retype" else ACTION_LABELS[action]
    if action == "retype" and target_type == "diagram" and retype.original_type(plan) == "diagram":
        label = "図解（再生成）"

    def reserve(data):
        edits = data.setdefault("edits", [])
        if not isinstance(edits, list):
            raise EditError(UNREADABLE)
        _settle(edits)
        _mark_stale(edits, job_dir)
        running = [e for e in edits if e.get("status") in ACTIVE_EDIT_STATUSES]
        for e in running:  # 同じ依頼の二重送信は、進行中の1件を返して重複させない
            if (e.get("source") == source and e.get("action") == action and e.get("instruction") == instruction
                    and e.get("target_type", "") == target_type):
                return dict(e, duplicate=True)
        if action == "retype":
            if sum(e.get("action") == "retype" for e in running) >= MAX_ACTIVE_RETYPES_PER_JOB:
                raise EditError(f"作り直しの順番待ちが{MAX_ACTIVE_RETYPES_PER_JOB}件に達しました。終わるまでお待ちください")
        elif action != "flip" and sum(e.get("action") != "retype" for e in running) >= MAX_RUNNING_EDITS_PER_JOB:
            raise EditError(f"同時に進められる手直しは{MAX_RUNNING_EDITS_PER_JOB}件までです。終わるまでお待ちください")
        entry = {"id": uuid.uuid4().hex[:12], "source": source,
                 "output": _next_edit_name(job_dir, source, edits), "action": action,
                 "label": label, "instruction": instruction, "model": model,
                 "status": "queued", "owner": PROCESS_OWNER, "error": "",
                 "created_at": datetime.now().isoformat(timespec="seconds")}
        if action == "retype":
            entry["target_type"] = target_type
        edits.append(entry)
        return dict(entry)

    cleanup_lock = retention.wait_lock(job_dir.parent)
    if cleanup_lock is None:
        raise EditError("保存データの整理中です。少し待ってからもう一度お試しください。")
    try:
        _image_path(job_dir, source)  # Recheck after taking retention's lock.
        entry = _update(job_dir, EDITS_NAME, {"version": 1, "edits": []}, reserve)
    finally:
        cleanup_lock.unlink(missing_ok=True)
    if entry.get("duplicate"):
        return entry
    if action == "retype":
        try:  # 「この文はこの種類ではなかった」を、次の回の抽出の例として残す
            type_feedback.record(job_dir.parent, plan.get("excerpt", ""), retype.original_type(plan),
                                 target_type, job_dir.name)
        except OSError:
            pass  # 例が書けなくても、作り直しは進める
    output_path = job_dir / "images" / entry["output"]

    def started():
        def change(data):
            for e in data.get("edits", []):
                if e.get("id") == entry["id"]:
                    e.update(status="running", started_at=datetime.now().isoformat(timespec="seconds"))
                    break
        _update(job_dir, EDITS_NAME, {"version": 1, "edits": []}, change)
        resource_diagnostics.record("started", "flip" if action == "flip" else "edit")

    def finish(ok: bool, error: str = ""):
        ending = {"status": "ok" if ok else "failed", "error": error[:200],
                  "finished_at": datetime.now().isoformat(timespec="seconds")}

        def change(data):
            for e in data.get("edits", []):
                if e.get("id") == entry["id"]:
                    e.update(ending)
                    return dict(e)
            return None
        try:
            result = _update(job_dir, EDITS_NAME, {"version": 1, "edits": []}, change) or {**entry, **ending}
        except Exception as exc:
            _ENDED[entry["id"]] = ending
            print(f"  [warn] 手直しの終わりの記録を保存できませんでした: {type(exc).__name__}", flush=True)
            result = {**entry, **ending}
        resource_diagnostics.record("finished", "flip" if action == "flip" else "edit")
        return result

    def flip(slot):
        try:
            with slot:
                started()
                # 印は裏返さない。外してから反転し、入れ直す
                with (closing(open_image(source_path)) as img, photo_mark.unmarked(img) as plain,
                      closing(plain.convert("RGB")) as rgb, closing(ImageOps.mirror(rgb)) as mirrored):
                    generator._save_png(mirrored, output_path, photo=photo or plain is not img)
            return finish(True)
        except Exception as exc:
            return finish(False, str(exc) if isinstance(exc, SaveFailed) else f"左右反転に失敗: {exc}")

    if action == "flip":
        slot = image_task_now()
        if slot is not None or not run_async:
            return flip(slot or image_task())

    prompt = {"remove_text": REMOVE_TEXT_PROMPT, "add_icons": ADD_ICONS_PROMPT}.get(
        action, instruction + INSTRUCT_SUFFIX)

    def retype_work():
        ok, error = False, ""
        with _RETYPE_SLOTS:  # 順番待ち（queued）のまま、空いたら設計と生成を始める
            try:
                started()
                ok, error = (retype_runner or retype.run)(job_dir, plan, target_type, settings, entry["output"])
            except Exception as exc:
                ok, error = False, str(exc)
        finish(ok, "" if ok else retype.friendly_error(error))

    def edit_work():
        client = None
        try:
            if client_factory is not None:
                client = client_factory()
            else:
                import openai
                client = openai.OpenAI(api_key=os.environ["OPENAI_API_KEY"], timeout=180, max_retries=0)
            ok, error = generator._sync_edit_image_openai(client, source_path, prompt, output_path,
                                                          model_name=model, on_start=started, photo=photo)
        except Exception as exc:
            ok, error = False, str(exc)
        finally:
            # A caller-supplied client belongs to the caller.
            if client_factory is None and client is not None:
                try:
                    client.close()
                except Exception:
                    pass
            client = None
            # Includes client/transport cycles, after the local reference
            # and all request/image frames have gone. Never restart the worker.
            release_unused_memory()
        finish(ok, error)

    # 左右反転も、画像の枠が空いていない時は順番待ちにして、返事だけ先に返す
    work = {"retype": retype_work, "flip": lambda: flip(image_task())}.get(action, edit_work)
    def tracked():
        try:
            work()
        finally:
            with _LIVE_LOCK:
                _LIVE.discard(entry["id"])

    if run_async:
        with _LIVE_LOCK:
            _LIVE.add(entry["id"])
        try:
            threading.Thread(target=tracked, name=f"zukai-edit-{entry['id']}", daemon=True).start()
        except Exception:
            with _LIVE_LOCK:
                _LIVE.discard(entry["id"])
            return finish(False, "手直しを開始できませんでした。もう一度お試しください。")
        return entry
    work()
    return next((e for e in load_edits(job_dir) if e.get("id") == entry["id"]), entry)


# ===== 採用 =====
def set_adopted(job_dir: Path, filename: str, adopted: bool, group=None) -> dict:
    job_dir = Path(job_dir)
    _image_path(job_dir, filename)

    def change(data):
        table = data.setdefault("adopted", {})
        if not isinstance(table, dict):
            raise EditError(UNREADABLE)
        if adopted:
            table[filename] = {"group": group, "at": datetime.now().isoformat(timespec="seconds")}
        else:
            table.pop(filename, None)
        return dict(table)

    return _update(job_dir, ADOPTION_NAME, {"version": 1, "adopted": {}}, change)


_UNSAFE_NAME_RE = re.compile(r'[\\/:*?"<>|\s]+')


def _short_label(item: dict, limit: int = 20) -> str:
    """ファイル名に付ける短い見出し（要点 → 章 → 抜粋の先頭）。"""
    for key in ("keypoint", "section", "excerpt"):
        text = _UNSAFE_NAME_RE.sub("", str(item.get(key) or "")).strip("._")
        if text:
            return text[:limit]
    return ""


def _place_numbers(items: list, start: int) -> list:
    """箇所の番号（開始番号＋箇所−1）で名前の番号を決める（2026-10-22 の見直し）。

    採用した順の通し番号だと、同じ箇所で2枚採用した時や採用の無い箇所があると後ろが全部ずれ、
    ディレクターの表と合わなくなっていた。同じ箇所の2枚目以降は a・b… を付け、採用の無い箇所は番号を空ける。
    箇所の分からない画像は、いちばん後ろの番号の続きに置く。"""
    places = []
    for item in items:
        place = item.get("group") or item.get("index")
        places.append(int(place) if str(place).isdigit() and int(place) > 0 else None)
    known = [p for p in places if p]
    next_free = start + (max(known) if known else 0)
    counts = {}
    for place in places:
        if place:
            counts[place] = counts.get(place, 0) + 1
    seen, numbers = {}, []
    for place in places:
        if not place:
            numbers.append(str(next_free))
            next_free += 1
            continue
        base = str(start + place - 1)
        seen[place] = seen.get(place, 0) + 1
        numbers.append(base + ("abcdefghijklmnopqrstuvwxyz"[seen[place] - 1] if counts[place] > 1 else ""))
    return numbers


def adopted_zip(job_dir: Path, items: list, title: str, start: int = 1, *, photos=()) -> tuple:
    """採用した画像だけの ZIP（一時ファイル）と中身の枚数。

    原稿の順に並べ、ディレクターの表の番号に合わせて start から番号を振った名前にする
    （例: 105_シベリア鉄道の建設.png）。元のファイル名と抜粋は対応表 CSV に残す。
    """
    job_dir = Path(job_dir)
    adopted = load_adoption(job_dir)
    by_stem = {}
    for item in items:
        if item.get("filename"):
            by_stem[Path(item["filename"]).stem] = item
    edits = {e.get("output"): e for e in load_edits(job_dir)}
    chosen = []
    for filename in adopted:
        try:
            path = _image_path(job_dir, filename)
        except EditError:
            continue  # 採用後に消えた画像は飛ばす
        item = by_stem.get(source_stem(filename), {})
        order = item.get("group") or item.get("index") or 10 ** 6
        chosen.append(((order, item.get("variant") or "", filename), filename, path, item))
    chosen.sort(key=lambda entry: entry[0])
    start = max(1, int(start or 1))
    numbers = _place_numbers([entry[3] for entry in chosen], start)
    width = max(3, max((len(str(n).rstrip("abcdefghijklmnopqrstuvwxyz")) for n in numbers), default=3))
    rows = []
    archive = tempfile.TemporaryFile(mode="w+b")
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as zf:
        for raw_number, (_key, filename, path, item) in zip(numbers, chosen):
            digits = str(raw_number).rstrip("abcdefghijklmnopqrstuvwxyz")
            number = digits.zfill(width) + str(raw_number)[len(digits):]
            label = _short_label(item)
            name = f"{number}_{label}{path.suffix}" if label else f"{number}{path.suffix}"
            photo_frame.write_image(zf, path, name, photos)
            edit = edits.get(filename, {})
            # 別の種類で作り直した版は、作り直した後の種類を書く（元が地図でも「図解」など）
            kind = retype.LABELS.get(edit.get("target_type"), "") if edit.get("action") == "retype" else ""
            rows.append([raw_number, name, filename, item.get("group") or item.get("index") or "", item.get("variant", ""),
                         kind or item.get("variant_label", ""), edit.get("label", ""), item.get("section", ""),
                         item.get("excerpt", "")])
        count = len(rows)
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["番号", "ファイル名", "元のファイル名", "箇所番号", "案", "種類", "手直し", "章", "原稿の抜粋"])
        writer.writerows(rows)
        zf.writestr("採用一覧.csv", "﻿" + buffer.getvalue(), compress_type=zipfile.ZIP_DEFLATED)
        span = f"（番号 {numbers[0]}〜{numbers[-1]}）" if count else ""
        # Private archive matching needs only a job-specific fingerprint, never the card URL.
        try:
            card = _read(job_dir / "request.json", {}).get("card", "")
        except (OSError, ValueError, AttributeError, EditError):
            card = ""
        if isinstance(card, str) and re.fullmatch(r"[a-zA-Z0-9]{8}", card):
            ref = hashlib.sha256(f"zukai-v1/{job_dir.name}/{card}".encode()).hexdigest()[:32]
            zf.comment = ("z1:" + ref).encode("ascii")
        zf.writestr("README.txt", f"{title}\n採用した画像 {count} 枚{span}。未採用は欠番、同じ箇所は a・b で区別します。採用一覧.csv 参照。\n",
                    compress_type=zipfile.ZIP_DEFLATED)
    archive.seek(0)
    return archive, count
