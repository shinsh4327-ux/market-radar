"""HTTP helper: 표준 라이브러리만 사용. 호스트별 속도 제한, 재시도, gzip 처리."""
from __future__ import annotations

import gzip
import http.client
import json
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from typing import Any, Dict, Optional

# 정직한 일반 UA. 브라우저로 위장하지 않는다(막는 사이트는 쓰지 않는다).
DEFAULT_UA = "market-radar/0.1 (personal-use market monitor)"

# 호스트별 최소 요청 간격(초). 설정에서 덮어쓸 수 있다.
HOST_MIN_INTERVAL: Dict[str, float] = {
    "www.sec.gov": 0.25,
    "data.sec.gov": 0.25,
    "query1.finance.yahoo.com": 0.6,
    "query2.finance.yahoo.com": 0.6,
    "news.google.com": 1.0,
    "opendart.fss.or.kr": 0.2,
}
DEFAULT_MIN_INTERVAL = 0.3

# 호스트별 고정 헤더(예: SEC는 연락처가 든 User-Agent를 요구). 설정에서 채운다.
HOST_HEADERS: Dict[str, Dict[str, str]] = {}

_last_request: Dict[str, float] = {}
_lock = threading.Lock()


class RunDeadline(BaseException):
    """실행 전체의 최종 시한(SIGALRM). `except Exception` 에 삼켜지지 않도록 BaseException 이다."""


# 실행 예산: 이 시각(time.monotonic 기준)을 넘기면 새 요청을 시작하지 않는다. None 이면 제한 없음.
_budget_until: Optional[float] = None
# 같은 호스트로의 연속 네트워크 실패 수. 3번 연속이면 이번 실행에서는 그 호스트를 건너뛴다.
_host_failures: Dict[str, int] = {}
HOST_FAILURE_LIMIT = 3


def set_budget(seconds: Optional[float]) -> None:
    global _budget_until
    _budget_until = None if seconds is None else time.monotonic() + float(seconds)
    _host_failures.clear()


def budget_left() -> float:
    return float("inf") if _budget_until is None else _budget_until - time.monotonic()


class FetchError(Exception):
    def __init__(self, url: str, status: Optional[int], message: str):
        super().__init__("%s -> %s %s" % (url, status, message))
        self.url = url
        self.status = status
        self.message = message


class Response:
    def __init__(self, url: str, status: int, headers: Dict[str, str], body: bytes):
        self.url = url
        self.status = status
        self.headers = headers
        self.body = body

    def text(self, encoding: Optional[str] = None) -> str:
        enc = encoding or _charset(self.headers.get("content-type", "")) or "utf-8"
        try:
            return self.body.decode(enc)
        except (UnicodeDecodeError, LookupError):
            for alt in ("utf-8", "euc-kr", "cp949", "latin-1"):
                try:
                    return self.body.decode(alt)
                except UnicodeDecodeError:
                    continue
            return self.body.decode("utf-8", "replace")

    def json(self) -> Any:
        return json.loads(self.text())


def _charset(content_type: str) -> Optional[str]:
    for part in content_type.split(";"):
        part = part.strip().lower()
        if part.startswith("charset="):
            return part.split("=", 1)[1].strip("\"' ")
    return None


def _throttle(host: str) -> None:
    interval = HOST_MIN_INTERVAL.get(host, DEFAULT_MIN_INTERVAL)
    with _lock:
        now = time.monotonic()
        wait = _last_request.get(host, 0.0) + interval - now
        if wait > 0:
            time.sleep(wait)
        _last_request[host] = time.monotonic()


def fetch(
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    data: Optional[bytes] = None,
    method: Optional[str] = None,
    timeout: float = 20.0,
    retries: int = 2,
    ok_statuses: tuple = (200,),
) -> Response:
    """URL을 가져온다. 429/5xx/네트워크 오류는 지수 백오프로 재시도한다."""
    host = urllib.parse.urlsplit(url).netloc.lower()
    hdrs = {
        "User-Agent": DEFAULT_UA,
        "Accept": "*/*",
        "Accept-Encoding": "gzip, deflate",
        "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
    }
    hdrs.update(HOST_HEADERS.get(host, {}))
    if headers:
        hdrs.update(headers)

    last_err: Optional[FetchError] = None
    if _host_failures.get(host, 0) >= HOST_FAILURE_LIMIT:
        raise FetchError(url, None, "host skipped after %d consecutive network failures" % HOST_FAILURE_LIMIT)
    for attempt in range(retries + 1):
        left = budget_left()
        if left <= 1.0:
            raise last_err or FetchError(url, None, "run time budget exhausted")
        timeout = min(timeout, max(2.0, left))
        _throttle(host)
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read()
                status = resp.status
                rh = {k.lower(): v for k, v in resp.headers.items()}
                final_url = resp.geturl()
        except urllib.error.HTTPError as e:
            status = e.code
            try:
                body = e.read()
            except Exception:
                body = b""
            rh = {k.lower(): v for k, v in (e.headers.items() if e.headers else [])}
            final_url = url
        except (urllib.error.URLError, socket.timeout, ConnectionError, OSError, http.client.HTTPException) as e:
            last_err = FetchError(url, None, repr(e))
            _host_failures[host] = _host_failures.get(host, 0) + 1
            if attempt < retries and _host_failures[host] < HOST_FAILURE_LIMIT and budget_left() > 5.0:
                time.sleep(1.5 * (2 ** attempt))
                continue
            raise last_err

        _host_failures[host] = 0
        enc = rh.get("content-encoding", "").lower()
        try:
            if enc == "gzip":
                body = gzip.decompress(body)
            elif enc == "deflate":
                try:
                    body = zlib.decompress(body)
                except zlib.error:
                    body = zlib.decompress(body, -zlib.MAX_WBITS)
        except (OSError, zlib.error):
            pass

        if status in ok_statuses:
            return Response(final_url, status, rh, body)
        last_err = FetchError(url, status, body[:200].decode("utf-8", "replace"))
        if status in (429, 500, 502, 503, 504) and attempt < retries and budget_left() > 5.0:
            retry_after = rh.get("retry-after", "")
            delay = float(retry_after) if retry_after.isdigit() else 2.0 * (2 ** attempt)
            time.sleep(min(delay, 20.0))
            continue
        raise last_err
    raise last_err  # pragma: no cover


def get_text(url: str, **kw: Any) -> str:
    encoding = kw.pop("encoding", None)
    return fetch(url, **kw).text(encoding)


def get_json(url: str, **kw: Any) -> Any:
    return fetch(url, **kw).json()


def post_form(url: str, fields: Dict[str, str], **kw: Any) -> Response:
    data = urllib.parse.urlencode(fields).encode("utf-8")
    headers = dict(kw.pop("headers", {}) or {})
    headers.setdefault("Content-Type", "application/x-www-form-urlencoded;charset=utf-8")
    return fetch(url, data=data, headers=headers, method="POST", **kw)
