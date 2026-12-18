"""Browser-session helper: discovery, cookie headers, DevTools transport and orchestration."""

from __future__ import annotations

import json
import os
import socket
import struct
import tempfile
import threading
import unittest
from unittest import mock

from version_backfill.browser import (
    BrowserSessionError,
    _CDP,
    _page_target,
    cookie_header,
    find_browser,
    open_challenge_session,
)


def _recv_exact(conn: socket.socket, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = conn.recv(size - len(data))
        if not chunk:
            raise ConnectionError("closed")
        data += chunk
    return data


class CookieHeaderTests(unittest.TestCase):
    def test_filters_domain_and_path_and_joins_pairs(self) -> None:
        cookies = [
            {"name": "cf_clearance", "value": "abc", "domain": ".curseforge.com", "path": "/"},
            {"name": "hostonly", "value": "1", "domain": "minecraft.curseforge.com", "path": "/api"},
            {"name": "other", "value": "x", "domain": ".example.com", "path": "/"},
            {"name": "wrongpath", "value": "y", "domain": ".curseforge.com", "path": "/settings"},
        ]
        header = cookie_header(
            cookies, "minecraft.curseforge.com", "/api/game/versions"
        )
        self.assertEqual(header, "cf_clearance=abc; hostonly=1")

    def test_empty_when_nothing_matches(self) -> None:
        self.assertEqual(
            cookie_header([], "minecraft.curseforge.com", "/api/game/versions"), ""
        )


class FindBrowserTests(unittest.TestCase):
    def test_explicit_override_is_used(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "browser.exe")
            with open(path, "wb") as handle:
                handle.write(b"")
            with mock.patch.dict(
                os.environ, {"CURSEFORGE_BROWSER": path}, clear=False
            ):
                self.assertEqual(find_browser(), path)

    def test_missing_override_is_reported(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"CURSEFORGE_BROWSER": os.path.join("nope", "browser.exe")},
            clear=False,
        ):
            with self.assertRaises(BrowserSessionError):
                find_browser()


class WebSocketTransportTests(unittest.TestCase):
    def test_cdp_cookie_and_user_agent_round_trip(self) -> None:
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]
        errors: list[BaseException] = []
        received: list[dict] = []

        def serve() -> None:
            try:
                conn, _ = server.accept()
                with conn:
                    request = b""
                    while b"\r\n\r\n" not in request:
                        request += conn.recv(4096)
                    conn.sendall(
                        b"HTTP/1.1 101 Switching Protocols\r\n"
                        b"Upgrade: websocket\r\nConnection: Upgrade\r\n"
                        b"Sec-WebSocket-Accept: dummy\r\n\r\n"
                    )
                    for _ in range(2):
                        first, second = _recv_exact(conn, 2)
                        self.assertTrue(second & 0x80)  # client frames must be masked
                        length = second & 0x7F
                        if length == 126:
                            length = struct.unpack("!H", _recv_exact(conn, 2))[0]
                        elif length == 127:
                            length = struct.unpack("!Q", _recv_exact(conn, 8))[0]
                        mask = _recv_exact(conn, 4)
                        payload = _recv_exact(conn, length)
                        unmasked = bytes(
                            byte ^ mask[index % 4]
                            for index, byte in enumerate(payload)
                        )
                        message = json.loads(unmasked.decode("utf-8"))
                        received.append(message)
                        if message["method"] == "Network.getAllCookies":
                            result = {
                                "cookies": [
                                    {
                                        "name": "cf_clearance",
                                        "value": "abc",
                                        "domain": ".curseforge.com",
                                        "path": "/",
                                    }
                                ]
                            }
                        else:
                            result = {"result": {"value": "Browser/1.0"}}
                        body = json.dumps(
                            {"id": message["id"], "result": result}
                        ).encode("utf-8")
                        conn.sendall(bytes([0x81, len(body)]) + body)
            except BaseException as exc:  # pragma: no cover - surfaced below
                errors.append(exc)
            finally:
                server.close()

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        cdp = _CDP(f"ws://127.0.0.1:{port}/devtools/page/test")
        try:
            cookies = cdp.cookies()
            user_agent = cdp.user_agent()
        finally:
            cdp.close()
        thread.join(timeout=5)
        self.assertFalse(errors, errors)
        self.assertEqual(cookies[0]["name"], "cf_clearance")
        self.assertEqual(user_agent, "Browser/1.0")
        self.assertEqual(
            [item["method"] for item in received],
            ["Network.getAllCookies", "Runtime.evaluate"],
        )


