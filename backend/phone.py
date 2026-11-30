"""
Helpers for connecting a phone through its web browser.

Phone browsers only allow camera access on HTTPS pages (or on localhost), so
the server needs a certificate. We create a *self-signed* one for this
laptop's Wi-Fi address. The phone shows a "connection not private" warning
the first time; tap *Advanced → Proceed* (Chrome) or *Show Details → visit
this website* (Safari). That's expected for a local demo server.
"""

from __future__ import annotations

import datetime as dt
import io
import ipaddress
import socket
from pathlib import Path


# Tailscale gives every device an address in 100.64.0.0/10 (the "carrier-grade NAT"
# range), reachable from any network once both devices are signed in to Tailscale.
TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")


def _interface_ips() -> dict[str, list[str]]:
    """{interface name: [IPv4, ...]} using psutil (installed with ultralytics), or {} without it."""
    try:
        import psutil
    except ImportError:
        return {}
    try:
        return {name: [a.address for a in addrs if a.family == socket.AF_INET]
                for name, addrs in psutil.net_if_addrs().items()}
    except OSError:
        return {}


def _tailscale_cli_ips() -> list[str]:
    """Addresses reported by the ``tailscale`` command, if it is installed and running."""
    import shutil
    import subprocess
    import sys

    exe = shutil.which("tailscale")
    if not exe and sys.platform == "win32":
        default = Path(r"C:\Program Files\Tailscale\tailscale.exe")
        exe = str(default) if default.is_file() else None
    if not exe:
        return []
    try:
        out = subprocess.run([exe, "ip", "-4"], capture_output=True, text=True, timeout=3,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


def _is_tailscale(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip) in TAILSCALE_NET
    except ValueError:
        return False


def tailscale_ips() -> list[str]:
    """
    This computer's Tailscale addresses (100.x.y.z), or [] when Tailscale is off.
    Phones and laptops on *other* networks reach this computer through them.
    """
    found: list[str] = []
    ifaces = _interface_ips()
    named = [ip for name, ips in ifaces.items() if "tailscale" in name.lower() for ip in ips]
    found += [ip for ip in named if _is_tailscale(ip)]
    if not found:
        found += [ip for ip in _tailscale_cli_ips() if _is_tailscale(ip)]
    if not found and not ifaces:
        # No psutil and no CLI: fall back to any 100.64/10 address this computer has.
        try:
            found += [info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
                      if _is_tailscale(info[4][0])]
        except socket.gaierror:
            pass
    return list(dict.fromkeys(found))


def lan_ips() -> list[str]:
    """This computer's IPv4 addresses on the local network (Wi-Fi / Ethernet), best guess first."""
    ips: list[str] = []
    # The address the OS would use to reach the internet (no packet is sent).
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ips.append(s.getsockname()[0])
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.append(info[4][0])
    except socket.gaierror:
        pass
    out = []
    for ip in ips:
        addr = ipaddress.ip_address(ip)
        if ip not in out and not addr.is_loopback and not addr.is_link_local and addr not in TAILSCALE_NET:
            out.append(ip)
    return out


def ensure_certificate(cert_dir: Path, ips: list[str]) -> tuple[Path, Path]:
    """
    Return (cert_file, key_file), creating a self-signed certificate if there
    isn't one yet or if it doesn't cover the current IP addresses.
    """
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    cert_dir = Path(cert_dir)
    cert_dir.mkdir(parents=True, exist_ok=True)
    cert_file, key_file = cert_dir / "phone-cert.pem", cert_dir / "phone-key.pem"
    wanted = {ipaddress.ip_address(i) for i in [*ips, "127.0.0.1"]}

    if cert_file.exists() and key_file.exists():
        try:
            cert = x509.load_pem_x509_certificate(cert_file.read_bytes())
            san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            have = set(san.get_values_for_type(x509.IPAddress))
            not_expired = cert.not_valid_after_utc > dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)
            if wanted <= have and not_expired:
                return cert_file, key_file
        except Exception:
            pass   # unreadable / old format: make a new one

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "DogWatch local server")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=365))
        .add_extension(x509.SubjectAlternativeName(
            [x509.DNSName("localhost"), *(x509.IPAddress(i) for i in sorted(wanted, key=str))]),
            critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    key_file.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return cert_file, key_file


def certificate_ips(cert_dir: Path) -> set[str] | None:
    """
    IP addresses the phone certificate in ``cert_dir`` covers, or None when there is no
    readable certificate. The server loads the certificate once at start, so an address
    that appears later (Tailscale switched on afterwards) isn't covered until a restart.
    """
    from cryptography import x509

    cert_file = Path(cert_dir) / "phone-cert.pem"
    try:
        cert = x509.load_pem_x509_certificate(cert_file.read_bytes())
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        return {str(ip) for ip in san.get_values_for_type(x509.IPAddress)}
    except Exception:
        return None


FIREWALL_RULE_NAME = "DogWatch phone camera"

# Is there an enabled inbound Allow rule for this TCP port, or for this Python program,
# on the profile (Private/Public/Domain) of the network the laptop is on right now?
# Uses the firewall COM API: fast, and readable without admin rights (the NetSecurity
# cmdlets are slow and partly need admin).
_FIREWALL_PS = r"""
$ErrorActionPreference = 'Stop'
$port = {port}; $exe = '{exe}'; $iface = '{iface}'
$fw = New-Object -ComObject HNetCfg.FwPolicy2
$cur = $fw.CurrentProfileTypes          # bitmask: 1 Domain, 2 Private, 4 Public
if ($iface) {{
    # Only the profile of this one network (e.g. Tailscale), not every network the laptop is on.
    $cat = "$((Get-NetConnectionProfile -InterfaceAlias $iface).NetworkCategory)"
    $cur = switch ($cat) {{ 'Private' {{ 2 }} 'DomainAuthenticated' {{ 1 }} default {{ 4 }} }}
}}
if (-not $fw.FirewallEnabled($cur -band 7)) {{ 'allowed'; exit }}
function Has-Port($list) {{
    foreach ($p in "$list".Split(',')) {{
        $p = $p.Trim()
        if ($p -eq '*') {{ return $true }}
        if ($p -match '^(\d+)-(\d+)$') {{ if ($port -ge [int]$matches[1] -and $port -le [int]$matches[2]) {{ return $true }} }}
        elseif ($p -eq "$port") {{ return $true }}
    }}
    $false
}}
$ok = $false
foreach ($r in $fw.Rules) {{
    if (-not $r.Enabled -or $r.Direction -ne 1 -or $r.Action -ne 1 -or -not ($r.Profiles -band $cur)) {{ continue }}
    if ($r.Protocol -ne 6 -and $r.Protocol -ne 256) {{ continue }}
    if ($r.ApplicationName -and $r.ApplicationName -ne $exe) {{ continue }}
    if (Has-Port $r.LocalPorts) {{ $ok = $true; break }}
}}
$names = @(); if ($cur -band 1) {{ $names += 'Domain' }}; if ($cur -band 2) {{ $names += 'Private' }}; if ($cur -band 4) {{ $names += 'Public' }}
if ($ok) {{ 'allowed' }} else {{ 'blocked:' + ($names -join ',') }}
"""


def tailscale_interface() -> str | None:
    """Name of the Tailscale network adapter ("Tailscale" on Windows), or None."""
    return next((name for name in _interface_ips() if "tailscale" in name.lower()), None)


def firewall_status(port: int, interface: str | None = None) -> tuple[bool | None, str]:
    """
    (allowed, network_profile) for phones reaching ``port`` through Windows Firewall.
    With ``interface`` (e.g. "Tailscale") only that network's profile is checked.
    allowed is None when it can't be checked (not Windows, PowerShell missing, timeout).
    """
    import subprocess
    import sys

    if sys.platform != "win32":
        return None, ""
    exe = getattr(sys, "_base_executable", sys.executable)
    script = _FIREWALL_PS.format(port=int(port), exe=exe.replace("'", "''"),
                                 iface=(interface or "").replace("'", "''"))
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                             capture_output=True, text=True, timeout=20,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return None, ""
    if out == "allowed":
        return True, ""
    if out.startswith("blocked:"):
        return False, out.split(":", 1)[1]
    return None, ""


def firewall_fix_command(port: int) -> str:
    """One-line admin PowerShell command that lets phones on Private networks reach ``port``."""
    return (f"New-NetFirewallRule -DisplayName '{FIREWALL_RULE_NAME} (TCP {port})' -Direction Inbound "
            f"-Protocol TCP -LocalPort {port} -Action Allow -Profile Private")


def tailscale_firewall_fix_command(ports: list[int], interface: str = "Tailscale") -> str:
    """
    One-line admin PowerShell command that lets devices on Tailscale reach ``ports``,
    whatever profile Windows gave that network. It is limited to the Tailscale adapter
    and to Tailscale addresses, so it opens nothing on the Wi-Fi or other networks.
    """
    port_list = ",".join(str(int(p)) for p in ports)
    name = interface.replace("'", "''")
    return (f"New-NetFirewallRule -DisplayName '{FIREWALL_RULE_NAME} over Tailscale' -Direction Inbound "
            f"-Protocol TCP -LocalPort {port_list} -Action Allow -Profile Any "
            f"-InterfaceAlias '{name}' -RemoteAddress {TAILSCALE_NET}")


def qr_svg(text: str) -> str:
    """QR code for ``text`` as an SVG string (no image libraries needed)."""
    import qrcode
    import qrcode.image.svg

    img = qrcode.make(text, image_factory=qrcode.image.svg.SvgPathFillImage, box_size=10, border=2)
    buf = io.BytesIO()
    img.save(buf)
    return buf.getvalue().decode("utf-8")
