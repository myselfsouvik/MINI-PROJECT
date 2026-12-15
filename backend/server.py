"""
Start the backend server.

    python -m backend.server                          # no camera yet, add one from the page
    python -m backend.server --source 0               # laptop webcam
    python -m backend.server --source 1 --source 0    # USB phone + laptop webcam
    python -m backend.server --source clip.mp4        # recorded video
    python -m backend.server --phone                  # also let phones connect from their browser (QR code)
    python -m backend.server --public                 # ...and from any network, through a public https link
    python -m backend.server --host 0.0.0.0           # whole dashboard reachable from the Wi-Fi
                                                      # (prints an access token other devices must use)
    python -m backend.server --demo --open            # backup demo video + demo zone, opens the browser
    python -m backend.doctor                          # check this laptop is ready before a demo

Then open http://127.0.0.1:8000
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import uvicorn  # noqa: E402

from backend.app import AppSettings, create_app  # noqa: E402
from backend.security import is_local_client, new_token  # noqa: E402


def warn_tailscale_firewall(ports: list[int]) -> None:
    """
    Windows gives the Tailscale network its own profile, often Public, so a rule that
    lets phones in on the (Private) Wi-Fi doesn't cover it. Check it on its own.
    """
    from backend.phone import firewall_status, tailscale_firewall_fix_command, tailscale_interface

    iface = tailscale_interface()
    if not ports or not iface:
        return
    blocked = [p for p in ports if firewall_status(p, iface)[0] is False]
    if blocked:
        print(f"\n  !! Windows Firewall is blocking the Tailscale network (port {', '.join(map(str, blocked))}).")
        print("     Devices on other networks won't reach this laptop. In PowerShell opened as")
        print("     Administrator, run once (it opens these ports to Tailscale devices only):")
        print(f"       {tailscale_firewall_fix_command(blocked, iface)}\n")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Street Dog Monitoring System backend")
    p.add_argument("--host", default="127.0.0.1",
                   help="127.0.0.1 = this computer only (default); 0.0.0.0 = whole Wi-Fi network")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--source", action="append", default=[],
                   help="camera to watch at startup (repeatable): webcam number, URL or video file")
    p.add_argument("--phone", action="store_true",
                   help="let phones on the Wi-Fi stream their camera from the browser (HTTPS + QR code)")
    p.add_argument("--phone-port", type=int, default=8443, help="HTTPS port for phones (default 8443)")
    p.add_argument("--phone-host", default="0.0.0.0",
                   help="address the phone server listens on (default 0.0.0.0 = the Wi-Fi network)")
    p.add_argument("--public", action="store_true",
                   help="also give phones a public https link (Cloudflare quick tunnel) that works from any "
                        "network; needs cloudflared. Only the phone camera page is reachable through it")
    p.add_argument("--public-port", type=int, default=8001,
                   help="local port the public link is forwarded to (default 8001, only this laptop listens)")
    p.add_argument("--model", default=AppSettings.model_path, help="YOLO weights file")
    p.add_argument("--behaviour-model", default=AppSettings.behaviour_model_path,
                   help="trained behaviour classifier (.joblib); used only if the file exists")
    p.add_argument("--conf", type=float, default=0.5, help="detection confidence (default 0.5)")
    p.add_argument("--max-fps", type=float, default=0.0, help="limit detector FPS to save CPU (0 = no limit)")
    p.add_argument("--imgsz", type=int, default=AppSettings.imgsz,
                   help="detector image size, a multiple of 32 (default 960, which finds far-away dogs; 640 or 416 on slow laptops, "
                        "see python -m backend.benchmark)")
    p.add_argument("--media-dir", default=AppSettings.media_dir,
                   help="folder video files must be in when added from the page (default: recordings/)")
    p.add_argument("--token", help="access token for other devices (default: random when they can connect)")
    p.add_argument("--demo", action="store_true",
                   help="also watch the backup demo video (made if missing) with a demo zone")
    p.add_argument("--open", action="store_true", help="open the dashboard in the browser")
    p.add_argument("--keep-days", type=float, default=None,
                   help="auto-delete dogs, events, photos and clips older than this many days (default: keep all)")
    p.add_argument("--max-alerts-gb", type=float, default=AppSettings.max_alerts_gb,
                   help="keep alert photos/clips under this many GB, deleting the oldest first "
                        f"(default {AppSettings.max_alerts_gb:g}; 0 = no limit)")
    args = p.parse_args(argv)

    if args.demo:
        from backend.demo import add_demo_zone, ensure_demo_video

        demo_video = ensure_demo_video()
        if str(demo_video) not in args.source:
            args.source.append(str(demo_video))

    if not 160 <= args.imgsz <= 1280 or args.imgsz % 32:
        p.error("--imgsz must be a multiple of 32 between 160 and 1280")
    if args.keep_days is not None and args.keep_days < 1 / 24:
        p.error("--keep-days must be at least 0.042 (one hour)")
    if args.public:
        args.phone = True
    reachable_from_network = args.phone or not is_local_client(args.host)
    token = args.token or (new_token() if reachable_from_network else None)
    settings = AppSettings(model_path=args.model, behaviour_model_path=args.behaviour_model, confidence=args.conf, max_fps=args.max_fps, imgsz=args.imgsz,
                           media_dir=args.media_dir, access_token=token,
                           phone_port=args.phone_port if args.phone else None, keep_days=args.keep_days,
                           max_alerts_gb=args.max_alerts_gb or None)
    Path(args.media_dir).mkdir(parents=True, exist_ok=True)
    app = create_app(settings, initial_sources=args.source)
    if args.demo:
        add_demo_zone(app.state.db, demo_video)

    from backend.phone import tailscale_ips

    ts_ips = tailscale_ips() if reachable_from_network else []
    configs = [uvicorn.Config(app, host=args.host, port=args.port, log_level="warning")]
    print(f"\n  Dashboard: http://127.0.0.1:{args.port}    API docs: http://127.0.0.1:{args.port}/docs")
    if Path(args.behaviour_model).is_file():
        print(f"  Behaviour: trained classifier {Path(args.behaviour_model).name}")
    else:
        print("  Behaviour: speed thresholds (no models/behaviour.joblib yet, see training/behaviour)")

    if args.phone:
        from backend.phone import ensure_certificate, firewall_fix_command, firewall_status, lan_ips

        ips = lan_ips()
        cert, key = ensure_certificate(Path(settings.storage_dir) / "certs", ips + ts_ips)
        configs.append(uvicorn.Config(app, host=args.phone_host, port=args.phone_port, log_level="warning",
                                      ssl_certfile=str(cert), ssl_keyfile=str(key)))
        if ips:
            print(f"  Phones: click 'Connect phone' on the dashboard and scan the QR code,")
            print(f"          or open https://{ips[0]}:{args.phone_port}/phone?token={token}")
        elif not ts_ips:
            print("  Phones: no Wi-Fi address found. Connect this laptop to Wi-Fi or a phone hotspot.")
        if ts_ips:
            print(f"  Tailscale (phones on any network): https://{ts_ips[0]}:{args.phone_port}/phone?token={token}")
        allowed, profile = firewall_status(args.phone_port)
        if allowed is False:
            print(f"\n  !! Windows Firewall is blocking phones (port {args.phone_port}); the QR code will")
            print("     show 'This site can't be reached'.")
            if "Public" in profile:
                print("     This network is set to Public. Make it Private: Settings > Network & internet >")
                print("     your network > Network profile type > Private network.")
            print("     Then, in PowerShell opened as Administrator, run once:")
            print(f"       {firewall_fix_command(args.phone_port)}\n")
        elif allowed is None:
            print("  (Windows may ask to allow Python through the firewall: allow it on Private networks.)")
        if args.public:
            from backend.tunnel import PhoneOnlyGateway, PublicTunnel

            # Plain HTTP on this laptop only; cloudflared carries it to the internet over HTTPS.
            configs.append(uvicorn.Config(PhoneOnlyGateway(app), host="127.0.0.1", port=args.public_port,
                                          log_level="warning", lifespan="off"))
            tunnel = PublicTunnel(args.public_port).start()
            app.state.tunnel = tunnel
            print("  Public link: asking Cloudflare for an address...", end="", flush=True)
            if tunnel.wait():
                print(f"\r  Public link (phones on ANY network, no warning): {tunnel.url}/phone?token={token}")
                print("          On the Cameras page pick 'Any network (internet)' for its QR code.")
            else:
                print(f"\r  !! Public link not available: {tunnel.error}")
            tunnel.on_late_url = lambda url: print(
                f"  Public link (phones on ANY network, no warning): {url}/phone?token={token}", flush=True)
    elif token:
        print(f"  Other devices need the access token:  ?token={token}")
        print(f"  e.g. http://<this-laptop's-IP>:{args.port}/?token={token}")
    if token and ts_ips and not is_local_client(args.host):
        print(f"  Dashboard over Tailscale: http://{ts_ips[0]}:{args.port}/?token={token}")
    if ts_ips:
        warn_tailscale_firewall(([args.phone_port] if args.phone else [])
                                + ([args.port] if not is_local_client(args.host) else []))
    print()

    if args.open:
        import threading
        import webbrowser

        threading.Timer(2.0, webbrowser.open, [f"http://127.0.0.1:{args.port}"]).start()

    async def serve_all():
        await asyncio.gather(*(uvicorn.Server(c).serve() for c in configs))

    try:
        asyncio.run(serve_all())
    except KeyboardInterrupt:
        pass
    finally:
        tunnel = getattr(app.state, "tunnel", None)
        if tunnel is not None:
            tunnel.stop()


if __name__ == "__main__":
    main()
