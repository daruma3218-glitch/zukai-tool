"""Cloudflare Access のログインの証明を確かめる（2026-10-14・原稿スタジオ・全体管理基盤と同じ方式）。

新しい入口（〇〇.apprendre.jp）は Cloudflare Access（チーム apprendre・登録メールへのコード）の後ろにある。
Access を通った要求には、署名つきの証明（ヘッダー Cf-Access-Jwt-Assertion）が付く。
ここでは署名（RS256・チームの公開鍵）・発行元・宛先（このアプリの AUD）・期限をすべて確かめ、
合えばログイン済みとして扱う。本番では毎回証明を要求し、旧パスワードや過去のセッションだけでは通さない。

- ローカルで設定がない場合だけ従来のパスワード認証を使う。本番でAUDが欠けた場合は拒否する。
- 旧住所の画面は新住所へ案内し、APIや旧パスワードの送信は401にする。
- 作られた証明（ヘッダーを手で付けた要求）は、署名が合わないので通らない。
- 証明の中身・鍵・メールはログに出さない（合わなかった理由の種類だけ）。
"""
from __future__ import annotations

import logging
import os
import threading

import jwt

HEADER = "Cf-Access-Jwt-Assertion"
DEFAULT_TEAM = "https://apprendre.cloudflareaccess.com"

_log = logging.getLogger(__name__)
_LOCK = threading.Lock()
_CLIENT: tuple | None = None


def _settings() -> tuple[str, tuple[str, ...]]:
    aud = tuple(a.strip() for a in os.environ.get("CF_ACCESS_AUD", "").split(",") if a.strip())
    team = (os.environ.get("CF_ACCESS_TEAM_DOMAIN", "") or DEFAULT_TEAM).strip().rstrip("/")
    return team, aud


def enabled() -> bool:
    """Cloudflare のログインを受け付ける設定か（AUD が入っているか）。"""
    return bool(_settings()[1])


def required() -> bool:
    """本番は設定漏れでも閉じる。ローカルでは従来の開発用ログインを維持する。"""
    return enabled() or bool(os.environ.get("RENDER_SERVICE_ID", "").strip())


def _origin(value: str):
    """Browser Origin is an HTTPS authority, never a path or a trusted Host header."""
    from urllib.parse import urlsplit
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.path or parsed.query or parsed.fragment
                or "\\" in value or any(char.isspace() for char in value)):
            return None
        return parsed.scheme, parsed.hostname.lower(), 443 if parsed.port is None else parsed.port
    except ValueError:
        return None


def _foreign_browser_write(canonical_url: str) -> bool:
    from flask import request
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return False
    site = request.headers.get("Sec-Fetch-Site", "").lower()
    if site == "cross-site":
        return True
    origin = request.headers.get("Origin")
    if origin == "null" and site == "same-origin":
        # 送信元の名前を隠す設定のブラウザーでは、この画面からの送信も null で届く（12/23 原稿スタジオで先生の回答が3回とも断られた）。
        # Sec-Fetch-Site はブラウザーだけが付ける印で、よそのサイトからの送信（転送を挟んだ物も）には same-origin が付かない。
        return False
    if origin is not None:
        expected = _origin(canonical_url.rstrip("/"))
        return expected is None or _origin(origin) != expected
    # Sibling subdomains are not trusted. JWT-authenticated machine clients,
    # which send neither browser header, retain their existing behavior.
    return site == "same-site"


def enforce_studio_access(canonical_url: str, *, health_paths=()):
    """全画面・APIを保護し、既存の非機密な診断口だけを残す。

    更新制御は外側のDeployGuardが署名を検証するため、ここでは例外を設けない。
    """
    from urllib.parse import urlsplit
    from flask import jsonify, redirect, request, session

    if not required():
        return None
    if request.method in {"GET", "HEAD"} and request.path in health_paths:
        return None
    if verified_email(request.headers):
        if _foreign_browser_write(canonical_url):
            response = jsonify(error="正規の画面を開き直して操作してください。")
            response.status_code = 403
            response.headers["Cache-Control"] = "no-store"
            return response
        session.permanent = True
        session["authenticated"] = True
        return None

    session.pop("authenticated", None)
    canonical = urlsplit(canonical_url)
    if (request.method in {"GET", "HEAD"} and not request.path.startswith("/api/")
            and request.host.partition(":")[0].lower() != canonical.hostname):
        path = request.full_path.rstrip("?")
        destination = canonical_url if request.path in {"/login", "/logout"} else canonical_url.rstrip("/") + path
        response = redirect(destination, code=302)
    else:
        response = jsonify(error="新しい入口からログインしてください。", login_url=canonical_url)
        response.status_code = 401
    response.headers["Cache-Control"] = "no-store"
    return response


def _jwks(team: str) -> "jwt.PyJWKClient":
    global _CLIENT
    with _LOCK:
        if _CLIENT is None or _CLIENT[0] != team:
            # 公開鍵は1時間覚える（Cloudflare は約6週間ごとに入れ替え、前の鍵も7日は有効）
            _CLIENT = (team, jwt.PyJWKClient(team + "/cdn-cgi/access/certs", cache_keys=True, lifespan=3600, timeout=10))
        return _CLIENT[1]


def verified_email(headers, *, key_resolver=None) -> str:
    """証明が正しければメール（小文字）を返す。無い・合わない時は空の文字。例外は外に出さない。
    key_resolver は試験用（token → 公開鍵）。"""
    team, aud = _settings()
    try:
        token = (headers.get(HEADER) or "").strip()
    except Exception:
        return ""
    if not aud or not token:
        return ""
    try:
        if jwt.get_unverified_header(token).get("alg") != "RS256":
            return ""
        key = key_resolver(token) if key_resolver else _jwks(team).get_signing_key_from_jwt(token).key
        claims = jwt.decode(token, key, algorithms=["RS256"], audience=list(aud), issuer=team, leeway=30,
                            options={"require": ["exp", "iat", "iss", "aud"]})
    except Exception as exc:  # 署名違い・期限切れ・宛先違い・鍵の取得の失敗など
        _log.warning("cloudflare access: proof rejected (%s)", type(exc).__name__)
        return ""
    email = str(claims.get("email") or "").strip().lower()
    return email if "@" in email else ""
