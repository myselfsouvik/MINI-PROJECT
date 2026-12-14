"""
A public https:// link for phones, so a phone on any network (mobile data,
another Wi-Fi) can be a camera without installing anything.

It uses a free Cloudflare "quick tunnel": the ``cloudflared`` program connects
out from this laptop to Cloudflare and gets an address like
https://some-words.trycloudflare.com. Nothing is opened on the router or the
Windows firewall, it works on college Wi-Fi, and the address has a real
certificate, so the phone shows no security warning. No Cloudflare account is
needed. The address changes every time the server starts.

Only the phone camera page goes through the tunnel (see ``PhoneOnlyGateway``):
the dashboard, the API and the photos are not reachable from the internet, and
the phone still needs the access token from the QR code.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
INSTALL_HINT = "winget install --id Cloudflare.cloudflared"
# The only paths the internet can reach: the phone page and its video socket.
PUBLIC_PATHS = {"/phone", "/ws/phone"}


def find_cloudflared() -> str | None:
    """Path of the cloudflared program, or None when it isn't installed."""
    exe = shutil.which("cloudflared")
    if exe:
        return exe
    candidates = [Path(r"C:\Program Files (x86)\cloudflared\cloudflared.exe"),
                  Path(r"C:\Program Files\cloudflared\cloudflared.exe")]
    local = os.environ.get("LOCALAPPDATA")
    if local:   # winget's shortcut folder, not on the PATH of windows opened before the install
        candidates.append(Path(local) / "Microsoft" / "WinGet" / "Links" / "cloudflared.exe")
    return next((str(p) for p in candidates if p.is_file()), None)


class PublicTunnel:
    """Runs ``cloudflared tunnel --url http://127.0.0.1:<port>`` and remembers the address it gets."""

    def __init__(self, port: int, exe: str | None = None):
        self.port = port
        self.exe = exe or find_cloudflared()
        self.url: str | None = None
        self.error: str | None = None
        self.proc: subprocess.Popen | None = None
        self._ready = threading.Event()

    def start(self) -> "PublicTunnel":
        if not self.exe:
            self.error = f"cloudflared is not installed. Install it once with:  {INSTALL_HINT}"
            self._ready.set()
            return self
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        try:
            self.proc = subprocess.Popen(
                [self.exe, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{self.port}"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace", creationflags=flags)
        except OSError as e:
            self.error = f"Could not start cloudflared: {e}"
            self._ready.set()
            return self
        threading.Thread(target=self._read_output, name="cloudflared", daemon=True).start()
        return self

    def _read_output(self) -> None:
        assert self.proc and self.proc.stdout
        tail: list[str] = []
        for line in self.proc.stdout:
            tail = (tail + [line.strip()])[-5:]
            if self.url is None:
                m = URL_RE.search(line)
                if m:
                    self.url = m.group(0)
                    self._ready.set()
        # cloudflared stopped: the link no longer works.
        self.url = None
        self.error = "The public link stopped (cloudflared exited). Restart DogWatch to get a new one."
        if not self._ready.is_set():
            self.error = "cloudflared could not create a public link. " + " | ".join(t for t in tail if t)[-300:]
        self._ready.set()

    def wait(self, timeout: float = 20.0) -> str | None:
        """Wait for the address (Cloudflare usually answers within a few seconds)."""
        if not self._ready.wait(timeout) and not self.error:
            self.error = "No answer from Cloudflare yet. Is the laptop online? The link appears on the Cameras page when it's ready."
        return self.url

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()


class PhoneOnlyGateway:
    """
    ASGI wrapper for the server that the tunnel talks to.

    cloudflared connects from 127.0.0.1, which the app would otherwise trust as
    "this laptop" and let in without a token. This wrapper gives every request
    the phone's real address (Cloudflare's ``Cf-Connecting-Ip`` header), so the
    token is checked, and answers 404 for everything except the phone page.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        if scope["path"] not in PUBLIC_PATHS:
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            await send({"type": "http.response.start", "status": 404,
                        "headers": [(b"content-type", b"text/plain")]})
            await send({"type": "http.response.body", "body": b"Not found"})
            return
        headers = dict(scope.get("headers") or [])
        ip = headers.get(b"cf-connecting-ip", b"").decode("latin-1").strip()
        if not ip or ip in ("127.0.0.1", "::1", "localhost"):
            ip = "internet"
        await self.app(dict(scope, client=(ip, 0)), receive, send)
