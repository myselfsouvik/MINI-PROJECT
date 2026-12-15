# Using a phone as the camera

Every option below ends with a **source** you can give the app: a webcam number (`1`) or a URL. Check it first with the camera test:

```bash
python -m backend.camera_test --list              # see which webcam numbers exist
python -m backend.camera_test --source 1 --detect # try one, with dog detection
```

| Option | Cable? | Best for | Source you get |
|---|---|---|---|
| A. DroidCam / Iriun over **USB (Type-C)** | Yes | The demo: steady and no lag | Webcam number, e.g. `1` |
| B. IP Webcam / DroidCam over **Wi-Fi** | No | Walking around, phone on a stand | URL, e.g. `http://192.168.1.5:8080/video` |
| C. Phone **browser** (QR code) ⭐ | No | No app to install, quickest to set up | Connects itself |
| D. B or C over **Tailscale** | No | Phone and laptop on different networks | Same as B / C, with a `100.x` address |
| E. C over a **public link** ⭐ | No | Anyone's phone on any network (teacher, teammates at home), nothing to install on the phone | Connects itself |

> **Why not Bluetooth?** Bluetooth carries roughly 1–2 Mbps, not enough for live video, and there's no standard Bluetooth webcam mode. USB and Wi-Fi do the job properly.

---

## A. Phone over USB cable (recommended for the demo)

Uses **DroidCam** (Android + iPhone) or **Iriun Webcam** (Android + iPhone). Both have a phone app and a Windows client; the free versions are enough.

