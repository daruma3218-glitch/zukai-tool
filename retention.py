#!/usr/bin/env python3
"""Disk measurements and compatibility with previously trimmed jobs.

No file is retired by age or utilization. Only a verified publication in
production_history can release generated images.
"""
import json
import os
import re
import shutil
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

JOB_ID_RE = re.compile(r"^\d{8}_\d{6}(?:_[0-9a-f]{6})?$")
TERMINAL_STATUSES = {"completed", "error", "cancelled", "interrupted"}
STALE_ACTIVE_DAYS = 3
LOCK_NAME = ".retention.lock"
LOCK_STALE_SECONDS = 30 * 60
LOG_NAME = "retention_log.jsonl"
STATE_NAME = "retention_state.json"
ADOPTION_NAME = "adoption.json"
TRIM_MARKER = "retention_trimmed.json"
_SAFE_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*\.(?:png|jpe?g|webp)$", re.IGNORECASE)


def retention_days() -> int:
    try:
        return int(os.environ.get("ZUKAI_RETENTION_DAYS", "30"))
    except ValueError:
        return 30


def max_usage_ratio() -> float:
    try:
        value = float(os.environ.get("ZUKAI_RETENTION_MAX_USAGE", "0.80"))
    except ValueError:
        value = 0.80
    return min(max(value, 0.2), 0.98)


def _parse_time(value) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.replace(tzinfo=None)


def _read_state(job_dir: Path) -> dict:
    try:
        data = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def last_update(job_dir: Path) -> datetime:
    """job.json の updated_at。無ければ主要ファイルとフォルダの更新時刻の最大値。"""
    parsed = _parse_time(_read_state(job_dir).get("updated_at"))
    if parsed:
        return parsed
    stamps = []
    for path in (job_dir, job_dir / "job.json", job_dir / "manifest.json"):
        try:
            stamps.append(path.stat().st_mtime)
        except OSError:
            pass
    return datetime.fromtimestamp(max(stamps)) if stamps else datetime.now()


def is_finished(job_dir: Path, now: Optional[datetime] = None) -> bool:
    """終わったジョブか。実行中・待機中でも、3日以上更新が止まっていれば終わったものとみなす。"""
    now = now or datetime.now()
    edits_path = job_dir / "edits.json"
    if edits_path.exists():
        try:
            edits = json.loads(edits_path.read_text(encoding="utf-8")).get("edits", [])
            if any(e.get("status") in {"queued", "running"} for e in edits):
                return False
        except (OSError, ValueError, AttributeError, TypeError):
            return False  # Do not delete images when edit ownership is unknown.
    status = _read_state(job_dir).get("status")
    if status in TERMINAL_STATUSES:
        return True
    return now - last_update(job_dir) >= timedelta(days=STALE_ACTIVE_DAYS)


def adopted_files(job_dir: Path) -> tuple:
    """(採用した画像のファイル名の集合, 採用記録を読めたか)。記録が無ければ (空, True)。"""
    path = Path(job_dir) / ADOPTION_NAME
    if not path.exists():
        return set(), True
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set(), False
    table = data.get("adopted") if isinstance(data, dict) else None
    if not isinstance(table, dict):
        return set(), False
    keep = {name for name in table if isinstance(name, str) and _SAFE_IMAGE_RE.match(name)}
    # 手直しした版を採用した場合は、画面で版を元画像にひも付けて出すため元画像も残す
    try:
        edits = json.loads((Path(job_dir) / "edits.json").read_text(encoding="utf-8")).get("edits", [])
    except (OSError, ValueError, AttributeError):
        edits = []
    for edit in edits if isinstance(edits, list) else []:
        if isinstance(edit, dict) and edit.get("output") in keep:
            source = edit.get("source")
            if isinstance(source, str) and _SAFE_IMAGE_RE.match(source):
                keep.add(source)
    for name in list(keep):
        match = re.match(r"^(.+?)__e\d+(\.[A-Za-z]+)$", name)
        if match:
            keep.add(match.group(1) + match.group(2))
    return keep, True


def is_trimmed(job_dir: Path) -> bool:
    """保存期限の整理で、採用画像だけを残したジョブか。"""
    return (Path(job_dir) / TRIM_MARKER).is_file()


def expires_at(job_dir: Path, days: Optional[int] = None) -> Optional[datetime]:
    """自動削除（採用のあるジョブは採用外の画像の削除）の予定日時。無効時・実行中・整理済みは None。"""
    days = retention_days() if days is None else days
    if days <= 0 or is_trimmed(job_dir) or not is_finished(job_dir):
        return None
    return last_update(job_dir) + timedelta(days=days)


