"""Human Desk V1 Lot 2: loopback HTTP/SSE server (pure stdlib).

Binds to ``127.0.0.1`` by default — ``0.0.0.0`` / LAN binding is an explicit
opt-in (``host`` / ``--lan``).  The browser talks to the desk through a
single-page ES-module UI served from ``stemma/desk_ui/``; the CLI controls
the server through ``/internal/*`` endpoints guarded by a control token that
never appears in any browser request.  Authentication is a one-time 2-minute
ticket exchanged for an HMAC-signed session cookie (12 h, in-memory key,
never on disk), unless ``auth="none"`` is explicitly configured.

Security model (defense in depth):

- ``Host`` allowlist: strictly ``127.0.0.1:<port>`` by default — ``localhost``
  and every other host are refused with ``403``.  When bound to a non-loopback
  address, loopback + RFC 1918 / CGNAT / ULA IP literals and explicitly
  ``allowed_hosts`` names are accepted; arbitrary external domains stay
  refused (DNS-rebinding protection).
- Browser ``POST /api/*`` requires a valid session cookie (unless
  ``auth="none"``), an ``Origin`` header exactly matching the request
  ``Host``, and ``X-Desk: 1``.
- ``POST /internal/*`` requires a loopback client address, Host exactly
  ``127.0.0.1:<port>``, no ``Origin`` header at all, plus the
  ``X-Desk-Control`` token (CLI-only, never browser- or LAN-reachable).
- File routes (``/file/``, ``/arb-crop/``, ``/arb-scan/``) always send
  ``Content-Security-Policy: default-src 'none'; sandbox`` and force
  ``Content-Disposition: attachment`` unless the magic-byte MIME is a
  safe inline image (PNG/JPEG/WebP).
- All file reads refuse every symlink component before ``.resolve()``,
  use ``O_NOFOLLOW``, and confine to explicit directory boundaries.
- Zero inline script/style in the UI: a static CSP without nonces.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import parse_qs, unquote, urlsplit

from .config import StemmaConfig
from .state_io import now_iso

__all__ = [
    "DEFAULT_PORT",
    "MAX_STREAMS",
    "SESSION_TTL_S",
    "TICKET_TTL_S",
    "DeskServer",
    "code_mark",
    "open_desk",
    "run_server",
    "stop_desk",
]

DEFAULT_PORT = 8865
MAX_STREAMS = 4
TICKET_TTL_S = 120.0
SESSION_TTL_S = 12 * 3600.0
KEEPALIVE_S = 15.0
SSE_POLL_S = 1.5
SOCKET_TIMEOUT_S = 15.0
MAX_UPLOAD_MB_DEFAULT = 25
RUNTIME_FILE = "desk-runtime.json"

_ASSET_ALLOWLIST = frozenset(
    {"app.js", "api.js", "canvas.js", "dom.js", "i18n.js", "views.js", "style.css", "index.html"}
)
_ASSET_MIME = {
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
}
_INLINE_MIME = frozenset({"image/png", "image/jpeg", "image/webp"})

_APP_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
_SANDBOX_CSP = "default-src 'none'; sandbox"
_LOCKDOWN_CSP = "default-src 'none'; style-src 'self'"

# Host literals trusted when the desk is deliberately bound to the LAN:
# RFC 1918 private IPv4, Tailscale CGNAT (100.64.0.0/10), IPv4/IPv6 loopback
# and IPv6 ULA (fc00::/7).  Arbitrary external domains stay rejected.
_LAN_NETWORKS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "::1/128",
        "fc00::/7",
    )
)
_LOOPBACK_CLIENTS = frozenset({"127.0.0.1", "::1"})

_SECURITY_HEADERS = {
    "Content-Security-Policy": _APP_CSP,
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}

_UNAUTHENTICATED_HTML = """<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Stemma Desk — authentification requise</title>
<link rel="stylesheet" href="/assets/style.css">
</head>
<body class="locked">
<main class="locked-card">
<h1>Stemma Desk</h1>
<p>Cette page nécessite une session valide.</p>
<p>Pour ouvrir le Desk, lancez dans un terminal :</p>
<pre><code>stemma desk open</code></pre>
<p>Puis ouvrez l'URL affichée (elle contient un ticket à usage unique).</p>
<p lang="en">Run <code>stemma desk open</code> in a terminal, then open the printed URL.</p>
</main>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _state_dir(config: Any = None, state_dir: str | Path | None = None) -> Path:
    if state_dir is not None:
        return Path(state_dir).expanduser().resolve()
    cfg = config if isinstance(config, StemmaConfig) else StemmaConfig.load(config)
    return cfg.state_path.resolve()


def _desk_setting(config: Any, key: str, default: Any) -> Any:
    if config is None:
        return default
    cfg = config if isinstance(config, StemmaConfig) else StemmaConfig.load(config)
    desk = cfg.desk if isinstance(cfg.desk, dict) else {}
    value = desk.get(key, default)
    return default if value is None else value


def _split_host_port(host_header: str) -> tuple[str, str] | None:
    """Split a ``Host`` header into ``(hostname, port_text)``; ``None`` if malformed.

    Brackets are stripped from IPv6 literals (``[::1]:8865`` -> ``("::1", "8865")``).
    """

    header = host_header.strip()
    if not header:
        return None
    if header.startswith("["):
        end = header.find("]")
        if end <= 1:
            return None
        remainder = header[end + 1 :]
        if not remainder.startswith(":"):
            return None
        return header[1:end], remainder[1:]
    hostname, separator, port_text = header.rpartition(":")
    if not separator or not hostname:
        return None
    return hostname, port_text


def _is_allowed_host(host_header: str, *, port: int, bind_host: str, allowed_hosts: frozenset[str]) -> bool:
    """Decide whether a ``Host`` header may reach the desk.

    The header must carry the exact ``:<port>`` suffix and a non-empty
    hostname.  Default strict mode (loopback bind, no extra hosts) only
    accepts the exact ``127.0.0.1:<port>`` string.  Otherwise explicitly
    allowed hostnames win, and a non-loopback bind additionally trusts
    loopback names, the bind host itself, and private/CGNAT/ULA IP literals
    — never arbitrary external domain names.
    """

    split = _split_host_port(host_header)
    if split is None:
        return False
    hostname, port_text = split
    if port_text != str(port):
        return False
    lowered = hostname.lower()
    if bind_host == "127.0.0.1" and not allowed_hosts:
        # Strict default: exact match only (preserves the original behavior).
        return host_header == f"127.0.0.1:{port}"
    if lowered in allowed_hosts:
        return True
    if lowered == "127.0.0.1":
        return True
    if bind_host != "127.0.0.1":
        if lowered in ("localhost", "::1"):
            return True
        if bind_host != "0.0.0.0" and lowered == bind_host.lower():
            return True
        try:
            ip = ipaddress.ip_address(hostname)
        except ValueError:
            return False  # arbitrary external domain names stay rejected
        return any(ip.version == network.version and ip in network for network in _LAN_NETWORKS)
    return False


def _detect_lan_ip() -> str | None:
    """Best-effort primary LAN IPv4 of this host, without sending any packet.

    A UDP ``connect()`` to TEST-NET-1 (192.0.2.1) only populates the routing
    table entry; ``getsockname()`` then reveals the source address the OS
    would use.  Returns ``None`` when no route exists.
    """

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 80))
            return str(probe.getsockname()[0])
    except OSError:
        return None


def _display_host(bind_host: str) -> str:
    """Host to show in browser URLs: the real LAN IP when bound to 0.0.0.0."""

    if bind_host == "0.0.0.0":
        return _detect_lan_ip() or "127.0.0.1"
    return bind_host


