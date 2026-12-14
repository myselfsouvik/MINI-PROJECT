"""
Tests for the public phone link (server started with --public).

cloudflared itself isn't run: its output is fed in by hand, and the gateway
the tunnel talks to is tested directly with the test client.
"""

from __future__ import annotations

import io

import pytest
from fastapi.testclient import TestClient

from backend import tunnel as tunnel_mod
from backend.tunnel import PhoneOnlyGateway, PublicTunnel
from tests.test_phone import LOCAL, TOKEN, make_app

CF_OUTPUT = """2026-12-14T10:00:00Z INF Requesting new quick Tunnel on trycloudflare.com...
2026-12-14T10:00:01Z INF +--------------------------------------------------------------------------------------------+
2026-12-14T10:00:01Z INF |  Your quick Tunnel has been created! Visit it at (it may take some time to be reachable):  |
2026-12-14T10:00:01Z INF |  https://quiet-dogs-watch-street.trycloudflare.com                                         |
2026-12-14T10:00:01Z INF +--------------------------------------------------------------------------------------------+
"""


class FakeProc:
    def __init__(self, output: str):
        self.stdout = io.StringIO(output)

    def poll(self):
        return 0


def test_tunnel_reads_address_then_notices_exit():
    t = PublicTunnel(8001, exe="cloudflared")
    t.proc = FakeProc(CF_OUTPUT)
    urls = []
    real_set = t._ready.set
    t._ready.set = lambda: (urls.append(t.url), real_set())
    t._read_output()
    assert urls[0] == "https://quiet-dogs-watch-street.trycloudflare.com"
    # The fake output ends, as if cloudflared quit: the link is gone and the reason is kept.
    assert t.url is None and "stopped" in t.error


def test_tunnel_failure_before_address_explains():
    t = PublicTunnel(8001, exe="cloudflared")
    t.proc = FakeProc("ERR failed to request quick Tunnel: no internet\n")
    t._read_output()
    assert t.wait(0.1) is None and "no internet" in t.error


def test_tunnel_without_cloudflared(monkeypatch):
    monkeypatch.setattr(tunnel_mod, "find_cloudflared", lambda: None)
    t = PublicTunnel(8001).start()
    assert t.wait(0.1) is None
    assert "winget install --id Cloudflare.cloudflared" in t.error


class ReadyTunnel:
    url = "https://quiet-dogs-watch-street.trycloudflare.com"
    error = None


def test_phone_link_offers_internet_first(tmp_path, monkeypatch):
    monkeypatch.setattr("backend.app.lan_ips", lambda: ["192.168.1.20"])
    monkeypatch.setattr("backend.app.tailscale_ips", lambda: [])
    app = make_app(tmp_path)
    app.state.tunnel = ReadyTunnel()
    with TestClient(app, client=LOCAL) as c:
        info = c.get("/api/phone-link").json()
        assert [n["kind"] for n in info["networks"]] == ["internet", "wifi"]
        net = info["networks"][0]
        assert net["url"] == f"{ReadyTunnel.url}/phone?token={TOKEN}"
        assert info["public_error"] is None
        r = c.get(net["qr_url"])
        assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg+xml")
        assert c.get(info["networks"][1]["qr_url"]).status_code == 200


def test_phone_link_reports_tunnel_error(tmp_path, monkeypatch):
    monkeypatch.setattr("backend.app.lan_ips", lambda: ["192.168.1.20"])
    monkeypatch.setattr("backend.app.tailscale_ips", lambda: [])
    app = make_app(tmp_path)
    app.state.tunnel = PublicTunnel(8001, exe=None)
    app.state.tunnel.error = "cloudflared is not installed."
    with TestClient(app, client=LOCAL) as c:
        info = c.get("/api/phone-link").json()
        assert [n["kind"] for n in info["networks"]] == ["wifi"]
        assert info["public_error"] == "cloudflared is not installed."


def test_gateway_only_lets_the_phone_page_through(tmp_path):
    # cloudflared connects from 127.0.0.1, so the client here looks local on purpose.
    app = make_app(tmp_path)
    with TestClient(PhoneOnlyGateway(app), client=LOCAL) as c:
        r = c.get("/phone")
        assert r.status_code == 200 and "Start camera" in r.text
        for path in ("/", "/api/sources", "/api/phone-link", "/docs", "/media/x.jpg", "/console"):
            assert c.get(path).status_code == 404, path
        with pytest.raises(Exception):
            with c.websocket_connect("/ws/live") as ws:
                ws.receive_json()


def test_gateway_does_not_trust_tunnel_as_local(tmp_path):
    app = make_app(tmp_path)
    with TestClient(PhoneOnlyGateway(app), client=LOCAL) as c:
        # Without the token, a phone coming through the tunnel is refused...
        with pytest.raises(Exception):
            with c.websocket_connect("/ws/phone", headers={"cf-connecting-ip": "49.36.1.2"}) as ws:
                ws.receive_json()
        with pytest.raises(Exception):
            with c.websocket_connect("/ws/phone") as ws:
                ws.receive_json()
        # ...and with the token from the QR code it connects.
        with c.websocket_connect(f"/ws/phone?token={TOKEN}&name=Sir",
                                 headers={"cf-connecting-ip": "49.36.1.2"}) as ws:
            msg = ws.receive_json()
            assert msg["type"] == "ready" and msg["name"] == "Sir"
