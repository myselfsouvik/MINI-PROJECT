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

import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from typing import Callable

URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
INSTALL_HINT = "winget install --id Cloudflare.cloudflared"
# Seconds before asking again: first after a link that worked dropped, then after 1, 2, 3... refusals.
RETRY_WAITS = (5, 30, 60, 120, 300)
DNS_TIMEOUT = 900.0     # normally in DNS within seconds, but on a bad day Cloudflare took over 5 minutes
DNS_POLL = 2.0
# The only paths the internet can reach: the phone page and its video socket.
PUBLIC_PATHS = {"/phone", "/ws/phone"}


def in_public_dns(host: str) -> bool | None:
    """
    Whether the internet knows this address; None when that can't be checked.
    Asked over HTTPS so this laptop's own DNS doesn't remember an early "no such address".
    """
    req = urllib.request.Request(f"https://cloudflare-dns.com/dns-query?name={host}&type=A",
                                 headers={"accept": "application/dns-json", "user-agent": "DogWatch"})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return bool(json.load(resp).get("Answer"))
    except (OSError, ValueError):
        return None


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
        self.retrying = False       # True while a link may still appear by itself
        self.on_late_url: Callable[[str], None] | None = None   # link arrived after wait() gave up
        self._had_url = False
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._lock = threading.Lock()

    def start(self) -> "PublicTunnel":
        if not self.exe:
            self.error = f"cloudflared is not installed. Install it once with:  {INSTALL_HINT}"
            self._ready.set()
            return self
        self.retrying = True
        threading.Thread(target=self._run, name="cloudflared", daemon=True).start()
        return self

    def _run(self) -> None:
        """Keep a link up: when Cloudflare refuses or the link drops, wait and ask again."""
        failures = 0
        while not self._stop.is_set():
            self._had_url = False
            if not self._launch():
                return
            self._read_output()
            failures = 0 if self._had_url else failures + 1
            # Waits grow, so a "too many requests" answer isn't made worse by asking again quickly.
            self._stop.wait(RETRY_WAITS[min(failures, len(RETRY_WAITS) - 1)])

    def _launch(self) -> bool:
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        with self._lock:    # stop() must not miss a cloudflared that is just being started
            if self._stop.is_set():
                return False
            try:
                self.proc = subprocess.Popen(
                    [self.exe, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{self.port}"],
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                    text=True, encoding="utf-8", errors="replace", creationflags=flags)
            except OSError as e:
                self.error = f"Could not start cloudflared: {e}"
                self.retrying = False
                self._ready.set()
                return False
        return True

    def _read_output(self) -> None:
        assert self.proc and self.proc.stdout
        tail: list[str] = []
        offered = False
        for line in self.proc.stdout:
            tail = (tail + [line.strip()])[-5:]
            if self.url is None:
                m = URL_RE.search(line)
                if m and not offered:
                    offered = True
                    threading.Thread(target=self._publish_when_live, args=(m.group(0), self.proc),
                                     name="tunnel-dns", daemon=True).start()
        # cloudflared stopped: the link no longer works.
        self.proc.ended = True
        self.url = None
        text = " | ".join(t for t in tail if t)
        if self._had_url:
            self.error = "The public link stopped. Getting a new one; scan the new QR code when it appears."
        elif getattr(self.proc, "dead_link", False):
            self.error = "Cloudflare gave a link that doesn't work. DogWatch is asking for another one."
        elif "429" in text:
            self.error = ("Cloudflare's free link service is refusing new links right now (too many requests). "
                          "DogWatch keeps trying by itself; the link appears here when it's ready.")
        else:
            self.error = "Could not get a public link yet, trying again. " + text[-300:]
        self._ready.set()

    def _publish_when_live(self, url: str, proc) -> None:
        """
        Show the link only once phones can open it. Cloudflare sometimes hands out an
        address that never gets into DNS; that one is dropped and another is requested.
        """
        host = url.removeprefix("https://")
        deadline = time.monotonic() + DNS_TIMEOUT
        unknown = 0
        self.error = ("Cloudflare made a link, but it isn't live on the internet yet. This takes a few seconds, "
                      "sometimes several minutes. The QR code appears here when it works.")
        while not self._stop.is_set() and not getattr(proc, "ended", False):
            found = in_public_dns(host)
            unknown = unknown + 1 if found is None else 0
            if found or unknown >= 3:   # DNS service blocked on this network: can't tell, so trust cloudflared
                self.url, self.error, self._had_url = url, None, True
                late = self._ready.is_set()
                self._ready.set()
                if late and self.on_late_url:
                    self.on_late_url(url)
                return
            if time.monotonic() > deadline:
                proc.dead_link = True
                proc.terminate()        # _run asks for a new one
                return
            self._stop.wait(DNS_POLL)

    def wait(self, timeout: float = 12.0) -> str | None:
        """Wait for the address (Cloudflare usually answers within a few seconds)."""
        if not self._ready.wait(timeout) and not self.error:
            self.error = "Still setting up the link. It appears on the Cameras page when it's ready."
        return self.url

    def stop(self) -> None:
        self._stop.set()
        self.retrying = False
        with self._lock:
            pass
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