def _resolve_desk_access(
    config: Any,
    host: str | None,
    auth: str | None,
    allowed_hosts: Sequence[str] | None,
) -> tuple[str, str, tuple[str, ...]]:
    """Resolve bind host / auth mode / extra hosts: explicit -> config -> default."""

    bind_host = str(host) if host else str(_desk_setting(config, "host", "127.0.0.1"))
    resolved_auth = str(auth) if auth else str(_desk_setting(config, "auth", "ticket"))
    if resolved_auth not in ("ticket", "none"):
        raise ValueError(f"desk auth must be 'ticket' or 'none', got {resolved_auth!r}")
    if allowed_hosts is None:
        configured = _desk_setting(config, "allowed_hosts", [])
        allowed_hosts = configured if isinstance(configured, (list, tuple)) else []
    extra = tuple(str(item).strip() for item in allowed_hosts if str(item).strip())
    return bind_host, resolved_auth, extra


def code_mark() -> str:
    """SHA-256 prefix over the desk Python + ``desk_ui/`` files on disk."""

    import importlib.resources

    digest = hashlib.sha256()
    package = Path(__file__).resolve().parent
    targets = [package / "desk_server.py", package / "desk_store.py", package / "desk_demo.py"]
    ui_dir = package / "desk_ui"
    if ui_dir.is_dir():
        targets.extend(sorted(ui_dir.iterdir()))
    else:
        try:
            resource = importlib.resources.files("stemma").joinpath("desk_ui")
            targets.extend(sorted(Path(str(resource)).iterdir()))
        except (FileNotFoundError, OSError, TypeError):
            pass
    for path in targets:
        if not path.is_file():
            continue
        digest.update(path.name.encode("utf-8"))
        try:
            digest.update(path.read_bytes())
        except OSError:
            digest.update(b"<unreadable>")
    return digest.hexdigest()[:16]


def _resolve_port(config: Any, port: int | None) -> int:
    """Port resolution: explicit -> configured -> default; 0 goes straight to ephemeral."""

    if port is not None:
        return int(port)
    configured = _desk_setting(config, "port", DEFAULT_PORT)
    try:
        return int(configured)
    except (TypeError, ValueError):
        return DEFAULT_PORT


def _bind_port(config: Any, port: int | None, bind_host: str = "127.0.0.1") -> int:
    """Find a free port: configured, then +1..+19, then ephemeral (0)."""

    import socket as socket_module

    start = _resolve_port(config, port)
    if start == 0:
        return 0
    for candidate in range(start, start + 20):
        if candidate > 65535:
            break
        with socket_module.socket(socket_module.AF_INET, socket_module.SOCK_STREAM) as probe:
            # Match HTTPServer.allow_reuse_address so restarts reclaim the
            # configured port instead of bumping to port+1 on TIME_WAIT.
            probe.setsockopt(socket_module.SOL_SOCKET, socket_module.SO_REUSEADDR, 1)
            try:
                probe.bind((bind_host, candidate))
            except OSError:
                continue
        return candidate
    return 0


def _runtime_path(state_dir: Path) -> Path:
    return state_dir / RUNTIME_FILE


