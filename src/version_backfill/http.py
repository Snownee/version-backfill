"""极简 HTTP 封装：JSON 请求、multipart 上传、限流重试。"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
import uuid

from ._version import __version__
from .i18n import t

USER_AGENT = (
    f"version-backfill/{__version__} (+https://github.com/Snownee/version-backfill)"
)


class ApiError(Exception):
    def __init__(self, status: int, body: str, url: str = "") -> None:
        self.status = status
        self.body = body
        self.url = url
        detail = (body or "").strip()[:200]
        message = f"HTTP {status}: {detail}" if detail else f"HTTP {status}"
        super().__init__(message)


def _retry_delay(exc: urllib.error.HTTPError, attempt: int) -> float:
    raw = None
    if exc.headers:
        raw = exc.headers.get("Retry-After") or exc.headers.get("X-Ratelimit-Reset")
    try:
        seconds = float(raw) if raw else 2.0 * (attempt + 1)
    except ValueError:
        seconds = 2.0 * (attempt + 1)
    return max(1.0, min(seconds + 0.5, 60.0))


def request_json(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    payload: dict | None = None,
    timeout: int = 40,
    retries: int = 3,
):
    """发 JSON 请求并返回解析后的响应；429/5xx/网络错误会重试。"""
    data = None
    request_headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    request_headers.update(headers or {})
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request_headers["Content-Type"] = "application/json"

    for attempt in range(retries):
        request = urllib.request.Request(url, data=data, headers=request_headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
            return json.loads(raw.decode("utf-8")) if raw else None
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            if exc.code == 429 and attempt + 1 < retries:
                time.sleep(_retry_delay(exc, attempt))
                continue
            if exc.code >= 500 and attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise ApiError(exc.code, body, url) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            if attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise ApiError(0, t("http.network_error", error=exc), url) from None

    raise ApiError(0, t("http.request_failed"), url)


def post_multipart(
    url: str,
    field: str,
    value: dict,
    *,
    headers: dict[str, str] | None = None,
    timeout: int = 90,
):
    """发送单个 JSON 字段的 multipart/form-data 请求（写入操作不自动重试）。"""
    boundary = "----version-backfill" + uuid.uuid4().hex
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field}"\r\n'
        "Content-Type: application/json\r\n\r\n"
        f"{json.dumps(value, ensure_ascii=False, separators=(',', ':'))}\r\n"
        f"--{boundary}--\r\n"
    ).encode("utf-8")
    request_headers = {
        "User-Agent": USER_AGENT,
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Accept": "application/json",
    }
    request_headers.update(headers or {})
    request = urllib.request.Request(url, data=body, headers=request_headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
        return json.loads(raw.decode("utf-8")) if raw else None
    except urllib.error.HTTPError as exc:
        raise ApiError(exc.code, exc.read().decode("utf-8", "replace"), url) from None
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        raise ApiError(0, t("http.network_error_unknown", error=exc), url) from None