def load_state(output_dir: Path) -> dict:
    """直近の容量計測（画面の知らせ用）。"""
    try:
        data = json.loads((Path(output_dir) / STATE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _disk_usage(output_dir: Path, usage_fn: Callable):
    try:
        usage = usage_fn(str(output_dir))
    except OSError:
        return None
    return usage if usage.total > 0 and 0 <= usage.used <= usage.total else None


def _previous_measurement(state: dict) -> Optional[dict]:
    sample = state.get("last_measurement")
    if "last_measurement" not in state:
        # 旧形式は容量整理後の使用率を解放予定量から計算していた。
        if state.get("capacity_triggered") and (state.get("deleted") or state.get("trimmed")):
            return None
        sample = state
    if isinstance(sample, dict) and _parse_time(sample.get("at")):
        ratio = sample.get("usage_ratio")
        if type(ratio) in (int, float) and 0 <= ratio <= 1:
            return {"at": sample["at"], "usage_ratio": ratio}
    return None


def _job_dirs(output_dir: Path) -> list:
    if not output_dir.is_dir():
        return []
    root = output_dir.resolve()
    found = []
    for path in output_dir.iterdir():
        try:
            if (JOB_ID_RE.match(path.name) and path.is_dir() and not path.is_symlink()
                    and path.resolve().parent == root):
                found.append(path)
        except OSError:
            continue
    return found


def _dir_bytes(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path, followlinks=False):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


def _acquire_lock(output_dir: Path) -> Optional[Path]:
    lock = output_dir / LOCK_NAME
    try:
        if lock.exists() and time.time() - lock.stat().st_mtime > LOCK_STALE_SECONDS:
            lock.unlink(missing_ok=True)
        fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode("ascii"))
        os.close(fd)
        return lock
    except FileExistsError:
        return None
    except OSError:
        return None


def wait_lock(output_dir: Path, seconds: float = 2.0) -> Optional[Path]:
    """鍵が空くのを少しだけ待つ。鍵は全部の回で1つなので、ほかの人の手直しと同じ瞬間に当たっただけで
    「保存データの整理中です」と断っていた（2026-12-24）。整理そのものが動いている時は、今までどおり断る。"""
    deadline = time.monotonic() + seconds
    while True:
        lock = _acquire_lock(output_dir)
        if lock is not None or time.monotonic() > deadline:
            return lock
        time.sleep(0.05)


def _log(output_dir: Path, entry: dict) -> None:
    try:
        with open(output_dir / LOG_NAME, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def run_retention(output_dir: Path, *, now: Optional[datetime] = None, days: Optional[int] = None,
                  max_usage: Optional[float] = None,
                  usage_fn: Callable = shutil.disk_usage, dry_run: bool = False) -> dict:
    """Measure disk pressure only, including from legacy scheduler calls."""
    output_dir = Path(output_dir)
    now = now or datetime.now()
    days = retention_days() if days is None else days
    max_usage = max_usage_ratio() if max_usage is None else max_usage
    summary = {"checked": 0, "deleted": [], "trimmed": [], "kept_unreadable": [], "skipped_locked": False,
               "dry_run": dry_run, "capacity_triggered": False, "warning": None}
    if not output_dir.is_dir():
        return summary
    lock = _acquire_lock(output_dir)
    if lock is None:
        summary["skipped_locked"] = True
        return summary
    try:
        jobs = _job_dirs(output_dir)
        summary["checked"] = len(jobs)
        summary["kept_unreadable"] = [j.name for j in jobs if not adopted_files(j)[1]]
        at = now.isoformat(timespec="seconds")
        initial = _disk_usage(output_dir, usage_fn)
        measured = initial
        ratio = initial.used / initial.total if initial else None
        if ratio is not None and ratio > max_usage:
            summary["capacity_triggered"] = True

        latest = measured or initial
        last_measurement = ({"at": at, "usage_ratio": round(latest.used / latest.total, 4)}
                            if latest else _previous_measurement(load_state(output_dir)))
        if ratio is None:
            summary["warning"] = "保存領域の現在の使用率を確認できませんでした。"
            if last_measurement:
                when = last_measurement["at"].replace("T", " ")
                summary["warning"] += (f"前回の実測は{when}（サーバー時刻）の"
                                       f"{last_measurement['usage_ratio']:.1%}です。")
        elif ratio > max_usage:
            summary["warning"] = (f"保存領域の{int(ratio * 100)}%を使っています。"
                                  "容量だけを理由に画像は削除しません。管理者にご連絡ください。")
        if summary["warning"]:
            _log(output_dir, {"at": at, "action": "warning", "reason": summary["warning"], "dry_run": dry_run})
        summary["usage_ratio"] = round(ratio, 4) if ratio is not None else None
        if not dry_run:
            state = {"at": at, "usage_ratio": summary["usage_ratio"], "last_measurement": last_measurement,
                     "deleted": len(summary["deleted"]), "trimmed": len(summary["trimmed"]),
                     "capacity_triggered": summary["capacity_triggered"], "warning": summary["warning"]}
            try:
                (output_dir / STATE_NAME).write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass
        return summary
    finally:
        lock.unlink(missing_ok=True)


_scheduler_started = False
_scheduler_lock = threading.Lock()


def start_scheduler(output_dir: Path, interval_hours: float = 6, initial_delay: float = 60) -> bool:
    """起動後に1回、その後は一定間隔で自動削除を走らせる（プロセスごとに1本だけ）。"""
    global _scheduler_started
    if os.environ.get("ZUKAI_RETENTION_SCHEDULER", "on").lower() == "off" or "PYTEST_CURRENT_TEST" in os.environ:
        return False
    with _scheduler_lock:
        if _scheduler_started:
            return False
        _scheduler_started = True

    def loop():
        time.sleep(initial_delay)
        while True:
            try:
                run_retention(output_dir)
            except Exception as exc:  # 自動削除の失敗で本体を止めない。記録だけ残す。
                print(f"[retention] error: {exc}", flush=True)
            time.sleep(interval_hours * 3600)

    threading.Thread(target=loop, name="zukai-retention", daemon=True).start()
    return True


def run_in_background(output_dir: Path) -> None:
    """ジョブ完了時など、処理を待たせずに1回だけ走らせる。"""
    if "PYTEST_CURRENT_TEST" in os.environ:
        return
    threading.Thread(target=lambda: run_retention(output_dir), name="zukai-retention-once",
                     daemon=True).start()
