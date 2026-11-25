"""Hardening for the local HTTP server.

Three cheap defences that matter once someone other than you can reach the port:

1. **Host allowlist** — stops DNS-rebinding: a page on attacker.example cannot make the
   browser talk to 127.0.0.1 with a forged Host header.
2. **Optional bearer token** — required whenever the app is bound to a non-loopback
   address; a LAN full of devices should not be able to queue downloads on your box.
3. **Security headers** — CSP that forbids inline script, framing and MIME sniffing.

Everything here is deliberately dependency-free so it can be unit tested offline.
"""

from __future__ import annotations

import ipaddress
import os
import secrets
import stat
import subprocess
import time
from pathlib import Path

from . import db

MAX_BODY_BYTES = 1_000_000
COOKIE_NAME = "mv_token"
TOKEN_TTL_DAYS = 30


class Config:
    host: str = "127.0.0.1"
    token: str | None = None
    enabled: bool = True


CFG = Config()

# Headers applied to every response.
CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: https:; "
    "connect-src 'self'; "
    "media-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
)


def is_loopback(host: str) -> bool:
    host = (host or "").strip().strip("[]").lower()
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def token_file() -> Path:
    return db.DATA_DIR / "server-token"


def _write_private(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)


def load_or_create_token() -> str:
    """Stable across restarts so the browser keeps working after Relaunch."""
    path = token_file()
    try:
        existing = path.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    except OSError:
        pass
    token = secrets.token_urlsafe(24)
    _write_private(path, token)
    return token


def configure(host: str, token: str | None = None, require_token: bool | None = None) -> str | None:
    """Call before serving. Returns the effective token (None when auth is off)."""
    CFG.host = host or "127.0.0.1"
    if require_token is None:
        require_token = not is_loopback(CFG.host)
    if not require_token:
        CFG.token = token or None
        CFG.enabled = bool(CFG.token)
        return CFG.token
    CFG.token = token or load_or_create_token()
    CFG.enabled = True
    return CFG.token


def hostname_of(host_header: str) -> str:
    host = (host_header or "").strip()
    if host.startswith("["):  # [::1]:8765
        return host[1 : host.find("]")] if "]" in host else host.strip("[]")
    return host.rsplit(":", 1)[0] if ":" in host else host


def host_allowed(host_header: str) -> bool:
    """Allow localhost, IP literals, and the host we were told to bind to."""
    hostname = hostname_of(host_header).lower()
    if not hostname:
        return False
    if hostname in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
        return True
    try:
        ipaddress.ip_address(hostname)
        return True  # IP literal — rebinding needs a name, not an address
    except ValueError:
        pass
    bind = (CFG.host or "").lower().strip("[]")
    return bool(bind) and hostname == bind


def request_token(request) -> str | None:
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    header = request.headers.get("x-auth-token")
    if header:
        return header.strip()
    query = request.query_params.get("token")
    if query:
        return query.strip()
    return request.cookies.get(COOKIE_NAME)


def token_ok(request) -> bool:
    if not CFG.enabled or not CFG.token:
        return True
    supplied = request_token(request) or ""
    return secrets.compare_digest(supplied, CFG.token)


def security_headers() -> dict[str, str]:
    return {
        "Content-Security-Policy": CSP,
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Cross-Origin-Opener-Policy": "same-origin",
        "Permissions-Policy": "geolocation=(), microphone=(), camera=()",
    }


def new_cookie_value() -> str:
    return CFG.token or ""


def cookie_max_age() -> int:
    return TOKEN_TTL_DAYS * 24 * 3600


_DOCKER_BRIDGE = ipaddress.ip_network("172.17.0.0/16")


def _usable_lan_ip(ip: str) -> bool:
    """IPv4, private, not loopback, not the Docker bridge (unreachable from other devices)."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if addr.version != 4 or not addr.is_private or addr.is_loopback:
        return False
    return addr not in _DOCKER_BRIDGE


def lan_addresses() -> list[str]:
    """Best-effort list of LAN IPs a phone could reach, most likely first."""
    ordered: list[str] = []

    def add(ip: str) -> None:
        ip = ip.strip()
        if _usable_lan_ip(ip) and ip not in ordered:
            ordered.append(ip)

    try:  # the address the OS would use for the default route
        import socket

        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            add(sock.getsockname()[0])
    except OSError:
        pass
    try:
        out = subprocess.run(
            ["hostname", "-I"], capture_output=True, text=True, timeout=3
        ).stdout
        for ip in out.split():
            add(ip)
    except (OSError, subprocess.SubprocessError):
        pass
    return ordered


def access_urls(port: int) -> list[str]:
    """Ready-to-open URLs for other devices on the LAN (token included)."""
    if not CFG.enabled or not CFG.token:
        return []
    return [f"http://{ip}:{port}/?token={CFG.token}" for ip in lan_addresses()]


def now() -> float:  # small seam for tests
    return time.time()
