"""画像 AI の失敗を見分け、人に見せる時は次に何をすればよいか分かる短い日本語にする（2026-12-24）。

記録（images_progress.json・edits.json の error）には元の文を残し、画面に出す時だけ言い換える。
言い換えの前は「失敗」の2文字か、「Error code: 429 - {'error': …」のような英語だけが出ていた。
見分けは、もう一度頼むか・どれだけ待つかの判断（generator.py）にも使う。
"""
import re

GENERIC = "画像を作れませんでした。もう一度お試しください。"
_JAPANESE = re.compile(r"[ぁ-んァ-ヶ一-龠]")
_QUOTA = r"insufficient_quota|billing_hard_limit|credit balance|prepay|credits? (?:is|are) depleted|per_?day"
_SAFETY = r"safety|content policy|moderation|prohibited_content|blocked"
_BUSY = r"\b429\b|rate.?limit|resource_exhausted|too many requests|exceeded your current quota"
_SETUP = (r"invalid openai api key|invalid api key|incorrect api key|api key not valid|permission_denied|\b401\b|\b403\b|"
          r"model not available|model_not_found|_API_KEY")
_SLOW = r"timeout|timed out|deadline"
_EMPTY = r"text only|no image in response|no data in response|neither b64_json"
_LINK = (r"\b50[0234]\b|unavailable|overloaded|internal error|internal server|connection|disconnected|reset by peer|"
         r"max retries")
_RULES = [(re.compile(pattern, re.I), message) for pattern, message in (
    (_QUOTA, "画像AIの利用の上限（料金か1日の回数）に達しています。管理者に連絡してください。"),
    (_BUSY, "画像AIが混み合っているか、利用の上限です。数分おいて、もう一度お試しください。続く時は管理者に連絡してください。"),
    (_SAFETY, "画像AIの安全の決まりに触れたため、描けませんでした。人の名前・事件・暴力などの言い方を避けた別の絵をご検討ください。"),
    (_SETUP, "画像AIの接続の設定に問題があります。管理者に連絡してください。"),
    (_SLOW, "画像AIの返事が時間内に届きませんでした。もう一度お試しください。"),
    (_EMPTY, "画像AIが絵を返しませんでした。もう一度お試しください。"),
    (_LINK, "画像AIとの通信が途切れました。少し待って、もう一度お試しください。"),
)]
# 日本語で始まっていても、後ろがプログラムの英語の文になっている失敗
_OWN = {"左右反転に失敗": "左右反転できませんでした。もう一度お試しください。",
        "地図の描画に失敗": "地図を描けませんでした。ほかの候補か、別の抜粋の図をお使いください。"}
_quota, _busy, _safety, _setup = (re.compile(text, re.I) for text in (_QUOTA, _BUSY, _SAFETY, _SETUP))
_brief = re.compile("|".join((_BUSY, _SLOW, _EMPTY, _LINK)), re.I)


def plain(raw, fallback=GENERIC):
    """失敗の文（英語・日本語どちらでも）を、スタッフに見せる短い日本語にする。日本語で書いた理由はそのまま返す。"""
    text = str(raw or "").strip()
    own = next((message for start, message in _OWN.items() if text.startswith(start)), "")
    if own or _JAPANESE.search(text):
        return own or text
    for pattern, message in _RULES:
        if pattern.search(text):
            return message
    return fallback


def quota(raw):
    """料金か1日の回数の上限か。待っても直らないので、頼み直さない。"""
    return bool(_quota.search(str(raw or "")))


def busy(raw):
    """混雑か。少し長めに待ってから頼み直す。"""
    text = str(raw or "")
    return bool(_busy.search(text)) and not _quota.search(text)


def brief(raw):
    """もう一度頼めば描けそうな、一時的な失敗（混雑・時間切れ・通信切れ・絵を返さない）か。"""
    text = str(raw or "")
    return bool(_brief.search(text)) and not any(lasting.search(text) for lasting in (_quota, _safety, _setup))


def run_message(exc, fallback="途中で思わぬエラーが起きて、止まりました。「未生成分だけ再生成」が出ていれば、続きから作れます。"):
    """回が途中で止まった理由。日本語で書いた理由はそのまま、プログラムの英語の文は短い案内にする（元の文はログに残る）。"""
    text = str(exc or "").strip()
    return text[:300] if _JAPANESE.search(text) else fallback


def reasons(items, limit=2):
    """描けなかった画像の理由を、多い順に「理由（番号）」で返す。"""
    found = {}
    for item in items:
        if item.get("status") == "failed" or item.get("success") is False:
            number = f"{item.get('group') or item.get('index')}{item.get('variant') or ''}"
            found.setdefault(plain(item.get("error")), []).append(number)
    ranked = sorted(found.items(), key=lambda entry: -len(entry[1]))[:limit]
    return [f"{text}（No.{'・'.join(numbers[:8])}{'ほか' if len(numbers) > 8 else ''}）" for text, numbers in ranked]


def shown(entry):
    """画面へ渡す画像・手直しの記録。失敗の文だけを言い換え、元の文は error_detail に残す。"""
    if not isinstance(entry, dict):
        return entry
    raw = entry.get("error")
    text = plain(raw) if raw else raw
    return entry if text == raw else {**entry, "error": text, "error_detail": raw}
