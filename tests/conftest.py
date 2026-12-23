"""テスト共通の設定。"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from offline import BLOCKED  # noqa: E402  読み込んだ時点で、本物の AI・画像 AI・Chatwork・外への通信を止める


def pytest_terminal_summary(terminalreporter):
    if BLOCKED:
        terminalreporter.write_line(f"外へ出ようとした試験（止めました）: {len(BLOCKED)} 回")
        for test, what, where in BLOCKED:
            terminalreporter.write_line(f"[blocked:{what}] {test} :: {where}")
