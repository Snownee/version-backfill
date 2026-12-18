"""HTTP 层里可以离线测试的部分：限流重试的等待时间与 UA。"""

from __future__ import annotations

import email.message
import io
import unittest
import urllib.error
from unittest import mock

from version_backfill._version import __version__
from version_backfill.http import (
    USER_AGENT,
    ApiError,
    _challenge_delay,
    _retry_delay,
    is_challenge_response,
    post_multipart,
    request_json,
)


def _http_error(headers: dict[str, str] | None = None, code: int = 429) -> urllib.error.HTTPError:
    message = email.message.Message()
    for name, value in (headers or {}).items():
        message[name] = value
    return urllib.error.HTTPError("https://example.test", code, "boom", message, None)


def _challenge_error(
    code: int = 403,
    body: str = "<html><head><title>Just a moment...</title></head></html>",
    headers: dict[str, str] | None = None,
) -> urllib.error.HTTPError:
    message = email.message.Message()
    message["cf-mitigated"] = "challenge"
    for name, value in (headers or {}).items():
        message[name] = value
    return urllib.error.HTTPError(
        "https://example.test", code, "forbidden", message, io.BytesIO(body.encode("utf-8"))
    )


class _Response:
    def __init__(self, payload: bytes = b'{"ok": true}') -> None:
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        return False

    def read(self) -> bytes:
        return self._payload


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


class ChallengeRetryTests(unittest.TestCase):
    def test_detects_header_and_page_markers(self) -> None:
        self.assertTrue(
            is_challenge_response(403, {"cf-mitigated": "challenge"}, "")
        )
        self.assertTrue(
            is_challenge_response(403, None, "<title>Just a moment...</title>")
        )
        self.assertTrue(is_challenge_response(503, None, "cf_chl_opt"))
        self.assertFalse(is_challenge_response(403, None, "forbidden"))
        self.assertFalse(is_challenge_response(404, {"cf-mitigated": "challenge"}, ""))

    def test_delay_grows_and_is_capped(self) -> None:
        with mock.patch("version_backfill.http.random.uniform", return_value=0.0):
            self.assertEqual(_challenge_delay(0), 1.5)
            self.assertEqual(_challenge_delay(1), 3.0)
            self.assertEqual(_challenge_delay(2), 6.0)
            self.assertEqual(_challenge_delay(10), 20.0)

    def test_request_json_retries_challenge_then_succeeds(self) -> None:
        calls = []

        def fake_urlopen(request, timeout=0):
            calls.append(request)
            if len(calls) == 1:
                raise _challenge_error()
            return _Response()

        with mock.patch(
            "version_backfill.http.urllib.request.urlopen", side_effect=fake_urlopen
        ), mock.patch("version_backfill.http.time.sleep") as sleeper:
            result = request_json("GET", "https://example.test/api")
        self.assertEqual(result, {"ok": True})
        self.assertEqual(len(calls), 2)
        self.assertEqual(sleeper.call_count, 1)

    def test_request_json_does_not_retry_plain_403(self) -> None:
        plain = urllib.error.HTTPError(
            "https://example.test",
            403,
            "forbidden",
            email.message.Message(),
            io.BytesIO(b"forbidden"),
        )
        with mock.patch(
            "version_backfill.http.urllib.request.urlopen", side_effect=plain
        ) as patched, mock.patch("version_backfill.http.time.sleep") as sleeper:
            with self.assertRaises(ApiError) as caught:
                request_json("GET", "https://example.test/api")
        self.assertFalse(caught.exception.challenge)
        self.assertEqual(patched.call_count, 1)
        sleeper.assert_not_called()

    def test_request_json_marks_error_when_challenges_are_exhausted(self) -> None:
        def always_challenge(*args, **kwargs):
            raise _challenge_error()

        with mock.patch(
            "version_backfill.http.urllib.request.urlopen",
            side_effect=always_challenge,
        ) as patched, mock.patch("version_backfill.http.time.sleep") as sleeper:
            with self.assertRaises(ApiError) as caught:
                request_json(
                    "GET", "https://example.test/api", challenge_retries=2
                )
        self.assertTrue(caught.exception.challenge)
        self.assertEqual(patched.call_count, 3)
        self.assertEqual(sleeper.call_count, 2)

    def test_post_multipart_retries_challenge_then_succeeds(self) -> None:
        calls = []

        def fake_urlopen(request, timeout=0):
            calls.append(request)
            if len(calls) == 1:
                raise _challenge_error()
            return _Response(b'{"id": 1}')

        with mock.patch(
            "version_backfill.http.urllib.request.urlopen", side_effect=fake_urlopen
        ), mock.patch("version_backfill.http.time.sleep") as sleeper:
            result = post_multipart(
                "https://example.test/update", "metadata", {"fileID": 1}
            )
        self.assertEqual(result, {"id": 1})
        self.assertEqual(len(calls), 2)
        self.assertEqual(sleeper.call_count, 1)

    def test_post_multipart_does_not_retry_server_error(self) -> None:
        failed = urllib.error.HTTPError(
            "https://example.test",
            500,
            "boom",
            email.message.Message(),
            io.BytesIO(b"boom"),
        )
        with mock.patch(
            "version_backfill.http.urllib.request.urlopen", side_effect=failed
        ) as patched, mock.patch("version_backfill.http.time.sleep") as sleeper:
            with self.assertRaises(ApiError) as caught:
                post_multipart(
                    "https://example.test/update", "metadata", {"fileID": 1}
                )
        self.assertFalse(caught.exception.challenge)
        self.assertEqual(patched.call_count, 1)
        sleeper.assert_not_called()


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
