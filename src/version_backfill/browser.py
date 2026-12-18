"""Zero-dependency browser helper for sites behind an interactive challenge.

Launches an installed Chromium-based browser with a throwaway profile and the
DevTools protocol enabled, lets the user pass the challenge in the visible
window, then reads the resulting cookies and User-Agent over the local
DevTools connection.  The profile is removed and the browser is closed when
the session ends; nothing is read from or written to the user's normal
browser profile.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Mapping


class BrowserSessionError(Exception):
    """The browser could not be started, closed, or timed out."""


@dataclass(frozen=True)
class BrowserSession:
    cookie: str
    user_agent: str


_LINUX_BROWSERS = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "microsoft-edge",
    "brave-browser",
)


def _windows_candidates() -> list[str]:
    roots = [
        os.environ.get("ProgramFiles", r"C:\Program Files"),
        os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        os.environ.get("LocalAppData", ""),
    ]
    relative = [
        ("Google", "Chrome", "Application", "chrome.exe"),
        ("Microsoft", "Edge", "Application", "msedge.exe"),
        ("BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
    ]
    paths: list[str] = []
    for root in roots:
        if not root:
            continue
        for parts in relative:
            paths.append(os.path.join(root, *parts))
    return paths


def _mac_candidates() -> list[str]:
    return [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
    ]


def find_browser() -> str:
    """Find a Chromium-based browser, or raise BrowserSessionError."""
    override = (os.environ.get("CURSEFORGE_BROWSER") or "").strip()
    if override:
        if os.path.isfile(override):
            return override
        found = shutil.which(override)
        if found:
            return found
        raise BrowserSessionError(
            f"CURSEFORGE_BROWSER points to a missing browser: {override}"
        )

    candidates = list(_LINUX_BROWSERS)
    if os.name == "nt":
        candidates = _windows_candidates() + candidates
    elif os.name == "posix" and os.uname().sysname == "Darwin":
        candidates = _mac_candidates() + candidates

    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
        found = shutil.which(candidate)
        if found:
            return found
    raise BrowserSessionError(
        "no Chromium-based browser found (Chrome, Edge, Brave or Chromium); "
        "set CURSEFORGE_BROWSER to its executable"
    )


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _page_target(port: int, url: str) -> dict[str, Any] | None:
    """Return the DevTools target for our page once Chrome has created it."""
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/json/list", timeout=2
        ) as response:
            targets = json.load(response)
    except (OSError, ValueError):
        return None
    wanted = url.rstrip("/")
    for target in targets:
        if target.get("type") != "page" or not target.get("webSocketDebuggerUrl"):
            continue
        current = str(target.get("url") or "")
        if current == url or current.startswith(wanted):
            return target
    return None


def cookie_header(
    cookies: list[Mapping[str, Any]], host: str, request_path: str = "/"
) -> str:
    """Build a Cookie header from DevTools cookies applicable to host/path."""
    wanted = host.lower()
    pairs: list[str] = []
    for cookie in cookies:
        domain = str(cookie.get("domain") or "").lstrip(".").lower()
        if not domain:
            continue
        if not (wanted == domain or wanted.endswith("." + domain)):
            continue
        path = str(cookie.get("path") or "/")
        if not request_path.startswith(path):
            continue
        name = cookie.get("name")
        value = cookie.get("value")
        if not name or value is None:
            continue
        pairs.append(f"{name}={value}")
    return "; ".join(pairs)


class _WebSocket:
    """The tiny RFC 6455 client the DevTools protocol needs."""

    def __init__(self, url: str, timeout: float = 10.0) -> None:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "ws" or not parsed.hostname:
            raise BrowserSessionError(f"not a ws:// URL: {url}")
        self._sock = socket.create_connection(
            (parsed.hostname, parsed.port or 80), timeout=timeout
        )
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {parsed.hostname}:{parsed.port or 80}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(handshake.encode("ascii"))
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise BrowserSessionError("DevTools closed the connection")
            data += chunk
        head, self._buffer = data.split(b"\r\n\r\n", 1)
        status = head.split(b"\r\n", 1)[0]
        if b" 101 " not in status:
            self.close()
            raise BrowserSessionError(
                f"DevTools WebSocket handshake failed: {status[:100]!r}"
            )

    def _recv_exact(self, size: int) -> bytes:
        result = b""
        if self._buffer:
            take = self._buffer[:size]
            self._buffer = self._buffer[len(take) :]
            result += take
            size -= len(take)
        while size > 0:
            chunk = self._sock.recv(size)
            if not chunk:
                raise BrowserSessionError("DevTools closed the connection")
            result += chunk
            size -= len(chunk)
        return result

    def _send_frame(self, payload: bytes, opcode: int = 1) -> None:
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | opcode])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header += struct.pack("!H", length)
        else:
            header.append(0x80 | 127)
            header += struct.pack("!Q", length)
        header += mask
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _read_frame(self) -> tuple[bool, int, bytes]:
        first, second = self._recv_exact(2)
        final = bool(first & 0x80)
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._recv_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._recv_exact(8))[0]
        mask = self._recv_exact(4) if masked else None
        payload = self._recv_exact(length)
        if mask:
            payload = bytes(
                byte ^ mask[index % 4] for index, byte in enumerate(payload)
            )
        return final, opcode, payload

    def send_json(self, value: Mapping[str, Any]) -> None:
        self._send_frame(json.dumps(value).encode("utf-8"))

    def recv_json(self, want_id: int) -> dict[str, Any]:
        fragments = b""
        while True:
            final, opcode, payload = self._read_frame()
            if opcode == 0x8:
                raise BrowserSessionError("DevTools closed the connection")
            if opcode == 0x9:
                self._send_frame(payload, opcode=0xA)
                continue
            if opcode == 0xA:
                continue
            if opcode not in (0x0, 0x1, 0x2):
                continue
            fragments += payload
            if not final:
                continue
            message = json.loads(fragments.decode("utf-8"))
            fragments = b""
            if message.get("id") == want_id:
                return message

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


class _CDP:
    """The few DevTools commands needed to read cookies and the User-Agent."""

    def __init__(self, ws_url: str, timeout: float = 10.0) -> None:
        self._ws = _WebSocket(ws_url, timeout=timeout)
        self._next_id = 0

    def call(self, method: str, **params) -> dict[str, Any]:
        self._next_id += 1
        self._ws.send_json(
            {"id": self._next_id, "method": method, "params": params}
        )
        response = self._ws.recv_json(self._next_id)
        if "error" in response:
            raise BrowserSessionError(
                f"DevTools {method} failed: {response['error']}"
            )
        return response.get("result") or {}

    def cookies(self) -> list[dict[str, Any]]:
        return list(self.call("Network.getAllCookies").get("cookies") or [])

    def user_agent(self) -> str:
        result = self.call(
            "Runtime.evaluate",
            expression="navigator.userAgent",
            returnByValue=True,
        )
        value = (result.get("result") or {}).get("value")
        return str(value or "")

    def close(self) -> None:
        self._ws.close()


def _browser_command(
    executable: str, profile: str, port: int, url: str
) -> list[str]:
    return [
        executable,
        f"--user-data-dir={profile}",
        f"--remote-debugging-port={port}",
        "--no-first-run",
        "--no-default-browser-check",
        "--new-window",
        url,
    ]


def _shutdown(proc: subprocess.Popen, profile: str) -> None:
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
    except OSError:
        pass
    shutil.rmtree(profile, ignore_errors=True)


def open_challenge_session(
    url: str,
    validate: Callable[[str, str], bool],
    *,
    timeout: float = 180.0,
    poll_interval: float = 2.0,
    browser: str | None = None,
    on_waiting: Callable[[], None] | None = None,
) -> BrowserSession:
    """Open the challenge page and wait until ``validate(cookie, ua)`` passes.

    The browser window stays visible so the user can finish an interactive
    check.  It is closed and its throwaway profile removed on every exit path.
    """
    executable = browser or find_browser()
    profile = tempfile.mkdtemp(prefix="version-backfill-browser-")
    port = _free_port()
    try:
        proc = subprocess.Popen(
            _browser_command(executable, profile, port, url),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        started = time.monotonic()
        deadline = started + timeout
        target = None
        while time.monotonic() < min(deadline, started + 30.0):
            if proc.poll() is not None:
                raise BrowserSessionError(
                    "the browser exited before its DevTools port became ready"
                )
            target = _page_target(port, url)
            if target:
                break
            time.sleep(0.5)
        if target is None:
            raise BrowserSessionError(
                "the browser did not expose its DevTools page in time"
            )
        if on_waiting is not None:
            on_waiting()

        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname or ""
        request_path = parsed.path or "/"
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise BrowserSessionError(
                    "the browser window was closed before the check was passed"
                )
            cdp = None
            try:
                cdp = _CDP(target["webSocketDebuggerUrl"])
                cookies = cdp.cookies()
                user_agent = cdp.user_agent()
            except (OSError, ValueError, BrowserSessionError):
                cookies = []
                user_agent = ""
            finally:
                if cdp is not None:
                    cdp.close()
            cookie = cookie_header(cookies, host, request_path)
            if cookie and user_agent and validate(cookie, user_agent):
                return BrowserSession(cookie=cookie, user_agent=user_agent)
            time.sleep(poll_interval)
        raise BrowserSessionError(
            f"timed out after {timeout:g}s waiting for the browser check"
        )
    finally:
        if "proc" in locals():
            _shutdown(proc, profile)
        else:
            shutil.rmtree(profile, ignore_errors=True)
