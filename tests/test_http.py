"""HTTP 层里可以离线测试的部分：限流重试的等待时间与 UA。"""

from __future__ import annotations

import email.message
import unittest
import urllib.error

from version_backfill._version import __version__
from version_backfill.http import USER_AGENT, ApiError, _retry_delay


def _http_error(headers: dict[str, str] | None = None, code: int = 429) -> urllib.error.HTTPError:
    message = email.message.Message()
    for name, value in (headers or {}).items():
        message[name] = value
    return urllib.error.HTTPError("https://example.test", code, "boom", message, None)


class RetryDelayTests(unittest.TestCase):
    def test_retry_after_seconds(self) -> None:
        self.assertEqual(_retry_delay(_http_error({"Retry-After": "3"}), 0), 3.5)

    def test_x_ratelimit_reset_is_used(self) -> None:
        self.assertEqual(_retry_delay(_http_error({"X-Ratelimit-Reset": "7"}), 0), 7.5)

    def test_non_numeric_header_falls_back_to_backoff(self) -> None:
        # Retry-After 允许是 HTTP 日期，必须退回指数退避而不是崩掉。
        delay = _retry_delay(_http_error({"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}), 1)
        self.assertEqual(delay, 4.5)

    def test_missing_headers_use_exponential_backoff(self) -> None:
        self.assertEqual(_retry_delay(_http_error(), 0), 2.5)
        self.assertEqual(_retry_delay(_http_error(), 2), 6.5)

    def test_lower_bound(self) -> None:
        self.assertEqual(_retry_delay(_http_error({"Retry-After": "0"}), 0), 1.0)

    def test_upper_bound(self) -> None:
        self.assertEqual(_retry_delay(_http_error({"Retry-After": "300"}), 0), 60.0)


class ApiErrorTests(unittest.TestCase):
    def test_message_includes_the_body(self) -> None:
        self.assertEqual(str(ApiError(403, "forbidden")), "HTTP 403: forbidden")

    def test_empty_body_does_not_leave_a_dangling_colon(self) -> None:
        self.assertEqual(str(ApiError(404, "")), "HTTP 404")
        self.assertEqual(str(ApiError(500, "   \n")), "HTTP 500")

    def test_body_is_truncated(self) -> None:
        message = str(ApiError(400, "x" * 500))
        self.assertLess(len(message), 250)


class UserAgentTests(unittest.TestCase):
    def test_identifies_this_project(self) -> None:
        self.assertIn("version-backfill", USER_AGENT)
        self.assertIn(__version__, USER_AGENT)


if __name__ == "__main__":
    unittest.main()