def _write_runtime_file(state_dir: Path, payload: dict[str, Any]) -> Path:
    """Atomically write ``desk-runtime.json`` with mode 0o600."""

    state_dir.mkdir(parents=True, exist_ok=True)
    destination = _runtime_path(state_dir)
    temporary = state_dir / f".{RUNTIME_FILE}.{os.getpid()}.part"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(temporary, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8") + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
        os.chmod(destination, 0o600)
    finally:
        if os.path.lexists(temporary):
            temporary.unlink()
    return destination


def _read_runtime_file(state_dir: Path) -> dict[str, Any] | None:
    path = _runtime_path(state_dir)
    try:
        if not path.is_file() or path.is_symlink():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _remove_runtime_file(state_dir: Path) -> None:
    path = _runtime_path(state_dir)
    try:
        if os.path.lexists(path):
            path.unlink()
    except OSError:
        pass


def _file_stamp(path: Path) -> list[int]:
    """``(st_mtime_ns, st_size)`` tuple, ``[0, 0]`` when missing/unreadable."""

    try:
        st = path.stat()
        return [st.st_mtime_ns, st.st_size]
    except (FileNotFoundError, OSError):
        return [0, 0]


def _refuse_symlink_components(path: Path) -> Path:
    """Resolve *path* after refusing EVERY symlink component (dangling included)."""

    raw = path.expanduser()
    if not raw.is_absolute():
        raw = Path.cwd() / raw
    current = raw
    while True:
        if current.is_symlink():
            raise PermissionError(f"Refusing a symlinked path component: {current}")
        parent = current.parent
        if parent == current:
            break
        current = parent
    return raw.resolve()


def _confined_read(path: Path, allowed_roots: tuple[Path, ...], max_bytes: int) -> tuple[bytes, str]:
    """Read a regular file under one of *allowed_roots*; refuse symlinks/escape."""

    resolved = _refuse_symlink_components(path)
    if not any(resolved.is_relative_to(root.resolve()) for root in allowed_roots):
        raise PermissionError(f"Path escapes allowed roots: {resolved}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(resolved, flags)
    try:
        import stat as stat_module

        info = os.fstat(fd)
        if not stat_module.S_ISREG(info.st_mode):
            raise PermissionError(f"Not a regular file: {resolved}")
        if info.st_size > max_bytes:
            raise PermissionError(f"File exceeds the {max_bytes} byte limit: {resolved}")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(1024 * 1024, max_bytes + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise PermissionError(f"File exceeds the {max_bytes} byte limit: {resolved}")
            chunks.append(chunk)
        return b"".join(chunks), resolved.name
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------


class DeskServer(ThreadingHTTPServer):
    """ThreadingHTTPServer carrying all desk runtime state.

    Loopback-only by default; ``host`` / ``auth`` / ``allowed_hosts`` are the
    explicit opt-in LAN controls (resolved from ``config.desk`` when not
    passed).  ``None`` means "not explicitly passed" so configuration defaults
    apply; the effective defaults remain ``127.0.0.1`` / ``ticket`` / ``()``.
    """

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_class: type[BaseHTTPRequestHandler],
        *,
        config: Any = None,
        state_dir: str | Path | None = None,
        host: str | None = None,
        auth: str | None = None,
        allowed_hosts: Sequence[str] | None = None,
    ) -> None:
        super().__init__(server_address, handler_class)
        self.config = config
        self.state_dir = _state_dir(config, state_dir)
        if host:
            self.bind_host = str(host)
        else:
            configured_host = _desk_setting(config, "host", None)
            # Fall back to the actually bound address when unconfigured.
            self.bind_host = str(configured_host) if configured_host else str(server_address[0])
        resolved_auth = str(auth) if auth else str(_desk_setting(config, "auth", "ticket"))
        if resolved_auth not in ("ticket", "none"):
            raise ValueError(f"desk auth must be 'ticket' or 'none', got {resolved_auth!r}")
        self.auth = resolved_auth
        if allowed_hosts is None:
            configured_allowed = _desk_setting(config, "allowed_hosts", [])
            allowed_hosts = configured_allowed if isinstance(configured_allowed, (list, tuple)) else []
        self.allowed_hosts = frozenset(str(item).strip().lower() for item in allowed_hosts if str(item).strip())
        self.hmac_key = secrets.token_bytes(32)  # RAM only, never on disk
        self.control_token = secrets.token_urlsafe(32)
        self.started_at = now_iso()
        self.code_mark_value = code_mark()
        self.max_upload_bytes = int(_desk_setting(config, "max_upload_mb", MAX_UPLOAD_MB_DEFAULT)) * 1024 * 1024
        self.lang = str(_desk_setting(config, "lang", "fr"))
        self._tickets: dict[str, float] = {}
        self._tickets_lock = threading.Lock()
        self.shutdown_event = threading.Event()
        self.sse_condition = threading.Condition()
        self._sse_streams = 0
        self._sse_lock = threading.Lock()
        # Lock-free stop request: the SIGTERM handler only sets
        # ``_stop_requested``; ``service_actions()`` (serve_forever loop)
        # performs the actual shutdown exactly once.
        self._stop_requested = False
        self._stop_dispatched = False

    # -- tickets -----------------------------------------------------------

    def issue_ticket(self) -> str:
        token = secrets.token_urlsafe(32)
        now = time.monotonic()
        with self._tickets_lock:
            # Purge expired tokens so _tickets never grows unbounded.
            expired = [tok for tok, exp in self._tickets.items() if now >= exp]
            for tok in expired:
                del self._tickets[tok]
            self._tickets[token] = now + TICKET_TTL_S
        return token

    def consume_ticket(self, token: str) -> bool:
        """Atomically look up, check expiration, and delete (single-use)."""

        with self._tickets_lock:
            expires_at = self._tickets.pop(token, None)
        if expires_at is None:
            return False
        return time.monotonic() < expires_at

    # -- sessions ----------------------------------------------------------

    def cookie_name(self) -> str:
        return f"desk_{self.server_port}"

    def sign_session(self, expiry: int) -> str:
        mac = hmac.new(self.hmac_key, str(expiry).encode("ascii"), hashlib.sha256).hexdigest()
        return f"{expiry}.{mac}"

    def validate_session(self, token: str | None) -> bool:
        if not token or "." not in token:
            return False
        expiry_text, _, mac = token.partition(".")
        try:
            expiry = int(expiry_text)
        except ValueError:
            return False
        if time.time() > expiry:
            return False
        expected = hmac.new(self.hmac_key, expiry_text.encode("ascii"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, mac)

    # -- SSE ---------------------------------------------------------------

    def sse_try_acquire(self) -> bool:
        with self._sse_lock:
            if self._sse_streams >= MAX_STREAMS:
                return False
            self._sse_streams += 1
            return True

    def sse_release(self) -> None:
        with self._sse_lock:
            self._sse_streams = max(0, self._sse_streams - 1)

    def notify_mutation(self) -> None:
        with self.sse_condition:
            self.sse_condition.notify_all()

    def service_actions(self) -> None:
        """Dispatch a pending lock-free stop request (called by serve_forever).

        The SIGTERM handler only sets ``_stop_requested`` — no lock, no
        ``Event.set()``, no ``Condition.notify_all()``, no thread spawn inside
        the signal handler.  This method, running on the ``serve_forever``
        poll loop, performs the shutdown exactly once: SSE streams are
        released via ``shutdown_event`` + condition notify, and
        ``shutdown()`` runs on a daemon thread (it must never run on the
        ``serve_forever`` thread itself, or it would deadlock).
        """

        if self._stop_requested and not self._stop_dispatched:
            self._stop_dispatched = True
            self.shutdown_event.set()
            with self.sse_condition:
                self.sse_condition.notify_all()
            threading.Thread(target=self.shutdown, daemon=True).start()

    def cross_process_stamp(self) -> dict[str, Any]:
        from . import desk_store

        seq = desk_store.latest_event_seq(config=self.config, state_dir=self.state_dir)
        return {
            "seq": seq,
            "hitl": _file_stamp(self.state_dir / "hitl_pauses.jsonl"),
            "arb": _file_stamp(self.state_dir / "arbitration.jsonl"),
        }

    def code_is_stale(self) -> bool:
        return code_mark() != self.code_mark_value


# ---------------------------------------------------------------------------
# Request handler
# ---------------------------------------------------------------------------


class DeskHandler(BaseHTTPRequestHandler):
    """Routes, auth, and security headers for the desk server."""

    protocol_version = "HTTP/1.1"
    server_version = "StemmaDesk/0.2"
    sys_version = ""

    # -- low-level helpers -------------------------------------------------

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """Silence default logging: never log tickets, tokens, or cookies."""

    @property
    def desk(self) -> DeskServer:
        return self.server  # type: ignore[return-value]

    def _send_security_headers(self, *, sandbox: bool = False) -> None:
        if sandbox:
            self.send_header("Content-Security-Policy", _SANDBOX_CSP)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
        else:
            for key, value in _SECURITY_HEADERS.items():
                self.send_header(key, value)

    def _send_json(
        self,
        status: int,
        payload: Any,
        *,
        extra_headers: dict[str, str] | None = None,
        close: bool = False,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_security_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        if close:
            # Unread request body bytes would desynchronize a persistent
            # socket: force the connection to close after this response.
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, status: int, message: str, *, close: bool = False) -> None:
        self._send_json(status, {"error": message}, close=close)

    def _send_html(self, status: int, html: str, *, csp: str | None = None) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        if csp is not None:
            self.send_header("Content-Security-Policy", csp)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
        else:
            self._send_security_headers()
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None
        if length <= 0 or length > 1_000_000:
            return None
        raw = self.rfile.read(length)
        try:
            value = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        return value if isinstance(value, dict) else None

    # -- auth ----------------------------------------------------------------

    def _host_ok(self) -> bool:
        desk = self.desk
        return _is_allowed_host(
            self.headers.get("Host", ""),
            port=desk.server_port,
            bind_host=desk.bind_host,
            allowed_hosts=desk.allowed_hosts,
        )

    def _session_token(self) -> str | None:
        cookie_header = self.headers.get("Cookie", "")
        name = self.desk.cookie_name()
        for part in cookie_header.split(";"):
            key, _, value = part.strip().partition("=")
            if key == name:
                return value
        return None

    def _session_ok(self) -> bool:
        if self.desk.auth == "none":
            return True
        return self.desk.validate_session(self._session_token())

    def _require_host(self) -> bool:
        if not self._host_ok():
            self._send_error_json(403, "Forbidden host")
            return False
        return True

    def _require_session(self) -> bool:
        if not self._session_ok():
            self._send_error_json(401, "Authentication required")
            return False
        return True

    def _require_browser_post(self) -> bool:
        """Session cookie (unless auth=none) + exact Origin + X-Desk: 1.

        The Origin must exactly match ``http://<Host>`` of this same request;
        ``_require_host()`` has already validated that Host against the
        allowlist, so this stays strict on loopback and accepts valid LAN
        origins such as ``http://192.168.1.42:<port>``.
        """

        if not self._session_ok():
            self._send_error_json(401, "Authentication required")
            return False
        origin = self.headers.get("Origin", "")
        expected = f"http://{self.headers.get('Host', '')}"
        if origin != expected:
            self._send_error_json(403, "Forbidden origin")
            return False
        if self.headers.get("X-Desk", "") != "1":
            self._send_error_json(403, "Missing X-Desk header")
            return False
        return True

    def _require_control(self) -> bool:
        """CLI-only: loopback client, exact Host, NO Origin, X-Desk-Control token.

        ``/internal/*`` stays strictly loopback-only even when the desk is
        bound to the LAN: LAN devices can never mint tickets or shut down
        the server.
        """

        if self.client_address[0] not in _LOOPBACK_CLIENTS:
            self._send_error_json(403, "Forbidden client address")
            return False
        if self.headers.get("Host", "") != f"127.0.0.1:{self.desk.server_port}":
            self._send_error_json(403, "Forbidden host")
            return False
        if self.headers.get("Origin") is not None:
            self._send_error_json(403, "Browser requests are not allowed on internal endpoints")
            return False
        token = self.headers.get("X-Desk-Control", "")
        if not token or not hmac.compare_digest(token, self.desk.control_token):
            self._send_error_json(403, "Invalid control token")
            return False
        return True

    # -- method gate: only GET/HEAD/POST, everything else -> 405 --------------

    def _reject_method(self) -> None:
        body = json.dumps({"error": "Method Not Allowed"}).encode("utf-8")
        self.send_response(405)
        self.send_header("Allow", "GET, HEAD, POST")
        self._send_security_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_PUT = _reject_method
    do_DELETE = _reject_method
    do_TRACE = _reject_method
    do_PATCH = _reject_method
    do_OPTIONS = _reject_method
    do_CONNECT = _reject_method

    # -- GET -----------------------------------------------------------------

    def do_HEAD(self) -> None:
        self.connection.settimeout(SOCKET_TIMEOUT_S)
        if not self._require_host():
            return
        self.send_response(200)
        self._send_security_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        self.connection.settimeout(SOCKET_TIMEOUT_S)
        if not self._require_host():
            return
        split = urlsplit(self.path)
        path = split.path
        query = parse_qs(split.query)
        if path == "/":
            self._handle_index(query)
        elif path.startswith("/assets/"):
            self._handle_asset(path[len("/assets/") :])
        elif path == "/api/board":
            self._handle_api_board()
        elif path == "/api/sites":
            self._handle_api_sites()
        elif path == "/api/handoff":
            self._handle_api_handoff()
        elif path == "/api/phase2-plan":
            self._handle_api_phase2_plan()
        elif path == "/api/pins":
            self._handle_api_pins()
        elif path == "/events":
            self._handle_events()
        elif path.startswith("/file/"):
            self._handle_file(path[len("/file/") :])
        elif path.startswith("/arb-crop/"):
            self._handle_arb_crop(path[len("/arb-crop/") :])
        elif path.startswith("/arb-scan/"):
            self._handle_arb_scan(path[len("/arb-scan/") :])
        elif path.startswith("/arb-example/"):
            self._handle_arb_example(path[len("/arb-example/") :])
        elif path.startswith("/arb-pin/"):
            self._handle_arb_pin(path[len("/arb-pin/") :])
        else:
            self._send_error_json(404, "Not found")

    # -- POST ----------------------------------------------------------------

    def do_POST(self) -> None:
        self.connection.settimeout(SOCKET_TIMEOUT_S)
        if not self._require_host():
            return
        path = urlsplit(self.path).path
        if path == "/internal/ticket":
            self._handle_internal_ticket()
        elif path == "/internal/shutdown":
            self._handle_internal_shutdown()
        elif path == "/api/upload":
            # Raw binary stream — handled before any JSON body parsing.
            if not self._require_browser_post():
                return
            self._handle_upload()
        elif path == "/api/pin":
            # Raw binary PNG pin upload — handled before any JSON body parsing.
            if not self._require_browser_post():
                return
            self._handle_pin_upload()
        elif path == "/api/pin-update":
            if not self._require_browser_post():
                return
            self._handle_pin_update()
        elif path == "/api/pin-delete":
            if not self._require_browser_post():
                return
            self._handle_pin_delete()
        elif path == "/api/arb-request-more":
            if not self._require_browser_post():
                return
            self._handle_arb_request_more()
        elif path == "/api/phase2-apply":
            if not self._require_browser_post():
                return
            self._handle_api_phase2_apply()
        elif path.startswith("/api/"):
            if not self._require_browser_post():
                return
            self._handle_api_post(path[len("/api/") :])
        else:
            self._send_error_json(404, "Not found")

    # -- route implementations ----------------------------------------------

    def _handle_index(self, query: dict[str, list[str]]) -> None:
        desk = self.desk
        open_tokens = query.get("open", [])
        if open_tokens:
            token = open_tokens[0]
            if desk.consume_ticket(token):
                expiry = int(time.time() + SESSION_TTL_S)
                session = desk.sign_session(expiry)
                self.send_response(303)
                self.send_header("Location", "/")
                self.send_header(
                    "Set-Cookie",
                    f"{desk.cookie_name()}={session}; Path=/; HttpOnly; SameSite=Lax; Max-Age={int(SESSION_TTL_S)}",
                )
                self._send_security_headers()
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._send_error_json(401, "Invalid or expired ticket")
            return
        if not self._session_ok():
            self._send_html(401, _UNAUTHENTICATED_HTML, csp=_LOCKDOWN_CSP)
            return
        self._handle_asset("index.html")

    def _handle_asset(self, name: str) -> None:
        # style.css is served unauthenticated so the 401 locked page renders
        # cleanly styled.  All other assets (.js, .html) stay session-gated.
        if name != "style.css" and not self._require_session():
            return
        if name not in _ASSET_ALLOWLIST or "/" in name or "\\" in name or name.startswith("."):
            self._send_error_json(404, "Not found")
            return
        import importlib.resources

        try:
            resource = importlib.resources.files("stemma").joinpath("desk_ui").joinpath(name)
            data = resource.read_bytes()
        except (FileNotFoundError, OSError, TypeError):
            self._send_error_json(404, "Not found")
            return
        suffix = Path(name).suffix
        mime = _ASSET_MIME.get(suffix, "application/octet-stream")
        self.send_response(200)
        self._send_security_headers()
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _handle_api_board(self) -> None:
        if not self._require_session():
            return
        from . import desk_store

        desk = self.desk
        snapshot = desk_store.get_board_snapshot(config=desk.config, state_dir=desk.state_dir)
        snapshot["stale_code"] = desk.code_is_stale()
        snapshot["lang"] = desk.lang
        snapshot["port"] = desk.server_port
        self._send_json(200, snapshot)

    def _handle_api_sites(self) -> None:
        if not self._require_session():
            return
        from .search_links import list_sites

        self._send_json(200, {"sites": list_sites(config=self.desk.config)})

    def _handle_api_handoff(self) -> None:
        if not self._require_session():
            return
        from . import desk_store

        view = desk_store.get_inbox_view("handoff", config=self.desk.config, state_dir=self.desk.state_dir)
        self._send_json(200, view)

    def _handle_api_pins(self) -> None:
        """GET /api/pins — global pinboard metadata (zero host paths)."""

        if not self._require_session():
            return
        from . import desk_store

        desk = self.desk
        pins = desk_store.list_pins(config=desk.config, state_dir=desk.state_dir)
        self._send_json(200, {"pins": pins})

    def _phase2_config(self) -> StemmaConfig:
        """Resolve the StemmaConfig for the phase-2 endpoints."""

        desk = self.desk
        if desk.config is not None:
            return desk.config if isinstance(desk.config, StemmaConfig) else StemmaConfig.load(desk.config)
        return StemmaConfig.load(desk.state_dir, required=False)

    def _handle_api_phase2_plan(self) -> None:
        """GET /api/phase2-plan — compact plan + living status, zero host paths."""

        if not self._require_session():
            return
        from . import living
        from .phase2 import compact_phase2_plan, plan_phase2

        cfg = self._phase2_config()
        payload = compact_phase2_plan(plan_phase2(cfg))
        payload["living_status"] = living.living_status(cfg)
        self._send_json(200, payload)

    def _handle_api_phase2_apply(self) -> None:
        """POST /api/phase2-apply — confirmed phase-2 apply (CSRF-checked).

        The browser must echo the ``plan_sha256`` from a fresh
        ``GET /api/phase2-plan``; any staging change between plan and apply
        is refused with ``409``.  Host paths are scrubbed from the response.
        """

        from .phase2 import Phase2Error, apply_phase2, compact_phase2_plan, plan_phase2, scrub_host_paths

        desk = self.desk
        cfg = self._phase2_config()
        body = self._read_json_body()
        if body is None:
            self._send_error_json(400, "Invalid JSON body")
            return
        plan_sha256 = str(body.get("plan_sha256") or "")
        plan = plan_phase2(cfg)
        compact = compact_phase2_plan(plan)
        if not plan_sha256 or compact["plan_sha256"] != plan_sha256:
            self._send_json(409, {"error": "Plan changed; refresh and confirm again"})
            return
        if compact["blocked_count"] > 0:
            self._send_json(409, {"error": "Blocked files present in staging"})
            return
        try:
            result = apply_phase2(cfg, manifest=plan, dry_run=False, _authorized_by="human_desk")
        except Phase2Error as exc:
            self._send_json(409, {"error": str(exc)})
            return
        desk.notify_mutation()
        root = str(cfg.root)
        response: dict[str, Any] = {
            "applied": [scrub_host_paths(str(path), root + "/", root) for path in result.get("applied", []) or []],
            "dry_run": False,
            "files_count": int(result.get("file_count", 0) or 0),
            "warnings": scrub_host_paths(result.get("warnings", []) or [], root),
        }
        if "living_refreshed" in result:
            response["living_refreshed"] = bool(result["living_refreshed"])
        if "living_count" in result:
            response["living_count"] = result["living_count"]
        self._send_json(200, response)

    def _handle_events(self) -> None:
        desk = self.desk
        if not self._require_session():
            return
        if not desk.sse_try_acquire():
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self._send_security_headers()
            self.end_headers()
            self.wfile.flush()
            self.connection.settimeout(None)  # SSE: loop checks shutdown_event directly
            last_stamp: Any = None
            last_keepalive = time.monotonic()

            def _send_raw(data: bytes) -> None:
                """Send raw bytes directly on the socket (bypass wfile buffering)."""

                self.connection.sendall(data)

            while not desk.shutdown_event.is_set():
                with desk.sse_condition:
                    desk.sse_condition.wait(timeout=SSE_POLL_S)
                if desk.shutdown_event.is_set():
                    break
                stamp = desk.cross_process_stamp()
                if stamp != last_stamp:
                    last_stamp = stamp
                    payload = json.dumps({"stamp": stamp}, ensure_ascii=False)
                    _send_raw(f"event: board\ndata: {payload}\n\n".encode("utf-8"))
                now = time.monotonic()
                if now - last_keepalive >= KEEPALIVE_S:
                    last_keepalive = now
                    _send_raw(b": keepalive\n\n")
        except (BrokenPipeError, ConnectionResetError, socket.timeout, OSError):
            pass
        finally:
            desk.sse_release()
            # Never keep an SSE socket alive after the stream ends (shutdown
            # or error): close it so the client observes EOF promptly.
            self.close_connection = True

    def _handle_file(self, attachment_id: str) -> None:
        if not self._require_session():
            return
        from . import desk_store

        desk = self.desk
        attachment_id = unquote(attachment_id)
        if not attachment_id or "/" in attachment_id or "\\" in attachment_id or attachment_id.startswith("."):
            self._send_error_json(404, "Not found")
            return
        try:
            with desk_store._reading(config=desk.config, state_dir=desk.state_dir) as conn:
                if conn is None:
                    raise desk_store.DeskError("no database")
                row = conn.execute("SELECT * FROM attachments WHERE id = ?", (attachment_id,)).fetchone()
                if row is None:
                    raise desk_store.DeskError(f"Unknown attachment: {attachment_id}")
                stored_name = str(row["stored_name"])
                mime = str(row["mime"])
        except desk_store.DeskError as exc:
            self._send_error_json(404, str(exc))
            return
        files_dir = desk.state_dir / "desk-files"
        try:
            data, filename = _confined_read(files_dir / stored_name, (files_dir,), desk.max_upload_bytes)
        except (PermissionError, OSError) as exc:
            self._send_error_json(404, str(exc))
            return
        from .source_integrity import detect_mime_magic

        magic_mime = detect_mime_magic(data[:4096])
        inline = magic_mime in _INLINE_MIME and mime in _INLINE_MIME
        disposition = "inline" if inline else "attachment"
        safe_filename = "".join(c for c in filename if c.isalnum() or c in "._-") or "file"
        self.send_response(200)
        self._send_security_headers(sandbox=True)
        self.send_header("Content-Type", magic_mime if inline else "application/octet-stream")
        self.send_header("Content-Disposition", f'{disposition}; filename="{safe_filename}"')
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _arb_entry(self, entry_id: str) -> dict[str, Any] | None:
        from . import arbitration

        desk = self.desk
        entry_id = unquote(entry_id)
        if not entry_id or "/" in entry_id or "\\" in entry_id:
            return None
        for entry in arbitration.list_entries(config=desk.config, state_dir=desk.state_dir):
            if str(entry.get("id", entry.get("entry_id", ""))) == entry_id:
                return entry
        return None

    def _arb_roots(self) -> tuple[Path, ...]:
        desk = self.desk
        roots: list[Path] = [desk.state_dir / "arbitration-crops"]
        cfg = desk.config
        if isinstance(cfg, StemmaConfig):
            for getter in (cfg.crops_path, cfg.staging_path, cfg.sources_path):
                try:
                    roots.append(Path(getter))
                except Exception:
                    continue
        return tuple(roots)

    def _handle_arb_crop(self, rest: str) -> None:
        if not self._require_session():
            return
        parts = rest.split("/")
        if len(parts) != 2:
            self._send_error_json(404, "Not found")
            return
        entry_id, index_text = parts
        try:
            index = int(index_text)
        except ValueError:
            self._send_error_json(404, "Not found")
            return
        entry = self._arb_entry(entry_id)
        if entry is None:
            self._send_error_json(404, "Not found")
            return
        crop_paths = entry.get("crop_paths")
        if not isinstance(crop_paths, list) or not 0 <= index < len(crop_paths):
            self._send_error_json(404, "Not found")
            return
        crop_path = Path(str(crop_paths[index]))
        try:
            data, filename = _confined_read(crop_path, self._arb_roots(), 100 * 1024 * 1024)
        except (PermissionError, OSError) as exc:
            self._send_error_json(404, str(exc))
            return
        from .source_integrity import detect_mime_magic

        magic_mime = detect_mime_magic(data[:4096])
        inline = magic_mime in _INLINE_MIME
        safe_filename = "".join(c for c in filename if c.isalnum() or c in "._-") or "crop"
        self.send_response(200)
        self._send_security_headers(sandbox=True)
        self.send_header("Content-Type", magic_mime if inline else "application/octet-stream")
        self.send_header(
            "Content-Disposition", f'{"inline" if inline else "attachment"}; filename="{safe_filename}"'
        )
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _handle_arb_scan(self, entry_id: str) -> None:
        if not self._require_session():
            return
        entry = self._arb_entry(entry_id)
        if entry is None:
            self._send_error_json(404, "Not found")
            return
        image_path = entry.get("image_path")
        if not image_path:
            self._send_error_json(404, "Not found")
            return
        try:
            data, filename = _confined_read(Path(str(image_path)), self._arb_roots(), 100 * 1024 * 1024)
        except (PermissionError, OSError) as exc:
            self._send_error_json(404, str(exc))
            return
        from .source_integrity import detect_mime_magic

        magic_mime = detect_mime_magic(data[:4096])
        inline = magic_mime in _INLINE_MIME
        safe_filename = "".join(c for c in filename if c.isalnum() or c in "._-") or "scan"
        self.send_response(200)
        self._send_security_headers(sandbox=True)
        self.send_header("Content-Type", magic_mime if inline else "application/octet-stream")
        self.send_header(
            "Content-Disposition", f'{"inline" if inline else "attachment"}; filename="{safe_filename}"'
        )
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_sandboxed_image(self, data: bytes, filename: str, fallback: str) -> None:
        """Image bytes under the sandbox CSP; attachment unless inline raster."""

        from .source_integrity import detect_mime_magic

        magic_mime = detect_mime_magic(data[:4096])
        inline = magic_mime in _INLINE_MIME
        safe_filename = "".join(c for c in filename if c.isalnum() or c in "._-") or fallback
        self.send_response(200)
        self._send_security_headers(sandbox=True)
        self.send_header("Content-Type", magic_mime if inline else "application/octet-stream")
        self.send_header("Content-Disposition", f'{"inline" if inline else "attachment"}; filename="{safe_filename}"')
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _handle_arb_example(self, rest: str) -> None:
        """GET /arb-example/<entry_id>/<idx> — same confinement as /arb-scan/."""

        if not self._require_session():
            return
        parts = rest.split("/")
        if len(parts) != 2:
            self._send_error_json(404, "Not found")
            return
        entry_id, index_text = parts
        try:
            index = int(index_text)
        except ValueError:
            self._send_error_json(404, "Not found")
            return
        entry = self._arb_entry(entry_id)
        if entry is None:
            self._send_error_json(404, "Not found")
            return
        examples = entry.get("examples")
        if not isinstance(examples, list) or not 0 <= index < len(examples):
            self._send_error_json(404, "Not found")
            return
        example = examples[index]
        image_path = example.get("image_path") if isinstance(example, dict) else None
        if not image_path:
            self._send_error_json(404, "Not found")
            return
        try:
            data, filename = _confined_read(Path(str(image_path)), self._arb_roots(), 100 * 1024 * 1024)
        except (PermissionError, OSError) as exc:
            self._send_error_json(404, str(exc))
            return
        self._send_sandboxed_image(data, filename, "example")

    def _handle_arb_pin(self, pin_id_text: str) -> None:
        """GET /arb-pin/<pin_id> — one pin PNG, confined to desk-files/pins."""

        if not self._require_session():
            return
        from . import desk_store
        from .source_integrity import detect_mime_magic

        try:
            pin_id = int(pin_id_text)
        except ValueError:
            self._send_error_json(404, "Not found")
            return
        desk = self.desk
        found = desk_store.get_pin(pin_id, config=desk.config, state_dir=desk.state_dir)
        if found is None:
            self._send_error_json(404, "Not found")
            return
        meta, path = found
        pins_root = desk.state_dir / "desk-files" / "pins"
        try:
            data, _filename = _confined_read(path, (pins_root,), desk_store.MAX_PIN_BYTES)
        except (PermissionError, OSError) as exc:
            self._send_error_json(404, str(exc))
            return
        if detect_mime_magic(data[:4096]) != "image/png":
            self._send_error_json(404, "Not found")
            return
        self.send_response(200)
        self._send_security_headers(sandbox=True)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Disposition", f'inline; filename="pin-{meta["id"]}.png"')
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    # -- internal (CLI-only) --------------------------------------------------

    def _handle_internal_ticket(self) -> None:
        if not self._require_control():
            return
        desk = self.desk
        ticket = desk.issue_ticket()
        self._send_json(
            200,
            {
                "ticket": ticket,
                "url": f"http://127.0.0.1:{desk.server_port}/?open={ticket}",
                "expires_in": int(TICKET_TTL_S),
            },
        )

    def _handle_internal_shutdown(self) -> None:
        if not self._require_control():
            return
        desk = self.desk
        desk.shutdown_event.set()
        with desk.sse_condition:
            desk.sse_condition.notify_all()

        def _delayed_shutdown() -> None:
            time.sleep(0.1)
            desk.shutdown()

        threading.Thread(target=_delayed_shutdown, daemon=True).start()
        self._send_json(200, {"stopping": True})

    # -- API POST -------------------------------------------------------------

    def _handle_api_post(self, action: str) -> None:
        desk = self.desk
        body = self._read_json_body()
        if body is None:
            self._send_error_json(400, "Invalid JSON body")
            return
        try:
            result = self._dispatch_api(action, body)
        except Exception as exc:
            from .arbitration import ArbitrationError
            from .desk_store import DeskError

            if isinstance(exc, (DeskError, ArbitrationError, ValueError)):
                self._send_error_json(400, str(exc))
            else:
                self._send_error_json(500, "Internal server error")
            return
        desk.notify_mutation()
        self._send_json(200, result)

    def _dispatch_api(self, action: str, body: dict[str, Any]) -> Any:
        from . import arbitration, desk_store, hitl

        desk = self.desk
        cfg = desk.config
        sd = desk.state_dir

        if action == "build":
            from .search_links import build_query

            facts = body.get("facts")
            if not isinstance(facts, dict):
                raise ValueError("facts must be an object")
            return build_query(str(body.get("site", "")), facts, config=cfg)
        if action == "answer":
            return desk_store.answer_search(
                str(body.get("item_id", "")),
                str(body.get("verdict", "")),
                note=str(body.get("note", "")),
                control=str(body.get("control", "")),
                config=cfg,
                state_dir=sd,
            )
        if action == "sent":
            return desk_store.mark_sent(
                str(body.get("item_id", "")), note=str(body.get("note", "")), config=cfg, state_dir=sd
            )
        if action == "choose":
            return desk_store.choose_decision(
                str(body.get("item_id", "")),
                str(body.get("choice", "")),
                note=str(body.get("note", "")),
                config=cfg,
                state_dir=sd,
            )
        if action == "resolve-hitl":
            return hitl.resolve_pause(
                str(body.get("pause_id", "")),
                str(body.get("allowed_continuation", "")),
                str(body.get("note", "")),
                config=cfg,
                state_dir=sd,
            )
        if action == "resolve-arb":
            return arbitration.resolve_entry(
                str(body.get("entry_id", "")),
                str(body.get("decision", "")),
                str(body.get("reference", "")),
                note=str(body.get("note", "")),
                image_changed_ok=bool(body.get("image_changed_ok", False)),
                config=cfg,
                state_dir=sd,
            )
        if action == "park":
            return desk_store.park_item(
                str(body.get("item_id", "")),
                reason=str(body.get("reason", "")),
                until=body.get("until"),
                config=cfg,
                state_dir=sd,
            )
        if action == "unpark":
            return desk_store.unpark_item(str(body.get("item_id", "")), config=cfg, state_dir=sd)
        if action == "undo":
            return desk_store.undo_item(str(body.get("item_id", "")), config=cfg, state_dir=sd)
        if action == "lead":
            return desk_store.add_lead(
                str(body.get("text", "")),
                title=str(body.get("title", "")),
                branch=str(body.get("branch", "")),
                config=cfg,
                state_dir=sd,
            )
        if action == "say":
            return desk_store.reply_item(
                str(body.get("item_id", "")),
                str(body.get("text", "")),
                "human",
                role="human",
                ask_again=bool(body.get("ask_again", False)),
                config=cfg,
                state_dir=sd,
            )
        if action == "delete-file":
            return desk_store.delete_attachment(str(body.get("attachment_id", "")), config=cfg, state_dir=sd)
        raise ValueError(f"Unknown API action: {action}")

    # -- upload ---------------------------------------------------------------

    def _handle_upload(self) -> None:
        """Streamed raw binary upload — NO multipart, NO chunked encoding."""

        from . import desk_store

        desk = self.desk
        content_length_header = self.headers.get("Content-Length")
        if content_length_header is None:
            self._send_error_json(411, "Length Required", close=True)
            return
        try:
            content_length = int(content_length_header)
        except ValueError:
            self._send_error_json(411, "Length Required", close=True)
            return
        if content_length < 0:
            self._send_error_json(411, "Length Required", close=True)
            return
        if content_length > desk.max_upload_bytes:
            # Reject BEFORE reading any body bytes.
            self._send_error_json(413, "Payload Too Large", close=True)
            return
        if content_length == 0:
            self._send_error_json(400, "Empty upload")
            return
        item_id = self.headers.get("X-Desk-Item-Id", "").strip()
        if not item_id:
            self._send_error_json(400, "X-Desk-Item-Id header is required")
            return
        raw_filename = unquote(self.headers.get("X-Desk-Filename", "file"))
        filename = Path(raw_filename).name or "file"
        files_dir = desk.state_dir / "desk-files"
        files_dir.mkdir(parents=True, exist_ok=True)
        part_path: Path | None = files_dir / f".upload-{secrets.token_hex(8)}.part"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        digest = hashlib.sha256()
        received = 0
        result: dict[str, Any] | None = None
        error_status = 0
        error_message = ""
        try:
            fd = os.open(part_path, flags, 0o600)
            with os.fdopen(fd, "wb") as handle:
                remaining = content_length
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        raise desk_store.DeskError("Short read: connection closed mid-upload")
                    handle.write(chunk)
                    digest.update(chunk)
                    received += len(chunk)
                    remaining -= len(chunk)
                handle.flush()
                os.fsync(handle.fileno())
            result = desk_store.register_streamed_attachment(
                item_id,
                filename,
                part_path,
                sha256_hex=digest.hexdigest(),
                size=received,
                max_bytes=desk.max_upload_bytes,
                config=desk.config,
                state_dir=desk.state_dir,
            )
            part_path = None  # ownership transferred to the store
        except desk_store.DeskError as exc:
            error_status, error_message = 400, str(exc)
        except Exception:
            error_status, error_message = 500, "Internal server error"
        finally:
            # Clean up the .part file BEFORE sending any response, so tests
            # (and clients) never observe a leftover after the response arrives.
            if part_path is not None and os.path.lexists(part_path):
                part_path.unlink()
        if error_status:
            self._send_error_json(error_status, error_message)
            return
        desk.notify_mutation()
        self._send_json(200, result)

    # -- pins & arb followups --------------------------------------------------

    @staticmethod
    def _json_int(body: dict[str, Any], key: str) -> int | None:
        """Strict integer field from a JSON body (bools and floats refused)."""

        value = body.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value

    def _handle_pin_upload(self) -> None:
        """POST /api/pin — raw binary PNG upload, bounded in-memory read."""

        from . import desk_store

        desk = self.desk
        content_length_header = self.headers.get("Content-Length")
        if content_length_header is None:
            self._send_error_json(411, "Length Required", close=True)
            return
        try:
            content_length = int(content_length_header)
        except ValueError:
            self._send_error_json(411, "Length Required", close=True)
            return
        if content_length < 0:
            self._send_error_json(411, "Length Required", close=True)
            return
        if content_length > desk_store.MAX_PIN_BYTES:
            # Reject BEFORE reading any body bytes.
            self._send_error_json(413, "Payload Too Large", close=True)
            return
        if content_length == 0:
            self._send_error_json(400, "Empty upload")
            return
        chunks: list[bytes] = []
        remaining = content_length
        while remaining > 0:
            chunk = self.rfile.read(min(65536, remaining))
            if not chunk:
                self._send_error_json(400, "Short read: connection closed mid-upload", close=True)
                return
            chunks.append(chunk)
            remaining -= len(chunk)
        entry_id = self.headers.get("X-Desk-Entry-Id", "").strip()
        label = unquote(self.headers.get("X-Desk-Pin-Label", ""))
        try:
            result = desk_store.add_pin_bytes(
                b"".join(chunks),
                entry_id=entry_id,
                label=label,
                config=desk.config,
                state_dir=desk.state_dir,
            )
        except desk_store.DeskError as exc:
            status = 409 if "Pin limit reached" in str(exc) else 400
            self._send_error_json(status, str(exc))
            return
        desk.notify_mutation()
        self._send_json(201, result)

    def _handle_pin_update(self) -> None:
        """POST /api/pin-update — JSON ``{pin_id, label}``."""

        from . import desk_store

        desk = self.desk
        body = self._read_json_body()
        if body is None:
            self._send_error_json(400, "Invalid JSON body")
            return
        pin_id = self._json_int(body, "pin_id")
        if pin_id is None:
            self._send_error_json(400, "pin_id must be an integer")
            return
        try:
            result = desk_store.update_pin_label(
                pin_id, str(body.get("label", "")), config=desk.config, state_dir=desk.state_dir
            )
        except desk_store.DeskError as exc:
            self._send_error_json(400, str(exc))
            return
        desk.notify_mutation()
        self._send_json(200, result)

    def _handle_pin_delete(self) -> None:
        """POST /api/pin-delete — JSON ``{pin_id}``."""

        from . import desk_store

        desk = self.desk
        body = self._read_json_body()
        if body is None:
            self._send_error_json(400, "Invalid JSON body")
            return
        pin_id = self._json_int(body, "pin_id")
        if pin_id is None:
            self._send_error_json(400, "pin_id must be an integer")
            return
        try:
            result = desk_store.delete_pin(pin_id, config=desk.config, state_dir=desk.state_dir)
        except desk_store.DeskError as exc:
            self._send_error_json(400, str(exc))
            return
        desk.notify_mutation()
        self._send_json(200, result)

    def _handle_arb_request_more(self) -> None:
        """POST /api/arb-request-more — JSON ``{entry_id, tags, text}`` -> 201."""

        from . import desk_store

        desk = self.desk
        body = self._read_json_body()
        if body is None:
            self._send_error_json(400, "Invalid JSON body")
            return
        entry_id = str(body.get("entry_id", "")).strip()
        if self._arb_entry(entry_id) is None:
            self._send_error_json(404, "Unknown arbitration entry")
            return
        raw_tags = body.get("tags")
        tags = [str(tag) for tag in raw_tags] if isinstance(raw_tags, list) else []
        try:
            result = desk_store.add_arb_followup(
                entry_id,
                tags=tags,
                text=str(body.get("text", "")),
                who="human",
                config=desk.config,
                state_dir=desk.state_dir,
            )
        except desk_store.DeskError as exc:
            self._send_error_json(400, str(exc))
            return
        desk.notify_mutation()
        self._send_json(201, result)


# ---------------------------------------------------------------------------
# Lifecycle: run_server / open_desk / stop_desk
# ---------------------------------------------------------------------------


def _http_json_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, Any]]:
    """Minimal stdlib HTTP JSON client for CLI<->server control calls."""

    import http.client

    split = urlsplit(url)
    host = split.hostname or "127.0.0.1"
    port = split.port or 80
    path = split.path or "/"
    if split.query:
        path = f"{path}?{split.query}"
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request(method, path, headers=headers or {})
        response = conn.getresponse()
        raw = response.read()
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            payload = {}
        return response.status, payload if isinstance(payload, dict) else {}
    finally:
        conn.close()


def _probe_running_server(state_dir: Path) -> dict[str, Any] | None:
    """Return runtime info + fresh ticket URL when a live server answers.

    The returned dict includes a ``ticket_url`` key with a ready-to-use
    one-time login URL, so callers never need a second ``/internal/ticket``
    round-trip.
    """

    info = _read_runtime_file(state_dir)
    if info is None:
        return None
    port = info.get("port")
    token = info.get("control_token")
    if not isinstance(port, int) or not isinstance(token, str) or not token:
        return None
    try:
        status, payload = _http_json_request(
            "POST",
            f"http://127.0.0.1:{port}/internal/ticket",
            headers={"X-Desk-Control": token},
            timeout=2.0,
        )
    except OSError:
        return None
    if status != 200 or not payload.get("url"):
        return None
    info["ticket_url"] = str(payload["url"])
    return info


def _runtime_url(info: dict[str, Any]) -> str:
    """Browser URL for a running server described by its runtime-file info.

    ``auth == "none"`` servers get a plain URL (no ``?open=`` ticket);
    everything else uses the fresh one-time ticket URL from the probe.
    """

    port = int(info["port"])
    if str(info.get("auth") or "ticket") == "none":
        return f"http://{_display_host(str(info.get('host') or '127.0.0.1'))}:{port}/"
    ticket_url = info.get("ticket_url")
    return str(ticket_url) if ticket_url else f"http://127.0.0.1:{port}/"


def run_server(
    config: Any = None,
    *,
    state_dir: str | Path | None = None,
    port: int | None = None,
    host: str | None = None,
    auth: str | None = None,
    allowed_hosts: Sequence[str] | None = None,
    print_url: bool = True,
    open_browser: bool = False,
) -> None:
    """Run the desk server in the foreground; Ctrl+C shuts down cleanly."""

    sd = _state_dir(config, state_dir)
    bind_host, resolved_auth, extra_hosts = _resolve_desk_access(config, host, auth, allowed_hosts)
    bind_port = _bind_port(config, port, bind_host)
    server = DeskServer(
        (bind_host, bind_port),
        DeskHandler,
        config=config,
        state_dir=sd,
        host=bind_host,
        auth=resolved_auth,
        allowed_hosts=extra_hosts,
    )
    actual_port = server.server_port
    _write_runtime_file(
        sd,
        {
            "pid": os.getpid(),
            "port": actual_port,
            "control_token": server.control_token,
            "started_at": server.started_at,
            "code_mark": server.code_mark_value,
            "host": bind_host,
            "auth": resolved_auth,
        },
    )
    if resolved_auth == "none" and bind_host != "127.0.0.1":
        print(
            "WARNING: Stemma Desk is open on the LAN without authentication. "
            "Anyone on your local network can read/modify the desk.",
            file=sys.stderr,
            flush=True,
        )
    if resolved_auth == "none":
        url = f"http://{_display_host(bind_host)}:{actual_port}/"
    else:
        ticket = server.issue_ticket()
        url = f"http://127.0.0.1:{actual_port}/?open={ticket}"
    if print_url:
        if bind_host in ("127.0.0.1", "0.0.0.0", "localhost", "::1", "::"):
            print(f"Stemma Desk listening on http://127.0.0.1:{actual_port}")
        else:
            print(f"Stemma Desk listening on http://{bind_host}:{actual_port}")
        if bind_host == "0.0.0.0":
            lan_ip = _detect_lan_ip()
            if lan_ip is not None:
                print(f"Stemma Desk LAN URL: http://{lan_ip}:{actual_port}/")
        if resolved_auth == "none":
            print(f"Open this URL in your browser:\n  {url}")
        else:
            print(f"Open this one-time URL in your browser:\n  {url}")
        print("Press Ctrl+C to stop.", flush=True)
    if open_browser:
        _open_browser(url)
    previous_sigterm: Any = None
    if threading.current_thread() is threading.main_thread():
        def _request_stop(signum: int, frame: Any) -> None:
            # Lock-free: the handler ONLY sets a flag.  service_actions()
            # (running on the serve_forever poll loop) does the real shutdown.
            server._stop_requested = True

        try:
            previous_sigterm = signal.signal(signal.SIGTERM, _request_stop)
        except (OSError, RuntimeError, ValueError):
            previous_sigterm = None
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        if previous_sigterm is not None:
            try:
                signal.signal(signal.SIGTERM, previous_sigterm)
            except (OSError, RuntimeError, ValueError):
                pass
        server.shutdown_event.set()
        with server.sse_condition:
            server.sse_condition.notify_all()
        server.server_close()
        _remove_runtime_file(sd)


def _open_browser(url: str) -> None:
    """Open *url* in the user's browser, ignoring $BROWSER hijacks."""

    env = dict(os.environ)
    env.pop("BROWSER", None)
    devnull = subprocess.DEVNULL

    def _spawn(cmd: list[str]) -> None:
        subprocess.Popen(cmd, env=env, stdin=devnull, stdout=devnull, stderr=devnull)

    if sys.platform == "darwin":
        _spawn(["open", url])
        return
    release = os.uname().release.lower() if hasattr(os, "uname") else ""
    if "wsl" in release or "microsoft" in release:
        _spawn(["wslview", url])
        return
    if sys.platform.startswith("linux") and (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")):
        _spawn(["xdg-open", url])
        return
    webbrowser.open(url)


def open_desk(
    config: Any = None,
    *,
    state_dir: str | Path | None = None,
    port: int | None = None,
    host: str | None = None,
    auth: str | None = None,
    allowed_hosts: Sequence[str] | None = None,
    background: bool = False,
    open_browser: bool = True,
) -> dict[str, Any]:
    """Open the desk: reuse a running server or start a fresh one.

    Returns a dict with ``url``, ``port``, ``reused`` and ``pid`` keys.
    When the running server uses ``auth == "none"``, ``url`` is the plain
    desk URL — no ``?open=`` ticket is ever forced.
    """

    sd = _state_dir(config, state_dir)
    bind_host, resolved_auth, extra_hosts = _resolve_desk_access(config, host, auth, allowed_hosts)
    existing = _probe_running_server(sd)
    if existing is not None:
        active_port = int(existing["port"])
        if port is not None and int(port) != active_port and int(port) != 0:
            print(
                f"warning: reusing the active server on port {active_port} "
                f"(requested port {port} ignored)",
                file=sys.stderr,
            )
        url = _runtime_url(existing)
        if open_browser:
            _open_browser(url)
        return {"url": url, "port": active_port, "reused": True, "pid": existing.get("pid")}
    # Stale or absent runtime file: remove any orphan before starting.
    _remove_runtime_file(sd)

    if not background:
        run_server(
            config,
            state_dir=sd,
            port=port,
            host=bind_host,
            auth=resolved_auth,
            allowed_hosts=extra_hosts,
            open_browser=open_browser,
        )
        return {"url": "", "port": 0, "reused": False, "pid": os.getpid()}

    # Background: launch a detached child and poll for the runtime file.
    cmd = [sys.executable, "-m", "stemma.desk_server", "--background-child"]
    if port is not None:
        cmd.extend(["--port", str(int(port))])
    cmd.extend(["--host", bind_host, "--auth", resolved_auth])
    for extra in extra_hosts:
        cmd.extend(["--allow-host", extra])
    if state_dir is not None:
        cmd.extend(["--state-dir", str(sd)])
    elif isinstance(config, StemmaConfig):
        cmd.extend(["--root", str(config.root)])
    elif config is not None:
        cmd.extend(["--root", str(config)])
    subprocess.Popen(
        cmd,
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 5.0
    backoff = 0.05
    while time.monotonic() < deadline:
        info = _probe_running_server(sd)
        if info is not None:
            url = _runtime_url(info)
            if open_browser:
                _open_browser(url)
            return {"url": url, "port": int(info["port"]), "reused": False, "pid": info.get("pid")}
        time.sleep(backoff)
        backoff = min(backoff * 2, 0.5)
    raise RuntimeError("Desk server did not start within 5.0 s; check state/desk-runtime.json")


def stop_desk(config: Any = None, *, state_dir: str | Path | None = None) -> bool:
    """Stop a running desk server via ``POST /internal/shutdown``.

    Returns ``True`` when a live server accepted the shutdown, ``False``
    when the runtime file was stale (orphan cleaned up) or absent.
    """

    sd = _state_dir(config, state_dir)
    info = _read_runtime_file(sd)
    if info is None:
        return False
    port = info.get("port")
    token = info.get("control_token")
    if not isinstance(port, int) or not isinstance(token, str) or not token:
        _remove_runtime_file(sd)
        return False
    try:
        status, _ = _http_json_request(
            "POST",
            f"http://127.0.0.1:{port}/internal/shutdown",
            headers={"X-Desk-Control": token},
            timeout=3.0,
        )
    except OSError:
        _remove_runtime_file(sd)
        return False
    if status != 200:
        return False
    # Wait briefly for the server to remove its own runtime file.
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if _read_runtime_file(sd) is None:
            return True
        time.sleep(0.05)
    _remove_runtime_file(sd)
    return True


# ---------------------------------------------------------------------------
# Detached-child entrypoint (used by open_desk background=True)
# ---------------------------------------------------------------------------


def _background_child_main(argv: list[str]) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="stemma-desk-child")
    parser.add_argument("--background-child", action="store_true")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--host", default=None)
    parser.add_argument("--auth", default=None, choices=("ticket", "none"))
    parser.add_argument("--allow-host", action="append", default=None)
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--root", default=None)
    args = parser.parse_args(argv)
    config: Any = None
    if args.root:
        config = args.root
    run_server(
        config,
        state_dir=args.state_dir,
        port=args.port,
        host=args.host,
        auth=args.auth,
        allowed_hosts=args.allow_host,
        print_url=False,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(_background_child_main(sys.argv[1:]))
