"""試験から外へ出さない（2026-12-23 [studio-brushup-20261223]）。import した時点で止める。

手元の PC には契約の CLI や通知の鍵が、サーバーには画像 AI の鍵がある。試験で差し替えを忘れると、
本物の AI に頼んだり、本物の部屋へ知らせたりしてしまう。裏のスレッドは試験が終わった後にも動くため、
試験ごとの差し替えではなく、最初に1度だけ止めて戻さない。
pytest は conftest.py、実画面の確認（browser_*.py）はそれぞれの先頭から読み込む。
"""
import os
import socket
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# 保存先を指定せずに走らせても、手元の本物の output へ書かない
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="zukai-tests-"))
import subscription_runtime  # noqa: E402

BLOCKED = []
for _name in ("CHATWORK_BOT_API_TOKEN", "CHATWORK_API_TOKEN", "GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
              "RENDER_DEPLOY_HOOK", "SUPABASE_URL", "SUPABASE_KEY", "SUPABASE_SERVICE_KEY"):
    os.environ.pop(_name, None)


def _remember(what):
    where = [f"{Path(f.filename).name}:{f.lineno} {f.name}" for f in traceback.extract_stack()
             if str(ROOT) in f.filename and "subscription_runtime" not in f.filename]
    BLOCKED.append((os.environ.get("PYTEST_CURRENT_TEST", "試験の外"), what, " < ".join(where[::-1][2:6])))


_popen_init = subprocess.Popen.__init__


def _no_real_cli(process, args, *rest, **options):
    first = args[0] if isinstance(args, (list, tuple)) else str(args).split()[0]
    if Path(str(first)).name.lower().startswith(("claude", "codex")):
        _remember("AI")
        raise FileNotFoundError("試験からは契約の CLI を起動しません")
    return _popen_init(process, args, *rest, **options)


# 中継や CLI の関数そのものは試験の対象なので残し、その外側（プログラムの起動と通信）で止める
subprocess.Popen.__init__ = _no_real_cli
subscription_runtime.start_notification_pump = lambda: None

_connect = socket.socket.connect


def _local_only(sock, address):
    host = address[0] if isinstance(address, tuple) else ""
    if isinstance(address, tuple) and host not in {"127.0.0.1", "localhost", "::1"}:
        _remember("通信")
        raise ConnectionRefusedError("試験からは外へつなぎません")
    return _connect(sock, address)


socket.socket.connect = _local_only
