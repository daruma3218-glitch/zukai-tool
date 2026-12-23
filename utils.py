#!/usr/bin/env python3
"""共通ユーティリティ - JSON パースと Claude API 呼び出し"""

try:
    from . import subscription_runtime as _subscription
except ImportError:
    import subscription_runtime as _subscription


import json
import os
import tempfile
import time
from pathlib import Path

import anthropic

# サブスクLLMゲートウェイ (2026-08-13): Render → 社長PCワーカー → Claude Code CLI
# ワーカー不在・認証失敗時は停止する。従量LLM APIへは切り替えない。
try:
    from subsk_gateway import gateway_generate as _gateway_generate
except Exception:
    _gateway_generate = None


def load_env(project_root: Path) -> None:
    """.env ファイルから環境変数を読み込む

    既存の環境変数が空文字列のときも .env で上書きする
    （setdefault だと空文字を「設定済み」と判定してしまうため）。
    """
    env_path = project_root / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if "=" not in line or line.startswith("#"):
            continue
        key, val = line.split("=", 1)
        val = val.strip().strip('"').strip("'")
        if val and val != "your_api_key_here":
            existing = os.environ.get(key, "")
            if not existing:  # 未設定 or 空文字列なら上書き
                os.environ[key] = val


def get_anthropic_client() -> anthropic.Anthropic:
    return _subscription.SubscriptionClient(tool='zukai')


def claude_query(
    client: anthropic.Anthropic,
    query: str,
    system: str,
    max_tokens: int = 4096,
    model: str = "claude-sonnet-5",
    max_retries: int = 3,
    workload: str = "assets_plan",
    effort: str = "high",
    cancel_check=None,
) -> str:
    if cancel_check:
        cancel_check()
    result = _subscription.generate(system, query, tool='zukai', model=model, max_tokens=max_tokens,
                                    workload=workload, effort=effort, timeout=900,
                                    cancel_check=cancel_check)[0]
    if cancel_check:
        cancel_check()
    return result


def parse_json_array(text: str) -> list:
    """テキストからJSON配列を抽出（コードブロック対応）"""
    if not text:
        return []
    text = text.strip()
    # ```json ... ``` を剥がす
    if "```json" in text:
        text = text.split("```json", 1)[1]
        if "```" in text:
            text = text.split("```", 1)[0]
        text = text.strip()
    elif "```" in text:
        parts = text.split("```")
        if len(parts) >= 2:
            text = parts[1].strip()

    start = text.find("[")
    end = text.rfind("]")
    if start == -1 or end == -1 or end <= start:
        return []

    candidate = text[start:end + 1]
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        pass

    # 末尾欠損の修復試行
    for suffix in ['"}]', '}]', ']']:
        try:
            return json.loads(candidate + suffix)
        except json.JSONDecodeError:
            continue

    # 修復: シングルクォートをダブルクォートに置換（最終手段）
    try:
        return json.loads(candidate.replace("'", '"'))
    except json.JSONDecodeError:
        pass

    return []


def parse_json_object(text: str) -> dict:
    """テキストからJSONオブジェクトを抽出"""
    if not text:
        return {}
    text = text.strip()
    if "```json" in text:
        text = text.split("```json", 1)[1]
        if "```" in text:
            text = text.split("```", 1)[0]
        text = text.strip()
    elif "```" in text:
        parts = text.split("```")
        if len(parts) >= 2:
            text = parts[1].strip()

    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return {}

    candidate = text[start:end + 1]
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        pass

    for suffix in ['"}]}', '"}}', '}']:
        try:
            return json.loads(candidate + suffix)
        except json.JSONDecodeError:
            continue

    return {}


def save_json(path: Path, data) -> None:
    """同じディレクトリで書き終えてから置換し、読取側に途中のJSONを見せない。"""
    path.parent.mkdir(parents=True, exist_ok=True)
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


def load_json(path: Path, default=None):
    """JSON ファイルを読み込み"""
    if not path.exists():
        return default if default is not None else {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):  # 途中で切れた日本語（UnicodeDecodeError）も、読めない記録として扱う
        return default if default is not None else {}


def saved_title(job_dir: Path, *records) -> str:
    """回の題。終わりまで進まなかった回は記録に題が無いことがあるので、その時だけ原稿の分析の結果から取る。"""
    def title_in(record):
        title = record.get("title") if isinstance(record, dict) else None
        return title.strip() if isinstance(title, str) else ""
    return next(filter(None, map(title_in, records)), "") or title_in(load_json(Path(job_dir) / "analysis.json", {}))


def decode_text(raw: bytes):
    """原稿ファイル（.txt）の文字。読めなければ None（2026-12-24）。

    以前は UTF-8 で読めない文字を黙って捨てていて、Windows のメモ帳で古い形式で保存した原稿は、
    日本語がほとんど消えたまま生成が始まることがあった。
    """
    try:
        return raw.decode("utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")
    except UnicodeDecodeError:
        pass
    loose = raw.decode("utf-8", errors="ignore")
    if len(raw) - len(loose.encode("utf-8")) <= len(raw) // 200:
        return loose  # ごく一部だけ壊れた UTF-8。今までどおり、その文字だけを除く
    try:
        text = raw.decode("cp932")
    except UnicodeDecodeError:
        return None
    return None if "\x00" in text else text  # 文書や画像など、文字のファイルでない物がたまたま読めた時