1. Install the app on the phone and the matching **PC client** on the laptop (from the app's official website).
2. **Android:** turn on *Developer options → USB debugging* (tap *Build number* 7 times in *Settings → About phone* to unlock Developer options). Allow the laptop when the phone asks.
   **iPhone:** the PC client needs Apple's drivers, so install iTunes / Apple Devices on Windows. Tap *Trust* on the phone.
3. Plug in the Type-C cable, open the app on the phone, then in the PC client choose **USB** and connect.
4. The phone is now a normal webcam. Find its number:
   ```bash
   python -m backend.camera_test --list
   ```
   It's usually the highest number (laptop webcam is `0`, phone is `1`).
5. Test it: `python -m backend.camera_test --source 1 --detect`

## B. Phone over Wi-Fi

1. Connect the phone and the laptop to the **same Wi-Fi**. College Wi-Fi often blocks device-to-device traffic. If it does, turn on the **phone's hotspot** and connect the laptop to it.
2. Install **IP Webcam** (Android) or **DroidCam** (Android / iPhone) and start the camera in the app.
3. The app shows an address like `http://192.168.1.5:8080`. Open it in the laptop's browser to make sure it works.
4. Test it:
   ```bash
   python -m backend.camera_test --phone 192.168.1.5                 # IP Webcam (port 8080)
   python -m backend.camera_test --phone 192.168.1.5 --app droidcam  # DroidCam (port 4747)
   # or give the full URL yourself
   python -m backend.camera_test --source http://192.168.1.5:8080/video
   ```

## C. Phone browser with a QR code (no app)

1. Start the server with phone support:
   ```bash
   python -m backend.server --phone
   ```
   The first time, Windows asks whether Python may use the network: allow it on **Private networks**.
2. Phone and laptop on the **same Wi-Fi** (or the laptop on the phone's hotspot).
3. On the laptop open http://127.0.0.1:8000, click **Show QR code** and scan it with the phone camera.
4. The phone warns that the connection isn't private. That's expected: the server uses its own (self-signed) certificate.
   - **Chrome / Android:** *Advanced → Proceed to …*
   - **Safari / iPhone:** *Show Details → visit this website*
5. Tap **Start camera** and allow camera access. The phone shows how many dogs the laptop sees; the laptop shows the full live view.

The QR link contains an access token, so only people who can see the laptop screen can connect. Up to 4 phones at once; each appears as its own camera. **Flip** switches between back and front cameras. Keep the screen on (the page tries to stop it from sleeping).

## D. Phone and laptop on different networks (Tailscale)

Options B and C need both devices on the same network. When they can't be (the phone on mobile data, the laptop on college Wi-Fi, a teammate at home), use **Tailscale**. It's a free private network that connects your own devices wherever they are. Nothing is opened to the public internet.

1. Make one free account at [tailscale.com](https://tailscale.com) (the team can share it).
2. Install Tailscale on the **laptop** (Windows app) and on the **phone** (Play Store / App Store). Sign in with the same account on both and switch it **on**.
3. Each device gets an address that starts with `100.`, e.g. `100.101.102.103`. It works from any network.
4. Start DogWatch **after** Tailscale is on, so the HTTPS certificate covers the new address:
   ```bash
   python -m backend.server --phone
   ```
   The server prints a `Tailscale (phones on any network): https://100.x.x.x:8443/phone?token=…` line.
5. Connect the phone:
   - **QR code (option C):** on the **Cameras** page pick **Phone**, switch to **Any network (Tailscale)** above the QR code, and scan it.
   - **IP Webcam / DroidCam (option B):** type the **phone's** Tailscale address (shown in the Tailscale app) instead of the Wi-Fi one, e.g. `100.88.1.4`.

**Teammates watching the dashboard from their own laptops** install Tailscale too (same account), then start the server with `--host 0.0.0.0`. It prints a `Dashboard over Tailscale: http://100.x.x.x:8000/?token=…` link to send them.

Things to know:
- **Slower than the same Wi-Fi.** Expect more lag and a lower frame rate, especially on mobile data. The phone page (option C) adjusts by itself: it keeps several frames on the way at once, and sends smaller frames (down to 416 px wide) when the upload is the bottleneck. On a fast link it sends sharper 960 px frames instead, so dogs further away are found. The phone shows the size it uses next to the fps. With IP Webcam / DroidCam, lower the resolution in the app (640×480 is enough).
- **Mobile data.** Live video uses a lot of it, roughly 0.5–1 GB an hour.
- **Windows Firewall** treats Tailscale as its own network, often set to **Public**, so the rule that lets phones in on your Wi-Fi doesn't cover it. The server checks this at startup. If it's blocked, the server prints a `!! Windows Firewall is blocking the Tailscale network` warning with a one-time command to run in PowerShell **as Administrator**. That rule only accepts connections that arrive on the Tailscale adapter from Tailscale addresses (`100.64.0.0/10`), so it opens nothing on your Wi-Fi or any public network. Don't switch Tailscale to Private just to get around it. To check before starting: `python -m backend.doctor --phone` shows a **Tailscale** line, with the same command if it's blocked.
- **Tailscale itself** lets your own devices reach each other by default. If someone changed the account's access rules (ACLs) or turned off *Allow incoming connections* in the Windows Tailscale menu, switch it back on.
- For the final demo, USB (option A) or the phone hotspot is still the most reliable. Keep Tailscale for when the devices really are apart.

## E. Any phone on any network (public link)

Tailscale (option D) only works for phones that have Tailscale installed and are signed in to your account. To let **any** phone connect from **any** network, with nothing to install on the phone (a teacher's phone on mobile data, a teammate at home), give the phone page a public `https://` address with a free **Cloudflare quick tunnel**. No Cloudflare account is needed.

1. Install `cloudflared` once on the laptop (in PowerShell):
   ```powershell
   winget install --id Cloudflare.cloudflared
   ```
   Open a new terminal window afterwards so it's found.
2. Start DogWatch with `--public` (it includes `--phone`):
   ```bash
   python -m backend.server --public
   # or just double-click start.bat (it turns this on by itself)
   ```
   After a few seconds the server prints `Public link (phones on ANY network, no warning): https://<words>.trycloudflare.com/phone?token=…`.
3. On the **Cameras** page pick **Phone**, choose **Any network (internet)** above the QR code, and let the other person scan it. They tap **Start camera**. There's no certificate warning, because the address has a real certificate.

How it stays safe:
- **Only the phone camera page** goes through the link. The dashboard, the API, photos and clips can't be reached from the internet (they answer "Not found").
- The phone still needs the **access token** that's inside the QR code. Without it, the video connection is refused. Anyone who has the QR link can send video, so show it only to people you trust.
- The address is new every time DogWatch starts, so an old link stops working after a restart.
- Nothing is opened on the router or in the Windows Firewall: `cloudflared` connects out from the laptop. That's also why it works on college Wi-Fi.

Things to know:
- The laptop needs internet. Video goes phone → Cloudflare → laptop, so expect a bit more lag than the same Wi-Fi. The phone page lowers the frame size by itself on slow links.
- Up to 4 phones at once, because the laptop runs detection for every one of them.
- Quick tunnels are meant for testing and demos and come with no uptime guarantee. A real deployment would run DogWatch on a server with its own domain.
- If the link can't be made, the server prints why, and the Cameras page shows it under the QR code. The Wi-Fi and Tailscale options keep working.

## Troubleshooting

| Problem | Fix |
|---|---|
| `Could not open webcam 1` | Make sure the DroidCam/Iriun PC client is running and connected. Close other apps using the camera (Zoom, Meet, Camera app). |
| `--list` doesn't show the phone | Reconnect in the PC client; try another cable (some are charge-only); re-allow USB debugging. |
| `Could not open stream …` | Open the URL in a browser first. Check both devices are on the same network; switch to the phone hotspot. |
| Video is laggy over Wi-Fi | Lower the resolution in the phone app (640×480 is plenty for detection), or use USB. |
| Phone screen turns off and stream stops | Keep the app in the foreground and disable screen timeout / battery saver. |
| QR page says "must be opened with https://" | Use the QR code / link from the laptop (it starts with `https://` and port 8443). |
| QR page loads forever | Same Wi-Fi? Allowed Python through the Windows firewall? Try the phone hotspot. |
| No "Any network (Tailscale)" switch | Tailscale isn't on for this laptop. Turn it on, restart the server, reload the Cameras page. |
| Tailscale link doesn't load on the phone | Is Tailscale switched on on the phone, with the same account? Look for the Tailscale firewall warning in the server window and run the command it shows (see option D). |
| `Public link not available: cloudflared is not installed` | Run `winget install --id Cloudflare.cloudflared`, open a new terminal, start again with `--public`. |
| "Any network (internet): waiting…" or "too many requests" | Cloudflare's free service limits how many links it hands out. Leave DogWatch running: it keeps asking, and the QR code appears by itself. Restarting again and again makes the limit last longer. Start DogWatch well before a demo. |
| Public link times out or stops | Check the laptop's internet. DogWatch gets a new link by itself; scan the new QR code. |
| "Camera permission was denied" | Browser settings → Site settings → Camera → allow for the laptop's address, then reload. |
