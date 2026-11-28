"""investor-portal（公開）: 出資者ポータル（docs/investor_portal.md）。

URL の合言葉（/r/<合言葉>/）が正しいときだけ、月次損益計算書のページを返す。違えば、ほかの存在しないページと同じ 404。
このサービスは専用バケットを読むだけ（Firestore・Asana・秘密情報には触れない。サービスアカウントの権限もそれだけ）。
注意: Cloud Run のリクエストのログには URL（合言葉を含む）が残る。ログを見られるのはプロジェクトの管理者だけ（docs §4）。
"""

from __future__ import annotations

import html
import json
import logging
import secrets
import threading
import time
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from . import investor_portal as ip
from . import logs
from .config import settings

logs.setup()
log = logging.getLogger("investor-portal")
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

# バケットの読み取りを Cloud Storage の無料枠（月 5,000 回の一覧・50,000 回の読み取り）に十分収めるため、長めに覚えておく。
# 新しい月は毎月 10日以降に1回足すだけなので、表示が最大6時間遅れてもよい。
CACHE_SEC = 6 * 3600     # 月のデータ（一覧 1 回 ＋ 月の数だけ読む）
ACCESS_CACHE_SEC = 300   # 合言葉のハッシュ（作り直したら、5分以内に古い URL が見られなくなる。総当たりされても月 9,000 回以下）
FAIL_CACHE_SEC = 60      # 読めなかったときも1分は覚えておき、その間はバケットに問い合わせない（失敗の連続で読み取りを増やさない）
TEMPLATE = Path(__file__).with_name("investor_portal.html")
_lock = threading.Lock()
_cache: dict = {"access": (0.0, None), "months": (0.0, None)}
_bucket: ip.Bucket | None = None


class _Failed:
    """読めなかったことの控え（FAIL_CACHE_SEC のあいだ、同じ失敗として扱う）。"""

# どの応答にも付ける（検索に載せない・URL を外へ漏らさない・ほかのサイトに埋め込ませない）
BASE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Robots-Tag": "noindex, nofollow, noarchive",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
    "Strict-Transport-Security": "max-age=31536000",
}


def bucket() -> ip.Bucket:
    global _bucket
    if _bucket is None:
        # 失敗は長く待たせない（やり直しは1回、5秒まで）
        _bucket = ip.Bucket(settings().investor_portal.bucket, ip.token_fn(), attempts=2, timeout=5)
    return _bucket


def _cached(key: str, ttl: float, load, keep_stale: bool = False):
    """keep_stale: 読み直せなかったとき、前に読めた値を出し続ける（月のデータだけ。合言葉は古い値を使わない。
    作り直した直後にバケットを読めないと、漏れた古い URL が見られ続けてしまうため）。"""
    with _lock:
        at, value = _cache[key]
        age = time.monotonic() - at
        if isinstance(value, _Failed) and age < FAIL_CACHE_SEC:
            raise RuntimeError("少し前にバケットを読めなかった（1分おいて読み直す）")
        if value is not None and not isinstance(value, _Failed) and age < ttl:
            return value
    try:
        value = load()
    except Exception:
        with _lock:
            prev = _cache[key][1]
            if keep_stale and prev is not None and not isinstance(prev, _Failed):
                # 前に読めた値があれば、それを出し続け、1分後に読み直す
                _cache[key] = (time.monotonic() - ttl + FAIL_CACHE_SEC, prev)
                log.exception("バケットを読み直せない。前に読めた値を出す")
                return prev
            _cache[key] = (time.monotonic(), _Failed())
        raise
    with _lock:
        _cache[key] = (time.monotonic(), value)
    return value


def _access() -> dict:
    def load() -> dict:
        raw = bucket().get(ip.ACCESS_OBJECT)
        try:
            return json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            log.error("合言葉の設定（%s）が読めない", ip.ACCESS_OBJECT)
            return {}
    return _cached("access", ACCESS_CACHE_SEC, load)


def _months() -> list[dict]:
    return _cached("months", CACHE_SEC, lambda: ip.read_months(bucket()), keep_stale=True)


def not_found() -> Response:
    """合言葉が違うときも、存在しないページと同じ応答にする（合言葉があるかどうかを分からせない）。"""
    return JSONResponse({"detail": "Not Found"}, status_code=404, headers=BASE_HEADERS)


def _allowed(token: str) -> bool:
    if not ip.TOKEN_RE.match(token or ""):
        return False
    try:
        return ip.token_ok(token, _access())
    except Exception:
        log.exception("合言葉の設定を読めない")
        return False


def render(months: list[dict], nonce: str) -> str:
    notes = [{"from": m, "text": t} for m, t in ip.NOTES]
    data = json.dumps({"months": months, "version": ip.VERSION, "notes": notes}, ensure_ascii=False)
    data = data.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    page = TEMPLATE.read_text(encoding="utf-8")
    return (page.replace("{{NONCE}}", html.escape(nonce, quote=True))
                .replace("{{VERSION}}", html.escape(ip.VERSION))
                .replace("{{DATA}}", data))


@app.get("/health")
def health() -> Response:
    """外部から動いているかを見る用。データには触れない。"""
    return JSONResponse({"ok": True, "version": ip.VERSION}, headers=BASE_HEADERS)


@app.get("/r/{token}")
def portal_no_slash(token: str) -> Response:
    if not _allowed(token):
        return not_found()
    return RedirectResponse(f"/r/{token}/", status_code=308, headers=BASE_HEADERS)


@app.get("/r/{token}/")
def portal(token: str) -> Response:
    if not _allowed(token):
        return not_found()
    try:
        months = _months()
    except Exception:
        log.exception("出資者ポータルの月のデータを読めない")
        return HTMLResponse("<!doctype html><meta charset=utf-8><title>月次損益計算書</title>"
                            "<p>ただいま表示できません。時間をおいて開き直してください。</p>",
                            status_code=503, headers=BASE_HEADERS)
    nonce = secrets.token_urlsafe(16)
    csp = (f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; img-src data:; "
           "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
    return HTMLResponse(render(months, nonce), headers={**BASE_HEADERS, "Content-Security-Policy": csp})


@app.api_route("/{path:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
def anything_else(path: str) -> Response:
    return not_found()
