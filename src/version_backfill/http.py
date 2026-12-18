"""极简 HTTP 封装：JSON 请求、multipart 上传、限流重试。"""

from __future__ import annotations

import json
import random
import time
import urllib.error
import urllib.request
import uuid

from ._version import __version__
from .i18n import t

USER_AGENT = (
    f"version-backfill/{__version__} (+https://github.com/Snownee/version-backfill)"
)

#: Cloudflare 人机验证页的重试次数。挑战响应不代表请求已被接受，所以 GET 和
#: multipart 写请求都可以安全重试。
CHALLENGE_RETRIES = 5


class ApiError(Exception):
    def __init__(
        self, status: int, body: str, url: str = "", *, challenge: bool = False
    ) -> None:
        self.status = status
        self.body = body
        self.url = url
        #: 响应是不是 Cloudflare 的挑战页；调用方据此区分“令牌被拒”和“被风控”。
        self.challenge = challenge
        detail = (body or "").strip()[:200]
        message = f"HTTP {status}: {detail}" if detail else f"HTTP {status}"
        super().__init__(message)


def _header(headers, name: str) -> str:
    """大小写无关地取一个响应头；headers 可能是 Message 或普通 dict。"""
    if not headers:
        return ""
    value = headers.get(name)
    if value is None:
        lowered = name.lower()
        for key, item in headers.items():
            if str(key).lower() == lowered:
                value = item
                break
    return str(value or "")


def is_challenge_response(status: int, headers, body: str) -> bool:
    """是否是 Cloudflare 的挑战页，而不是真正的 403 权限错误。"""
    if status not in (403, 503):
        return False
    if "challenge" in _header(headers, "cf-mitigated").lower():
        return True
    text = (body or "")[:8192].lower()
    return (
        "just a moment" in text
        or "challenge-platform" in text
        or "cf_chl_opt" in text
        or "__cf_chl" in text
    )


def _challenge_delay(attempt: int) -> float:
    """挑战重试的指数退避加抖动：约 1.5s、3s、6s、12s、20s。"""
    return min(1.5 * (2 ** attempt), 20.0) + random.uniform(0.0, 0.75)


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
    challenge_retries: int = CHALLENGE_RETRIES,
):
    """发 JSON 请求并返回解析后的响应。

    429/5xx/网络错误按 ``retries`` 重试；Cloudflare 挑战按独立的
    ``challenge_retries`` 退避重试——它和 403 权限错误不是一回事。
    """
    data = None
    request_headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    request_headers.update(headers or {})
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request_headers["Content-Type"] = "application/json"

    if retries <= 0:
        raise ApiError(0, t("http.request_failed"), url)
    attempt = 0
    challenge_attempt = 0
    while True:
        request = urllib.request.Request(url, data=data, headers=request_headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
            return json.loads(raw.decode("utf-8")) if raw else None
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            challenge = is_challenge_response(exc.code, exc.headers, body)
            if challenge and challenge_attempt < challenge_retries:
                time.sleep(_challenge_delay(challenge_attempt))
                challenge_attempt += 1
                continue
            if challenge:
                raise ApiError(exc.code, body, url, challenge=True) from None
            if exc.code == 429 and attempt + 1 < retries:
                time.sleep(_retry_delay(exc, attempt))
                attempt += 1
                continue
            if exc.code >= 500 and attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))
                attempt += 1
                continue
            raise ApiError(exc.code, body, url) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            if attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))
                attempt += 1
                continue
            raise ApiError(0, t("http.network_error", error=exc), url) from None


def post_multipart(
    url: str,
    field: str,
    value: dict,
    *,
    headers: dict[str, str] | None = None,
    timeout: int = 90,
    challenge_retries: int = CHALLENGE_RETRIES,
):
    """发送单个 JSON 字段的 multipart/form-data 请求。

    写入操作不会在 5xx/网络错误后自动重试（请求可能已经被接受），但 Cloudflare
    挑战没有处理请求，因此可以安全重试。
    """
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
    challenge_attempt = 0
    while True:
        request = urllib.request.Request(
            url, data=body, headers=request_headers, method="POST"
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
            return json.loads(raw.decode("utf-8")) if raw else None
        except urllib.error.HTTPError as exc:
            error_body = exc.read().decode("utf-8", "replace")
            challenge = is_challenge_response(exc.code, exc.headers, error_body)
            if challenge and challenge_attempt < challenge_retries:
                time.sleep(_challenge_delay(challenge_attempt))
                challenge_attempt += 1
                continue
            raise ApiError(
                exc.code, error_body, url, challenge=challenge
            ) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            raise ApiError(
                0, t("http.network_error_unknown", error=exc), url
            ) from None