class _FakeProc:
    def __init__(self, poll_value=None) -> None:
        self.poll_value = poll_value
        self.terminated = False

    def poll(self):
        return self.poll_value

    def terminate(self) -> None:
        self.terminated = True
        self.poll_value = 0

    def wait(self, timeout=None):
        return 0

    def kill(self) -> None:
        self.poll_value = -1


class _FakeCDP:
    def __init__(self, ws_url: str, timeout: float = 10.0) -> None:
        self.ws_url = ws_url

    def cookies(self):
        return [
            {
                "name": "cf_clearance",
                "value": "abc",
                "domain": ".curseforge.com",
                "path": "/",
            }
        ]

    def user_agent(self) -> str:
        return "Browser/1.0"

    def close(self) -> None:
        pass


class OpenChallengeSessionTests(unittest.TestCase):
    def test_success_returns_cookie_and_closes_browser(self) -> None:
        proc = _FakeProc()
        profile_args: list[str] = []
        waiting: list[bool] = []

        def fake_popen(args, **kwargs):
            profile_args[:] = args
            return proc

        with mock.patch(
            "version_backfill.browser.subprocess.Popen", side_effect=fake_popen
        ), mock.patch(
            "version_backfill.browser._page_target",
            return_value={"webSocketDebuggerUrl": "ws://127.0.0.1:1/x"},
        ), mock.patch(
            "version_backfill.browser._CDP", _FakeCDP
        ), mock.patch(
            "version_backfill.browser.time.sleep"
        ):
            session = open_challenge_session(
                "https://minecraft.curseforge.com/api/game/versions",
                lambda cookie, ua: True,
                browser="fake-browser",
                on_waiting=lambda: waiting.append(True),
            )
        self.assertEqual(session.cookie, "cf_clearance=abc")
        self.assertEqual(session.user_agent, "Browser/1.0")
        self.assertTrue(waiting)
        self.assertTrue(proc.terminated)
        profile = next(
            arg.split("=", 1)[1]
            for arg in profile_args
            if arg.startswith("--user-data-dir=")
        )
        self.assertFalse(os.path.exists(profile))

    def test_closed_browser_is_reported(self) -> None:
        with mock.patch(
            "version_backfill.browser.subprocess.Popen",
            return_value=_FakeProc(poll_value=1),
        ), mock.patch("version_backfill.browser.time.sleep"):
            with self.assertRaises(BrowserSessionError):
                open_challenge_session(
                    "https://minecraft.curseforge.com/api/game/versions",
                    lambda cookie, ua: True,
                    browser="fake-browser",
                )


class PageTargetTests(unittest.TestCase):
    def test_only_a_matching_curseforge_page_is_used(self) -> None:
        payload = [
            {
                "type": "page",
                "url": "https://minecraft.curseforge.com/api/game/versions",
                "webSocketDebuggerUrl": "ws://x/page",
            }
        ]

        class _Response:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return json.dumps(payload).encode("utf-8")

        with mock.patch(
            "version_backfill.browser.urllib.request.urlopen",
            return_value=_Response(),
        ):
            target = _page_target(
                9333, "https://minecraft.curseforge.com/api/game/versions"
            )
        self.assertEqual(target["webSocketDebuggerUrl"], "ws://x/page")

