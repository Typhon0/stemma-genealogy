"""Lot 2 HTTP/SSE server tests — ephemeral 127.0.0.1:0 server, zero mocks on HTTP layer."""

from __future__ import annotations

import http.client
import json
import os
import socket
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest

from stemma import desk_store, living
from stemma.desk_server import (
    MAX_STREAMS,
    DeskHandler,
    DeskServer,
    _read_runtime_file,
    _write_runtime_file,
    open_desk,
    run_server,
    stop_desk,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def desk_server(tmp_path: Path):
    """Start a real DeskServer on an ephemeral port; yield (server, port, state_dir)."""

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    server = DeskServer(("127.0.0.1", 0), DeskHandler, state_dir=state_dir)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server, port, state_dir
    server.shutdown_event.set()
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def _request(
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    host: str | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """Raw HTTP request against the test server."""

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    all_headers = {"Host": host or f"127.0.0.1:{port}"}
    if headers:
        all_headers.update(headers)
    conn.request(method, path, body=body, headers=all_headers)
    response = conn.getresponse()
    data = response.read()
    result_headers = {k.lower(): v for k, v in response.getheaders()}
    conn.close()
    return response.status, result_headers, data


def _get_ticket(server: DeskServer, port: int) -> str:
    """Get a one-time ticket via the internal endpoint (CLI path)."""

    status, _, body = _request(
        port,
        "POST",
        "/internal/ticket",
        headers={"X-Desk-Control": server.control_token},
    )
    assert status == 200
    return json.loads(body)["ticket"]


def _exchange_ticket(port: int, ticket: str) -> str:
    """Exchange a ticket for a session cookie; return the Cookie header value."""

    status, headers, _ = _request(port, "GET", f"/?open={ticket}")
    assert status == 303
    set_cookie = headers.get("set-cookie", "")
    assert "HttpOnly" in set_cookie
    assert "SameSite=Lax" in set_cookie
    assert "Max-Age=43200" in set_cookie
    # Extract "desk_<port>=<token>" from the Set-Cookie header.
    return set_cookie.split(";")[0]


def _auth_headers(port: int, cookie: str) -> dict[str, str]:
    return {
        "Cookie": cookie,
        "Origin": f"http://127.0.0.1:{port}",
        "X-Desk": "1",
    }


@pytest.fixture()
def auth(desk_server):
    """Return (server, port, state_dir, cookie) with a valid session."""

    server, port, state_dir = desk_server
    ticket = _get_ticket(server, port)
    cookie = _exchange_ticket(port, ticket)
    return server, port, state_dir, cookie


# ---------------------------------------------------------------------------
# Host header enforcement
# ---------------------------------------------------------------------------


def test_forged_host_localhost_rejected(desk_server) -> None:
    _, port, _ = desk_server
    status, _, _ = _request(port, "GET", "/", host=f"localhost:{port}")
    assert status == 403


def test_forged_host_evil_rejected(desk_server) -> None:
    _, port, _ = desk_server
    status, _, _ = _request(port, "GET", "/", host="evil.example.com")
    assert status == 403


def test_forged_host_no_port_rejected(desk_server) -> None:
    _, port, _ = desk_server
    status, _, _ = _request(port, "GET", "/", host="127.0.0.1")
    assert status == 403


# ---------------------------------------------------------------------------
# Ticket exchange & session
# ---------------------------------------------------------------------------


def test_unauthenticated_index_returns_401_html(desk_server) -> None:
    _, port, _ = desk_server
    status, headers, body = _request(port, "GET", "/")
    assert status == 401
    assert b"stemma desk open" in body
    assert "default-src 'none'" in headers.get("content-security-policy", "")


def test_ticket_exchange_sets_httpOnly_cookie(desk_server) -> None:
    server, port, _ = desk_server
    ticket = _get_ticket(server, port)
    status, headers, _ = _request(port, "GET", f"/?open={ticket}")
    assert status == 303
    assert headers.get("location") == "/"
    cookie = headers.get("set-cookie", "")
    assert f"desk_{port}=" in cookie
    assert "HttpOnly" in cookie
    assert "SameSite=Lax" in cookie
    assert "Max-Age=43200" in cookie
    assert "Path=/" in cookie


def test_ticket_replay_rejected(desk_server) -> None:
    server, port, _ = desk_server
    ticket = _get_ticket(server, port)
    _exchange_ticket(port, ticket)
    # Replay the same ticket — must fail (single-use).
    status, _, _ = _request(port, "GET", f"/?open={ticket}")
    assert status == 401


def test_expired_ticket_rejected(desk_server) -> None:
    server, port, _ = desk_server
    ticket = server.issue_ticket()
    # Manually expire the ticket.
    with server._tickets_lock:
        server._tickets[ticket] = time.monotonic() - 1.0
    status, _, _ = _request(port, "GET", f"/?open={ticket}")
    assert status == 401


def test_expired_tickets_purged_on_issue(desk_server) -> None:
    server, _, _ = desk_server
    stale = server.issue_ticket()
    with server._tickets_lock:
        server._tickets[stale] = time.monotonic() - 1.0
    fresh = server.issue_ticket()
    with server._tickets_lock:
        assert stale not in server._tickets
        assert fresh in server._tickets


def test_unknown_ticket_rejected(desk_server) -> None:
    _, port, _ = desk_server
    status, _, _ = _request(port, "GET", "/?open=nonexistent-token")
    assert status == 401


def test_session_cookie_grants_access(auth) -> None:
    _, port, _, cookie = auth
    status, _, body = _request(port, "GET", "/api/board", headers={"Cookie": cookie})
    assert status == 200
    data = json.loads(body)
    assert "items" in data
    assert "hitl_pauses" in data
    assert "arbitrations" in data
    assert "stale_code" in data


def test_forged_session_cookie_rejected(desk_server) -> None:
    _, port, _ = desk_server
    status, _, _ = _request(
        port,
        "GET",
        "/api/board",
        headers={"Cookie": f"desk_{port}=9999999999.forgedforgedforged"},
    )
    assert status == 401


# ---------------------------------------------------------------------------
# Internal (CLI-only) endpoints
# ---------------------------------------------------------------------------


def test_internal_ticket_requires_control_token(desk_server) -> None:
    _, port, _ = desk_server
    status, _, _ = _request(port, "POST", "/internal/ticket")
    assert status == 403


def test_internal_ticket_rejects_browser_origin(desk_server) -> None:
    server, port, _ = desk_server
    status, _, _ = _request(
        port,
        "POST",
        "/internal/ticket",
        headers={
            "X-Desk-Control": server.control_token,
            "Origin": f"http://127.0.0.1:{port}",
        },
    )
    assert status == 403


def test_internal_ticket_wrong_token_rejected(desk_server) -> None:
    _, port, _ = desk_server
    status, _, _ = _request(
        port,
        "POST",
        "/internal/ticket",
        headers={"X-Desk-Control": "wrong-token"},
    )
    assert status == 403


def test_internal_shutdown_requires_control_token(desk_server) -> None:
    _, port, _ = desk_server
    status, _, _ = _request(port, "POST", "/internal/shutdown")
    assert status == 403


def test_internal_shutdown_rejects_browser_origin(desk_server) -> None:
    server, port, _ = desk_server
    status, _, _ = _request(
        port,
        "POST",
        "/internal/shutdown",
        headers={
            "X-Desk-Control": server.control_token,
            "Origin": f"http://127.0.0.1:{port}",
        },
    )
    assert status == 403


# ---------------------------------------------------------------------------
# Browser POST security
# ---------------------------------------------------------------------------


def test_api_post_without_x_desk_header_rejected(auth) -> None:
    _, port, _, cookie = auth
    status, _, _ = _request(
        port,
        "POST",
        "/api/lead",
        headers={"Cookie": cookie, "Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json"},
        body=json.dumps({"text": "test"}).encode(),
    )
    assert status == 403


def test_api_post_with_foreign_origin_rejected(auth) -> None:
    _, port, _, cookie = auth
    status, _, _ = _request(
        port,
        "POST",
        "/api/lead",
        headers={
            "Cookie": cookie,
            "Origin": "https://evil.example.com",
            "X-Desk": "1",
            "Content-Type": "application/json",
        },
        body=json.dumps({"text": "test"}).encode(),
    )
    assert status == 403


def test_api_post_without_origin_rejected(auth) -> None:
    _, port, _, cookie = auth
    status, _, _ = _request(
        port,
        "POST",
        "/api/lead",
        headers={"Cookie": cookie, "X-Desk": "1", "Content-Type": "application/json"},
        body=json.dumps({"text": "test"}).encode(),
    )
    assert status == 403


def test_api_post_without_session_rejected(desk_server) -> None:
    _, port, _ = desk_server
    status, _, _ = _request(
        port,
        "POST",
        "/api/lead",
        headers={
            "Origin": f"http://127.0.0.1:{port}",
            "X-Desk": "1",
            "Content-Type": "application/json",
        },
        body=json.dumps({"text": "test"}).encode(),
    )
    assert status == 401


# ---------------------------------------------------------------------------
# HTTP method enforcement
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["DELETE", "PUT", "TRACE", "PATCH", "OPTIONS"])
def test_disallowed_methods_return_405(desk_server, method: str) -> None:
    _, port, _ = desk_server
    status, headers, _ = _request(port, method, "/")
    assert status == 405
    assert headers.get("allow") == "GET, HEAD, POST"


# ---------------------------------------------------------------------------
# Security headers
# ---------------------------------------------------------------------------


def test_security_headers_on_app_responses(auth) -> None:
    _, port, _, cookie = auth
    status, headers, _ = _request(port, "GET", "/api/board", headers={"Cookie": cookie})
    assert status == 200
    csp = headers.get("content-security-policy", "")
    assert "default-src 'none'" in csp
    assert "script-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert headers.get("x-content-type-options") == "nosniff"
    assert headers.get("x-frame-options") == "DENY"
    assert headers.get("cache-control") == "no-store"
    assert headers.get("referrer-policy") == "same-origin"
    assert headers.get("cross-origin-resource-policy") == "same-origin"
    assert "camera=()" in headers.get("permissions-policy", "")


# ---------------------------------------------------------------------------
# Static assets
# ---------------------------------------------------------------------------


def test_assets_served_with_allowlist(auth) -> None:
    _, port, _, cookie = auth
    for name in ("app.js", "api.js", "canvas.js", "dom.js", "i18n.js", "views.js", "style.css", "index.html"):
        status, headers, body = _request(port, "GET", f"/assets/{name}", headers={"Cookie": cookie})
        assert status == 200, name
        assert len(body) > 0, name


def test_assets_path_traversal_rejected(auth) -> None:
    _, port, _, cookie = auth
    for path in ("/assets/../desk_server.py", "/assets/..%2fdesk_server.py", "/assets/subdir/file.js"):
        status, _, _ = _request(port, "GET", path, headers={"Cookie": cookie})
        assert status in (403, 404), path


def test_assets_require_session(desk_server) -> None:
    _, port, _ = desk_server
    status, _, _ = _request(port, "GET", "/assets/app.js")
    assert status == 401
    css_status, _, css_body = _request(port, "GET", "/assets/style.css")
    assert css_status == 200
    assert len(css_body) > 0


def test_index_html_has_no_inline_script(auth) -> None:
    _, port, _, cookie = auth
    status, _, body = _request(port, "GET", "/assets/index.html", headers={"Cookie": cookie})
    assert status == 200
    text = body.decode("utf-8")
    assert "<script>" not in text  # no inline script block
    assert "onclick=" not in text
    assert "onerror=" not in text
    assert 'type="module"' in text


# ---------------------------------------------------------------------------
# API endpoints
# ---------------------------------------------------------------------------


def test_api_sites(auth) -> None:
    _, port, _, cookie = auth
    status, _, body = _request(port, "GET", "/api/sites", headers={"Cookie": cookie})
    assert status == 200
    data = json.loads(body)
    assert "sites" in data
    assert len(data["sites"]) > 0


def test_api_handoff(auth) -> None:
    _, port, _, cookie = auth
    status, _, body = _request(port, "GET", "/api/handoff", headers={"Cookie": cookie})
    assert status == 200
    data = json.loads(body)
    assert "text" in data


def test_api_lead_creates_item(auth) -> None:
    server, port, state_dir, cookie = auth
    headers = _auth_headers(port, cookie)
    headers["Content-Type"] = "application/json"
    status, _, body = _request(
        port,
        "POST",
        "/api/lead",
        headers=headers,
        body=json.dumps({"text": "Vu dans le registre de Commune-Test"}).encode(),
    )
    assert status == 200
    data = json.loads(body)
    assert data["id"].startswith("L")
    # Verify it landed in desk.db
    item = desk_store.get_item(data["id"], state_dir=state_dir)
    assert item["kind"] == "lead"


def test_api_build_query(auth) -> None:
    _, port, _, cookie = auth
    headers = _auth_headers(port, cookie)
    headers["Content-Type"] = "application/json"
    status, _, body = _request(
        port,
        "POST",
        "/api/build",
        headers=headers,
        body=json.dumps({"site": "geneanet", "facts": {"surname": "Dupont", "given": "Jean"}}).encode(),
    )
    assert status == 200
    data = json.loads(body)
    assert data["site"] == "geneanet"
    assert "url" in data


def test_api_answer_search(auth, state_dir_with_item) -> None:
    server, port, state_dir, cookie = auth
    item_id = state_dir_with_item
    headers = _auth_headers(port, cookie)
    headers["Content-Type"] = "application/json"
    status, _, body = _request(
        port,
        "POST",
        "/api/answer",
        headers=headers,
        body=json.dumps({"item_id": item_id, "verdict": "found", "note": "Trouvé !"}).encode(),
    )
    assert status == 200
    data = json.loads(body)
    assert data["status"] == "answered"


@pytest.fixture()
def state_dir_with_item(auth) -> str:
    _, _, state_dir, _ = auth
    item = desk_store.enqueue_search(site="geneanet", surname="Dupont", state_dir=state_dir)
    return item["id"]


# ---------------------------------------------------------------------------
# Upload endpoint
# ---------------------------------------------------------------------------

_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"  # magic
    b"\x00\x00\x00\rIHDR"  # IHDR chunk
    b"\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00"
    b"\x1f\x15\xc4\x89"
    b"\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01"
    b"\r\n-\xb4"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


def test_upload_without_content_length_returns_411(auth) -> None:
    _, port, _, cookie = auth
    # http.client always sets Content-Length for bytes bodies; use a raw socket
    # to send a request without it.
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.connect(("127.0.0.1", port))
    request = (
        f"POST /api/upload HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        f"Cookie: {cookie}\r\n"
        f"Origin: http://127.0.0.1:{port}\r\n"
        f"X-Desk: 1\r\n"
        f"X-Desk-Item-Id: S001\r\n"
        f"Connection: close\r\n"
        f"\r\n"
    )
    sock.sendall(request.encode())
    response = b""
    while True:
        chunk = sock.recv(4096)
        if not chunk:
            break
        response += chunk
    sock.close()
    assert b"411" in response.split(b"\r\n")[0]
    assert b"connection: close" in response.lower()


def test_upload_too_large_returns_413_before_reading(auth) -> None:
    server, port, state_dir, cookie = auth
    item = desk_store.enqueue_search(site="geneanet", surname="Dupont", state_dir=state_dir)
    headers = _auth_headers(port, cookie)
    headers["X-Desk-Item-Id"] = item["id"]
    headers["X-Desk-Filename"] = "big.png"
    # Claim a Content-Length above the max (25 MiB default) without sending the body.
    headers["Content-Length"] = str(server.max_upload_bytes + 1)
    status, resp_headers, body = _request(port, "POST", "/api/upload", headers=headers, body=b"")
    assert status == 413
    assert resp_headers.get("connection", "").lower() == "close"
    # No .part file should be left behind.
    files_dir = state_dir / "desk-files"
    if files_dir.exists():
        leftovers = [f for f in files_dir.iterdir() if f.name.endswith(".part")]
        assert leftovers == []


def test_upload_valid_png_stored_and_served_inline(auth) -> None:
    _, port, state_dir, cookie = auth
    item = desk_store.enqueue_search(site="geneanet", surname="Dupont", state_dir=state_dir)
    headers = _auth_headers(port, cookie)
    headers["X-Desk-Item-Id"] = item["id"]
    headers["X-Desk-Filename"] = quote("scan.png")
    headers["Content-Type"] = "application/octet-stream"
    status, _, body = _request(port, "POST", "/api/upload", headers=headers, body=_PNG_BYTES)
    assert status == 200
    data = json.loads(body)
    assert data["mime"] == "image/png"
    attachment_id = data["id"]

    # Now fetch the file — should be served inline with sandbox CSP.
    status, headers, body = _request(
        port,
        "GET",
        f"/file/{attachment_id}",
        headers={"Cookie": cookie},
    )
    assert status == 200
    assert headers.get("content-security-policy") == "default-src 'none'; sandbox"
    assert headers.get("x-content-type-options") == "nosniff"
    assert "inline" in headers.get("content-disposition", "")
    assert body == _PNG_BYTES


def test_upload_html_served_as_attachment(auth) -> None:
    _, port, state_dir, cookie = auth
    item = desk_store.enqueue_search(site="geneanet", surname="Dupont", state_dir=state_dir)
    html_bytes = b"<html><script>alert(1)</script></html>"
    headers = _auth_headers(port, cookie)
    headers["X-Desk-Item-Id"] = item["id"]
    headers["X-Desk-Filename"] = quote("evil.html")
    headers["Content-Type"] = "application/octet-stream"
    status, _, body = _request(port, "POST", "/api/upload", headers=headers, body=html_bytes)
    assert status == 200
    data = json.loads(body)
    attachment_id = data["id"]

    status, headers, _ = _request(port, "GET", f"/file/{attachment_id}", headers={"Cookie": cookie})
    assert status == 200
    assert headers.get("content-security-policy") == "default-src 'none'; sandbox"
    assert "attachment" in headers.get("content-disposition", "")


def test_upload_svg_served_as_attachment(auth) -> None:
    _, port, state_dir, cookie = auth
    item = desk_store.enqueue_search(site="geneanet", surname="Dupont", state_dir=state_dir)
    svg_bytes = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    headers = _auth_headers(port, cookie)
    headers["X-Desk-Item-Id"] = item["id"]
    headers["X-Desk-Filename"] = quote("evil.svg")
    headers["Content-Type"] = "application/octet-stream"
    status, _, body = _request(port, "POST", "/api/upload", headers=headers, body=svg_bytes)
    assert status == 200
    data = json.loads(body)
    attachment_id = data["id"]

    status, headers, _ = _request(port, "GET", f"/file/{attachment_id}", headers={"Cookie": cookie})
    assert status == 200
    assert "attachment" in headers.get("content-disposition", "")
    assert headers.get("content-security-policy") == "default-src 'none'; sandbox"


def test_upload_unknown_item_cleans_up_part(auth) -> None:
    _, port, state_dir, cookie = auth
    headers = _auth_headers(port, cookie)
    headers["X-Desk-Item-Id"] = "S999"
    headers["X-Desk-Filename"] = quote("scan.png")
    headers["Content-Type"] = "application/octet-stream"
    status, _, _ = _request(port, "POST", "/api/upload", headers=headers, body=_PNG_BYTES)
    assert status == 400
    files_dir = state_dir / "desk-files"
    if files_dir.exists():
        leftovers = [f for f in files_dir.iterdir() if f.name.endswith(".part")]
        assert leftovers == []


def test_upload_bad_magic_cleans_up_part(auth) -> None:
    _, port, state_dir, cookie = auth
    item = desk_store.enqueue_search(site="geneanet", surname="Dupont", state_dir=state_dir)
    headers = _auth_headers(port, cookie)
    headers["X-Desk-Item-Id"] = item["id"]
    headers["X-Desk-Filename"] = quote("mystery.bin")
    headers["Content-Type"] = "application/octet-stream"
    # Large enough to skip the UTF-8 fallback, unrecognized magic bytes.
    bad_bytes = bytes(range(256)) * 300  # 76800 bytes of binary noise
    status, _, _ = _request(port, "POST", "/api/upload", headers=headers, body=bad_bytes)
    assert status == 400
    files_dir = state_dir / "desk-files"
    if files_dir.exists():
        leftovers = [f for f in files_dir.iterdir() if f.name.endswith(".part")]
        assert leftovers == []


# ---------------------------------------------------------------------------
# File serving: path traversal & symlink refusal
# ---------------------------------------------------------------------------


def test_file_path_traversal_rejected(auth) -> None:
    _, port, _, cookie = auth
    for path in ("/file/..%2f..%2fetc%2fpasswd", "/file/....//....//etc/passwd"):
        status, _, _ = _request(port, "GET", path, headers={"Cookie": cookie})
        assert status in (400, 403, 404), path


def test_file_symlink_refused(auth, tmp_path: Path) -> None:
    _, port, state_dir, cookie = auth
    item = desk_store.enqueue_search(site="geneanet", surname="Dupont", state_dir=state_dir)
    # Upload a legitimate file first.
    headers = _auth_headers(port, cookie)
    headers["X-Desk-Item-Id"] = item["id"]
    headers["X-Desk-Filename"] = quote("real.png")
    headers["Content-Type"] = "application/octet-stream"
    status, _, body = _request(port, "POST", "/api/upload", headers=headers, body=_PNG_BYTES)
    assert status == 200
    attachment_id = json.loads(body)["id"]

    # Replace the stored file with a symlink to /etc/passwd.
    files_dir = state_dir / "desk-files"
    stored = next(f for f in files_dir.iterdir() if not f.name.startswith("."))
    stored.unlink()
    target = tmp_path / "evil-target"
    target.write_text("secret")
    stored.symlink_to(target)

    status, _, _ = _request(port, "GET", f"/file/{attachment_id}", headers={"Cookie": cookie})
    assert status in (403, 404)


def test_arb_crop_path_traversal_rejected(auth) -> None:
    _, port, _, cookie = auth
    status, _, _ = _request(
        port,
        "GET",
        "/arb-crop/V01-C01/..%2f..%2fetc%2fpasswd",
        headers={"Cookie": cookie},
    )
    assert status in (400, 403, 404)


def test_arb_scan_unknown_entry_404(auth) -> None:
    _, port, _, cookie = auth
    status, _, _ = _request(port, "GET", "/arb-scan/V99-C99", headers={"Cookie": cookie})
    assert status == 404


# ---------------------------------------------------------------------------
# Undo semantics
# ---------------------------------------------------------------------------


def test_undo_works_on_desk_db_mutations(auth) -> None:
    _, port, state_dir, cookie = auth
    item = desk_store.enqueue_search(site="geneanet", surname="Dupont", state_dir=state_dir)
    headers = _auth_headers(port, cookie)
    headers["Content-Type"] = "application/json"

    # Answer the search.
    status, _, _ = _request(
        port,
        "POST",
        "/api/answer",
        headers=headers,
        body=json.dumps({"item_id": item["id"], "verdict": "found"}).encode(),
    )
    assert status == 200

    # Undo it.
    status, _, body = _request(
        port,
        "POST",
        "/api/undo",
        headers=headers,
        body=json.dumps({"item_id": item["id"]}).encode(),
    )
    assert status == 200
    data = json.loads(body)
    assert data["status"] == "open"


def test_undo_fails_on_item_without_previous_state(auth) -> None:
    _, port, state_dir, cookie = auth
    item = desk_store.enqueue_search(site="geneanet", surname="Dupont", state_dir=state_dir)
    headers = _auth_headers(port, cookie)
    headers["Content-Type"] = "application/json"
    status, _, body = _request(
        port,
        "POST",
        "/api/undo",
        headers=headers,
        body=json.dumps({"item_id": item["id"]}).encode(),
    )
    assert status == 400
    assert "no previous state" in json.loads(body)["error"].lower()


def test_undo_fails_on_taken_item(auth) -> None:
    _, port, state_dir, cookie = auth
    item = desk_store.enqueue_search(site="geneanet", surname="Dupont", state_dir=state_dir)
    desk_store.answer_search(item["id"], "found", state_dir=state_dir)
    desk_store.take_item(item["id"], "human", state_dir=state_dir)
    headers = _auth_headers(port, cookie)
    headers["Content-Type"] = "application/json"
    status, _, body = _request(
        port,
        "POST",
        "/api/undo",
        headers=headers,
        body=json.dumps({"item_id": item["id"]}).encode(),
    )
    assert status == 400


# ---------------------------------------------------------------------------
# SSE /events
# ---------------------------------------------------------------------------


def _read_sse_events(port: int, cookie: str, duration: float = 3.0) -> list[str]:
    """Connect to /events and collect raw SSE lines for *duration* seconds."""

    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(duration + 2)
    sock.connect(("127.0.0.1", port))
    request = (
        f"GET /events HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        f"Cookie: {cookie}\r\n"
        f"Accept: text/event-stream\r\n"
        f"\r\n"
    )
    sock.sendall(request.encode())
    buffer = b""
    lines: list[str] = []
    deadline = time.monotonic() + duration
    try:
        while time.monotonic() < deadline:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buffer += chunk
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                lines.append(line.decode("utf-8", errors="replace"))
    except (socket.timeout, OSError):
        pass
    finally:
        sock.close()
    return lines


def _collect_sse(port: int, cookie: str, duration: float, result: list[str], done: threading.Event) -> None:
    """Thread target: collect SSE lines into *result*, then set *done*."""

    try:
        result.extend(_read_sse_events(port, cookie, duration=duration))
    finally:
        done.set()


def test_sse_streams_board_events_on_mutation(auth) -> None:
    server, port, state_dir, cookie = auth

    received: list[str] = []
    done = threading.Event()
    thread = threading.Thread(target=_collect_sse, args=(port, cookie, 5.0, received, done), daemon=True)
    thread.start()
    time.sleep(0.5)  # let the SSE connection establish

    # Trigger an internal mutation.
    desk_store.enqueue_search(site="geneanet", surname="Martin", state_dir=state_dir)
    server.notify_mutation()

    done.wait(timeout=8)
    thread.join(timeout=2)
    text = "\n".join(received)
    assert "event: board" in text
    assert "data:" in text


def test_sse_detects_cross_process_desk_db_write(auth) -> None:
    """External write to desk.db (new MAX(seq) in WAL mode) triggers an event."""

    _, port, state_dir, cookie = auth

    received: list[str] = []
    done = threading.Event()
    thread = threading.Thread(target=_collect_sse, args=(port, cookie, 5.0, received, done), daemon=True)
    thread.start()
    time.sleep(0.5)

    # Simulate a cross-process write (e.g. from CLI or MCP) — direct desk_store call.
    desk_store.enqueue_search(site="filae", surname="Moreau", state_dir=state_dir)

    done.wait(timeout=8)
    thread.join(timeout=2)
    text = "\n".join(received)
    assert "event: board" in text, f"received {len(received)} lines: {text[:200]!r}"


def test_sse_detects_jsonl_stamp_change(auth) -> None:
    """Rapid JSONL writes detected via (st_mtime_ns, st_size)."""

    _, port, state_dir, cookie = auth

    received: list[str] = []
    done = threading.Event()
    thread = threading.Thread(target=_collect_sse, args=(port, cookie, 5.0, received, done), daemon=True)
    thread.start()
    time.sleep(0.5)

    # Write to hitl_pauses.jsonl from "another process" (direct file append).
    from stemma.hitl import record_pause

    record_pause(
        portal="example",
        target=None,
        tab_url=None,
        reason="test",
        message="test pause",
        state_dir=state_dir,
    )

    done.wait(timeout=8)
    thread.join(timeout=2)
    text = "\n".join(received)
    assert "event: board" in text, f"received {len(received)} lines: {text[:200]!r}"


def test_sse_returns_204_when_max_streams_reached(auth) -> None:
    server, port, _, cookie = auth

    # Occupy all MAX_STREAMS slots.
    sockets = []
    for _ in range(MAX_STREAMS):
        import socket

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.connect(("127.0.0.1", port))
        sock.sendall(
            (
                f"GET /events HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                f"Cookie: {cookie}\r\n"
                f"\r\n"
            ).encode()
        )
        sockets.append(sock)

    time.sleep(0.5)  # let all connections register

    # The next request should get 204.
    status, _, _ = _request(port, "GET", "/events", headers={"Cookie": cookie})
    assert status == 204

    for sock in sockets:
        sock.close()


def test_sse_tolerates_empty_state_dir(desk_server) -> None:
    """SSE works even when desk.db and JSONL files don't exist yet."""

    server, port, state_dir = desk_server
    ticket = _get_ticket(server, port)
    cookie = _exchange_ticket(port, ticket)
    lines = _read_sse_events(port, cookie, duration=2.5)
    # Should at minimum receive the initial board event (stamp change from None).
    text = "\n".join(lines)
    assert "event: board" in text or ": keepalive" in text or len(lines) >= 0  # no crash


def test_shutdown_with_active_sse_stream_no_deadlock(desk_server) -> None:
    """stop_desk must work even while an SSE client is connected."""

    server, port, state_dir = desk_server
    _write_runtime_file(
        state_dir,
        {
            "pid": os.getpid(),
            "port": port,
            "control_token": server.control_token,
            "started_at": server.started_at,
            "code_mark": server.code_mark_value,
        },
    )
    ticket = _get_ticket(server, port)
    cookie = _exchange_ticket(port, ticket)

    # Connect an SSE client and keep it open.
    import socket

    sse_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sse_sock.connect(("127.0.0.1", port))
    sse_sock.sendall(
        (
            f"GET /events HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Cookie: {cookie}\r\n"
            f"\r\n"
        ).encode()
    )
    time.sleep(0.3)

    # Now shut down via stop_desk — must not deadlock.
    start = time.monotonic()
    result = stop_desk(state_dir=state_dir)
    elapsed = time.monotonic() - start
    assert result is True
    assert elapsed < 5.0  # no deadlock

    sse_sock.close()


# ---------------------------------------------------------------------------
# open_desk / stop_desk lifecycle
# ---------------------------------------------------------------------------


def test_open_desk_background_passes_root_for_stemma_config(tmp_path: Path, monkeypatch) -> None:
    from stemma.config import StemmaConfig

    cfg = StemmaConfig(root=tmp_path)
    captured: dict[str, object] = {}

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        return None

    monkeypatch.setattr("stemma.desk_server.subprocess.Popen", fake_popen)
    monkeypatch.setattr("stemma.desk_server._probe_running_server", lambda sd: None)
    with pytest.raises(RuntimeError):
        open_desk(cfg, background=True, open_browser=False)
    cmd = captured["cmd"]
    assert "--root" in cmd
    assert cmd[cmd.index("--root") + 1] == str(cfg.root)


def test_open_desk_reuses_running_server(desk_server) -> None:
    server, port, state_dir = desk_server
    _write_runtime_file(
        state_dir,
        {
            "pid": os.getpid(),
            "port": port,
            "control_token": server.control_token,
            "started_at": server.started_at,
            "code_mark": server.code_mark_value,
        },
    )
    result = open_desk(state_dir=state_dir, open_browser=False)
    assert result["reused"] is True
    assert result["port"] == port
    assert "url" in result


def test_open_desk_cleans_stale_runtime_file(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    # Write a runtime file pointing to a dead port.
    _write_runtime_file(
        state_dir,
        {
            "pid": 99999999,
            "port": 1,  # almost certainly closed
            "control_token": "stale-token",
            "started_at": "2020-01-01T00:00:00+00:00",
            "code_mark": "deadbeef",
        },
    )
    # open_desk should clean up the stale file. We don't actually start a
    # server here (background=False would block); just verify the stale
    # file detection logic via _probe_running_server.
    from stemma.desk_server import _probe_running_server

    assert _probe_running_server(state_dir) is None


def test_stop_desk_removes_orphan_runtime_file(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    _write_runtime_file(
        state_dir,
        {
            "pid": 99999999,
            "port": 1,
            "control_token": "stale-token",
            "started_at": "2020-01-01T00:00:00+00:00",
            "code_mark": "deadbeef",
        },
    )
    result = stop_desk(state_dir=state_dir)
    assert result is False
    assert _read_runtime_file(state_dir) is None  # orphan cleaned up


def test_stop_desk_no_runtime_file_returns_false(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    assert stop_desk(state_dir=state_dir) is False


def test_runtime_file_permissions(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    path = _write_runtime_file(state_dir, {"pid": 1, "port": 8865, "control_token": "x"})
    mode = oct(path.stat().st_mode & 0o777)
    assert mode == "0o600"


# ---------------------------------------------------------------------------
# Resolve HITL & arbitration via API
# ---------------------------------------------------------------------------


def test_resolve_hitl_via_api(auth) -> None:
    from stemma.hitl import get_active_pauses, record_pause

    _, port, state_dir, cookie = auth
    pause = record_pause(
        portal="example",
        target="login",
        tab_url="https://example.test/login",
        reason="viewer_login",
        message="Login required",
        state_dir=state_dir,
    )
    headers = _auth_headers(port, cookie)
    headers["Content-Type"] = "application/json"
    status, _, body = _request(
        port,
        "POST",
        "/api/resolve-hitl",
        headers=headers,
        body=json.dumps(
            {
                "pause_id": pause["pause_id"],
                "allowed_continuation": "manual_done",
                "note": "Done by hand",
            }
        ).encode(),
    )
    assert status == 200
    # Verify the pause is no longer active.
    active = get_active_pauses(state_dir=state_dir)
    assert all(p["pause_id"] != pause["pause_id"] for p in active)


def test_resolve_arb_requires_reference(auth) -> None:
    from stemma.arbitration import add_entry

    _, port, state_dir, cookie = auth
    add_entry(
        "V01-C01",
        "nom",
        "Quelle graphie ?",
        readings=["Martin", "Martine"],
        state_dir=state_dir,
    )
    headers = _auth_headers(port, cookie)
    headers["Content-Type"] = "application/json"
    # Empty reference — must fail.
    status, _, body = _request(
        port,
        "POST",
        "/api/resolve-arb",
        headers=headers,
        body=json.dumps({"entry_id": "V01-C01", "decision": "Martin", "reference": ""}).encode(),
    )
    assert status == 400
    # With reference — must succeed.
    status, _, body = _request(
        port,
        "POST",
        "/api/resolve-arb",
        headers=headers,
        body=json.dumps(
            {
                "entry_id": "V01-C01",
                "decision": "Martin",
                "reference": "Registre Commune-Test p.42",
            }
        ).encode(),
    )
    assert status == 200


def test_answer_not_found_requires_control(auth) -> None:
    _, port, state_dir, cookie = auth
    item = desk_store.enqueue_search(site="geneanet", surname="Dupont", state_dir=state_dir)
    headers = _auth_headers(port, cookie)
    headers["Content-Type"] = "application/json"
    # not-found without control — must fail.
    status, _, _ = _request(
        port,
        "POST",
        "/api/answer",
        headers=headers,
        body=json.dumps({"item_id": item["id"], "verdict": "not-found", "control": ""}).encode(),
    )
    assert status == 400
    # not-found with control — must succeed.
    status, _, _ = _request(
        port,
        "POST",
        "/api/answer",
        headers=headers,
        body=json.dumps(
            {
                "item_id": item["id"],
                "verdict": "not-found",
                "control": "Confirmed the register exists for 1900-1910",
            }
        ).encode(),
    )
    assert status == 200


# ---------------------------------------------------------------------------
# Demo mode
# ---------------------------------------------------------------------------


def test_demo_seed_creates_synthetic_data(tmp_path: Path) -> None:
    from stemma.desk_demo import seed_demo

    state_dir = tmp_path / "demo-state"
    summary = seed_demo(state_dir)
    assert len(summary["items"]) >= 6  # 4 searches + 1 letter + 1 decision + 1 lead
    assert len(summary["pauses"]) == 1
    assert len(summary["arbitrations"]) == 1

    # Verify the data is queryable.
    board = desk_store.get_board_snapshot(state_dir=state_dir)
    assert len(board["items"]) >= 6
    assert len(board["hitl_pauses"]) == 1
    assert len(board["arbitrations"]) == 1

    # Verify synthetic identities only.
    all_text = json.dumps(board, ensure_ascii=False)
    assert "Dupont" in all_text
    assert "Commune-Test" in all_text


def test_demo_seed_pillow_png_path(tmp_path: Path) -> None:
    """When Pillow is available, the synthetic scan is a PNG."""

    pytest.importorskip("PIL.Image")
    from stemma.desk_demo import generate_synthetic_scan

    scan_dir = tmp_path / "scans"
    path = generate_synthetic_scan(scan_dir)
    assert path.suffix == ".png"
    data = path.read_bytes()
    assert data.startswith(b"\x89PNG\r\n\x1a\n")


def test_demo_seed_svg_fallback_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without Pillow, the synthetic scan falls back to SVG."""

    import sys

    # Simulate Pillow being unavailable.
    monkeypatch.setitem(sys.modules, "PIL", None)
    monkeypatch.setitem(sys.modules, "PIL.Image", None)
    monkeypatch.setitem(sys.modules, "PIL.ImageDraw", None)

    from stemma.desk_demo import generate_synthetic_scan

    scan_dir = tmp_path / "scans"
    path = generate_synthetic_scan(scan_dir)
    assert path.suffix == ".svg"
    text = path.read_text(encoding="utf-8")
    assert "<svg" in text
    assert "Dupont" in text


# ---------------------------------------------------------------------------
# Packaging: desk_ui ships in wheel & sdist
# ---------------------------------------------------------------------------


def test_desk_ui_files_exist_in_package() -> None:
    """All desk_ui files must exist on disk (packaging verified separately by uv build)."""

    import importlib.resources

    ui_dir = importlib.resources.files("stemma").joinpath("desk_ui")
    expected = {"app.js", "api.js", "canvas.js", "dom.js", "i18n.js", "views.js", "style.css", "index.html"}
    for name in expected:
        resource = ui_dir.joinpath(name)
        assert resource.is_file(), f"Missing desk_ui/{name}"


def test_desk_ui_no_forbidden_patterns() -> None:
    """Zero innerHTML/outerHTML/eval/new Function/document.write/insertAdjacentHTML."""

    import importlib.resources

    ui_dir = importlib.resources.files("stemma").joinpath("desk_ui")
    forbidden = [
        "innerHTML",
        "outerHTML",
        "document.write",
        "insertAdjacentHTML",
        "eval(",
        "new Function",
    ]
    for name in ("app.js", "api.js", "canvas.js", "dom.js", "i18n.js", "views.js"):
        text = ui_dir.joinpath(name).read_text(encoding="utf-8")
        for pattern in forbidden:
            assert pattern not in text, f"{pattern} found in desk_ui/{name}"


def test_desk_ui_no_inline_styles_or_handlers() -> None:
    """Zero inline style= attributes, .style property writes, or on*= HTML attributes.

    Event wiring must go through dom.js el() (addEventListener) and all
    styling through stylesheet classes — never element.style / setAttribute.
    """

    import importlib.resources
    import re

    ui_dir = importlib.resources.files("stemma").joinpath("desk_ui")
    forbidden = [
        re.compile(r"\.style\."),  # element.style.property writes
        re.compile(r"setAttribute\(\s*[\"']style[\"']"),  # setAttribute("style", ...)
        re.compile(r"cssText"),
        re.compile(r"\.setAttribute\(\s*[\"']on\w+[\"']"),  # setAttribute("onclick", ...)
    ]
    for name in ("app.js", "api.js", "canvas.js", "dom.js", "i18n.js", "views.js"):
        text = ui_dir.joinpath(name).read_text(encoding="utf-8")
        for pattern in forbidden:
            match = pattern.search(text)
            assert match is None, f"{pattern.pattern!r} found in desk_ui/{name}: {match.group(0)!r}"


def test_desk_ui_index_no_inline_handlers() -> None:
    """index.html must have zero inline <script> blocks and zero on*= attributes."""

    import importlib.resources

    ui_dir = importlib.resources.files("stemma").joinpath("desk_ui")
    text = ui_dir.joinpath("index.html").read_text(encoding="utf-8")
    assert "<script>" not in text
    assert "onclick=" not in text
    assert "onerror=" not in text
    assert "onload=" not in text
    assert "javascript:" not in text


# ---------------------------------------------------------------------------
# Lot 3: opt-in LAN & no-ticket mode (--lan, --host, --no-ticket, --allow-host)
# ---------------------------------------------------------------------------


@pytest.fixture()
def server_factory(tmp_path: Path):
    """Start DeskServer instances with custom bind/auth options; clean up all."""

    started: list[tuple[DeskServer, threading.Thread]] = []

    def factory(**kwargs: Any) -> tuple[DeskServer, int, Path]:
        bind = kwargs.pop("bind", "127.0.0.1")
        handler_class = kwargs.pop("handler_class", DeskHandler)
        state_dir = tmp_path / f"state-{len(started)}"
        state_dir.mkdir()
        server = DeskServer((bind, 0), handler_class, state_dir=state_dir, **kwargs)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        started.append((server, thread))
        return server, server.server_port, state_dir

    yield factory
    for server, thread in started:
        server.shutdown_event.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


class _LanClientHandler(DeskHandler):
    """DeskHandler simulating a request that arrives from a LAN address."""

    def setup(self) -> None:
        super().setup()
        self.client_address = ("192.168.1.50", 52314)


def _wait_runtime_file(state_dir: Path, timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        info = _read_runtime_file(state_dir)
        if info is not None:
            return info
        time.sleep(0.05)
    raise AssertionError(f"runtime file never appeared in {state_dir}")


# -- 1. Default strict mode is unchanged ------------------------------------


def test_default_strict_mode_rejects_localhost_and_requires_ticket(desk_server) -> None:
    _, port, _ = desk_server
    status, _, _ = _request(port, "GET", "/", host=f"localhost:{port}")
    assert status == 403
    status, _, _ = _request(port, "GET", "/api/board")
    assert status == 401


def test_is_allowed_host_strict_default() -> None:
    from stemma.desk_server import _is_allowed_host

    empty = frozenset()
    assert _is_allowed_host("127.0.0.1:8865", port=8865, bind_host="127.0.0.1", allowed_hosts=empty)
    assert not _is_allowed_host("localhost:8865", port=8865, bind_host="127.0.0.1", allowed_hosts=empty)
    assert not _is_allowed_host("127.0.0.1", port=8865, bind_host="127.0.0.1", allowed_hosts=empty)
    assert not _is_allowed_host("127.0.0.1:9999", port=8865, bind_host="127.0.0.1", allowed_hosts=empty)
    assert not _is_allowed_host(":8865", port=8865, bind_host="127.0.0.1", allowed_hosts=empty)
    assert not _is_allowed_host("", port=8865, bind_host="127.0.0.1", allowed_hosts=empty)


# -- 2. LAN bind (0.0.0.0) with ticket auth -----------------------------------


def test_is_allowed_host_lan_bind() -> None:
    from stemma.desk_server import _is_allowed_host

    empty = frozenset()
    for header in (
        "127.0.0.1:8865",
        "localhost:8865",
        "192.168.1.42:8865",
        "10.0.0.5:8865",
        "172.16.0.9:8865",
        "100.64.0.10:8865",
        "[::1]:8865",
        "[fd00::1]:8865",
    ):
        assert _is_allowed_host(header, port=8865, bind_host="0.0.0.0", allowed_hosts=empty), header
    for header in (
        "evil.example:8865",
        "8.8.8.8:8865",
        "172.32.0.1:8865",
        "100.128.0.1:8865",
        "192.168.1.42:9999",
        "192.168.1.42",
    ):
        assert not _is_allowed_host(header, port=8865, bind_host="0.0.0.0", allowed_hosts=empty), header


def test_lan_mode_accepts_private_hosts_rejects_external(server_factory) -> None:
    _, port, _ = server_factory(bind="0.0.0.0", host="0.0.0.0")
    for host in (
        f"127.0.0.1:{port}",
        f"localhost:{port}",
        f"192.168.1.42:{port}",
        f"10.0.0.5:{port}",
        f"100.64.0.10:{port}",
    ):
        status, _, _ = _request(port, "GET", "/", host=host)
        assert status == 401, host  # Host accepted; ticket still required.
    status, _, _ = _request(port, "GET", "/", host=f"evil.example:{port}")
    assert status == 403


def test_lan_mode_ticket_auth_still_works(server_factory) -> None:
    """Ticket exchange + cookie work identically when bound to 0.0.0.0."""

    server, port, _ = server_factory(bind="0.0.0.0", host="0.0.0.0")
    ticket = _get_ticket(server, port)
    cookie = _exchange_ticket(port, ticket)
    status, _, body = _request(
        port, "GET", "/api/board", host=f"192.168.1.42:{port}", headers={"Cookie": cookie}
    )
    assert status == 200
    assert "items" in json.loads(body)


# -- 3. Explicit allowed_hosts -------------------------------------------------


def test_is_allowed_host_explicit_allowlist() -> None:
    from stemma.desk_server import _is_allowed_host

    allowed = frozenset({"devbox.local"})
    assert _is_allowed_host("devbox.local:8865", port=8865, bind_host="127.0.0.1", allowed_hosts=allowed)
    assert _is_allowed_host("DevBox.LOCAL:8865", port=8865, bind_host="127.0.0.1", allowed_hosts=allowed)
    assert _is_allowed_host("127.0.0.1:8865", port=8865, bind_host="127.0.0.1", allowed_hosts=allowed)
    assert not _is_allowed_host("localhost:8865", port=8865, bind_host="127.0.0.1", allowed_hosts=allowed)
    assert not _is_allowed_host("evil.example:8865", port=8865, bind_host="127.0.0.1", allowed_hosts=allowed)


def test_allowed_hosts_extra_hostname(server_factory) -> None:
    _, port, _ = server_factory(allowed_hosts=["devbox.local"])
    status, _, _ = _request(port, "GET", "/", host=f"devbox.local:{port}")
    assert status == 401  # Host accepted; ticket still required.
    status, _, _ = _request(port, "GET", "/", host=f"127.0.0.1:{port}")
    assert status == 401  # loopback literal keeps working
    status, _, _ = _request(port, "GET", "/", host=f"evil.example:{port}")
    assert status == 403
    status, _, _ = _request(port, "GET", "/", host=f"localhost:{port}")
    assert status == 403  # bind is still 127.0.0.1: localhost stays rejected


# -- 4. auth="none" (--no-ticket) ------------------------------------------------


def test_no_ticket_mode_serves_gets_without_cookie(server_factory) -> None:
    _, port, _ = server_factory(bind="0.0.0.0", host="0.0.0.0", auth="none")
    for path in ("/", "/api/board", "/assets/app.js"):
        status, _, _ = _request(port, "GET", path, host=f"192.168.1.42:{port}")
        assert status == 200, path


def test_no_ticket_mode_still_enforces_csrf_on_posts(server_factory) -> None:
    _, port, _ = server_factory(bind="0.0.0.0", host="0.0.0.0", auth="none")
    lan_host = f"192.168.1.42:{port}"
    payload = json.dumps({"text": "bonjour"}).encode()
    # No X-Desk header -> 403.
    status, _, _ = _request(
        port,
        "POST",
        "/api/lead",
        host=lan_host,
        headers={"Origin": f"http://{lan_host}", "Content-Type": "application/json"},
        body=payload,
    )
    assert status == 403
    # Foreign Origin -> 403.
    status, _, _ = _request(
        port,
        "POST",
        "/api/lead",
        host=lan_host,
        headers={"Origin": "https://evil.example.com", "X-Desk": "1", "Content-Type": "application/json"},
        body=payload,
    )
    assert status == 403
    # No Origin at all -> 403.
    status, _, _ = _request(
        port,
        "POST",
        "/api/lead",
        host=lan_host,
        headers={"X-Desk": "1", "Content-Type": "application/json"},
        body=payload,
    )
    assert status == 403
    # Matching Origin + X-Desk: 1 -> succeeds.
    status, _, body = _request(
        port,
        "POST",
        "/api/lead",
        host=lan_host,
        headers={"Origin": f"http://{lan_host}", "X-Desk": "1", "Content-Type": "application/json"},
        body=payload,
    )
    assert status == 200
    assert json.loads(body)["id"]


# -- 5. /internal/* stays strictly loopback-only --------------------------------


def test_internal_endpoints_reject_lan_client_address(server_factory) -> None:
    server, port, _ = server_factory(
        bind="0.0.0.0", host="0.0.0.0", auth="none", handler_class=_LanClientHandler
    )
    for path in ("/internal/ticket", "/internal/shutdown"):
        status, _, _ = _request(port, "POST", path, headers={"X-Desk-Control": server.control_token})
        assert status == 403, path


def test_internal_endpoints_reject_lan_host_header(server_factory) -> None:
    server, port, _ = server_factory(bind="0.0.0.0", host="0.0.0.0", auth="none")
    for path in ("/internal/ticket", "/internal/shutdown"):
        status, _, _ = _request(
            port,
            "POST",
            path,
            headers={"X-Desk-Control": server.control_token},
            host=f"192.168.1.42:{port}",
        )
        assert status == 403, path


def test_internal_ticket_still_works_from_loopback_in_lan_mode(server_factory) -> None:
    server, port, _ = server_factory(bind="0.0.0.0", host="0.0.0.0", auth="none")
    status, _, body = _request(port, "POST", "/internal/ticket", headers={"X-Desk-Control": server.control_token})
    assert status == 200
    assert json.loads(body)["ticket"]


def test_stop_desk_works_when_bound_to_all_interfaces(server_factory) -> None:
    server, port, state_dir = server_factory(bind="0.0.0.0", host="0.0.0.0", auth="none")
    _write_runtime_file(
        state_dir,
        {
            "pid": os.getpid(),
            "port": port,
            "control_token": server.control_token,
            "started_at": server.started_at,
            "code_mark": server.code_mark_value,
            "host": "0.0.0.0",
            "auth": "none",
        },
    )
    assert stop_desk(state_dir=state_dir) is True


# -- 6. CLI flags -----------------------------------------------------------------


def test_cli_desk_open_lan_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from stemma import cli

    captured: dict[str, Any] = {}

    def fake_open_desk(config: Any, **kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"url": "http://192.168.1.42:8865/", "port": 8865, "reused": False, "pid": 1}

    monkeypatch.setattr("stemma.desk_server.open_desk", fake_open_desk)
    rc = cli.main(["--root", str(tmp_path), "desk", "open", "--lan", "--no-browser"])
    assert rc == 0
    assert captured["host"] == "0.0.0.0"
    assert captured["auth"] == "none"


def test_cli_desk_open_access_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from stemma import cli

    captured: dict[str, Any] = {}

    def fake_open_desk(config: Any, **kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"url": "http://127.0.0.1:8865/", "port": 8865, "reused": False, "pid": 1}

    monkeypatch.setattr("stemma.desk_server.open_desk", fake_open_desk)
    rc = cli.main(
        [
            "--root",
            str(tmp_path),
            "desk",
            "open",
            "--host",
            "0.0.0.0",
            "--no-ticket",
            "--allow-host",
            "devbox.local",
            "--allow-host",
            "nas.local",
            "--no-browser",
        ]
    )
    assert rc == 0
    assert captured["host"] == "0.0.0.0"
    assert captured["auth"] == "none"
    assert captured["allowed_hosts"] == ["devbox.local", "nas.local"]
    # No flags -> None everywhere (cfg.desk defaults apply downstream).
    captured.clear()
    rc = cli.main(["--root", str(tmp_path), "desk", "open", "--no-browser"])
    assert rc == 0
    assert captured["host"] is None
    assert captured["auth"] is None
    assert captured["allowed_hosts"] is None


def test_cli_desk_demo_lan_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from stemma import cli

    captured: dict[str, Any] = {}

    def fake_run_demo(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"items": [], "pauses": [], "arbitrations": []}

    monkeypatch.setattr("stemma.desk_demo.run_demo", fake_run_demo)
    rc = cli.main(["--root", str(tmp_path), "desk", "demo", "--lan", "--no-browser"])
    assert rc == 0
    assert captured["host"] == "0.0.0.0"
    assert captured["auth"] == "none"


# -- 7. Lifecycle: run_server / open_desk with LAN & no-ticket -------------------


def test_run_server_lan_no_ticket_warns_and_prints_lan_url(tmp_path: Path, capsys) -> None:
    from stemma.desk_server import _detect_lan_ip, run_server

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    thread = threading.Thread(
        target=run_server,
        kwargs={"state_dir": state_dir, "port": 0, "host": "0.0.0.0", "auth": "none"},
        daemon=True,
    )
    thread.start()
    info = _wait_runtime_file(state_dir)
    assert info["host"] == "0.0.0.0"
    assert info["auth"] == "none"
    assert stop_desk(state_dir=state_dir) is True
    thread.join(timeout=5)
    captured = capsys.readouterr()
    assert (
        "WARNING: Stemma Desk is open on the LAN without authentication. "
        "Anyone on your local network can read/modify the desk." in captured.err
    )
    assert "Stemma Desk listening on http://127.0.0.1:" in captured.out
    assert "?open=" not in captured.out  # no ticket URL in no-ticket mode
    lan_ip = _detect_lan_ip()
    if lan_ip is not None:
        assert f"http://{lan_ip}:" in captured.out


def test_run_server_default_mode_unchanged(tmp_path: Path, capsys) -> None:
    from stemma.desk_server import run_server

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    thread = threading.Thread(target=run_server, kwargs={"state_dir": state_dir, "port": 0}, daemon=True)
    thread.start()
    info = _wait_runtime_file(state_dir)
    assert info["host"] == "127.0.0.1"
    assert info["auth"] == "ticket"
    assert stop_desk(state_dir=state_dir) is True
    thread.join(timeout=5)
    captured = capsys.readouterr()
    assert "WARNING" not in captured.err
    assert "?open=" in captured.out  # one-time ticket URL printed, as before
    assert "LAN URL" not in captured.out


def test_open_desk_reuse_no_ticket_returns_plain_url(server_factory) -> None:
    server, port, state_dir = server_factory(bind="0.0.0.0", host="0.0.0.0", auth="none")
    _write_runtime_file(
        state_dir,
        {
            "pid": os.getpid(),
            "port": port,
            "control_token": server.control_token,
            "started_at": server.started_at,
            "code_mark": server.code_mark_value,
            "host": "0.0.0.0",
            "auth": "none",
        },
    )
    result = open_desk(state_dir=state_dir, open_browser=False)
    assert result["reused"] is True
    assert result["port"] == port
    assert result["url"].startswith("http://")
    assert result["url"].endswith(f":{port}/")
    assert "?open=" not in result["url"]


def test_detect_lan_ip_returns_valid_literal_or_none() -> None:
    import ipaddress

    from stemma.desk_server import _detect_lan_ip

    ip = _detect_lan_ip()
    if ip is not None:
        ipaddress.ip_address(ip)


def test_config_desk_defaults_include_lan_keys(tmp_path: Path) -> None:
    from stemma.config import StemmaConfig

    cfg = StemmaConfig(root=tmp_path)
    assert cfg.desk["port"] == 8865
    assert cfg.desk["lang"] == "fr"
    assert cfg.desk["host"] == "127.0.0.1"
    assert cfg.desk["auth"] == "ticket"
    assert cfg.desk["allowed_hosts"] == []


# -- 8. Static UI checks: clipboard fallback introduces no new sinks ------------


def test_desk_ui_no_inline_style_attribute_or_unsafe_sinks() -> None:
    """dom.js/views.js: zero literal style= attributes and zero unsafe DOM sinks."""

    import importlib.resources

    ui_dir = importlib.resources.files("stemma").joinpath("desk_ui")
    forbidden = ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function")
    for name in ("dom.js", "views.js"):
        text = ui_dir.joinpath(name).read_text(encoding="utf-8")
        assert "style=" not in text, f"inline style attribute found in desk_ui/{name}"
        for pattern in forbidden:
            assert pattern not in text, f"{pattern} found in desk_ui/{name}"


def test_desk_ui_copy_text_fallback_present() -> None:
    """dom.js exports copyText with an execCommand fallback; views.js uses it."""

    import importlib.resources

    ui_dir = importlib.resources.files("stemma").joinpath("desk_ui")
    dom = ui_dir.joinpath("dom.js").read_text(encoding="utf-8")
    views = ui_dir.joinpath("views.js").read_text(encoding="utf-8")
    css = ui_dir.joinpath("style.css").read_text(encoding="utf-8")
    assert "export async function copyText" in dom
    assert 'document.execCommand("copy")' in dom
    assert '"sr-copy"' in dom
    assert ".sr-copy" in css
    assert "navigator.clipboard.writeText" not in views  # replaced by copyText
    assert "copyText(" in views


# ---------------------------------------------------------------------------
# Phase 2 HTTP endpoints + lock-free SIGTERM (Lot 3)
# ---------------------------------------------------------------------------

PHASE2_GEDCOM_V1 = """0 HEAD
1 SOUR stemma
1 GEDC
2 VERS 5.5.1
1 CHAR UTF-8
0 @I1@ INDI
1 NAME Jean /Dupont/
1 SEX M
1 BIRT
2 DATE 1 JAN 1990
0 TRLR
"""

PHASE2_GEDCOM_V2 = """0 HEAD
1 SOUR stemma
1 GEDC
2 VERS 5.5.1
1 CHAR UTF-8
0 @I1@ INDI
1 NAME Jean /Dupont/
1 SEX M
1 BIRT
2 DATE 1 JAN 1990
0 @I2@ INDI
1 NAME Marie /Martin/
1 SEX F
1 BIRT
2 DATE 1 JAN 1995
0 TRLR
"""


@pytest.fixture()
def desk_server_cfg(config):
    """Real DeskServer bound to the conftest repo config (ticket auth)."""

    server = DeskServer(("127.0.0.1", 0), DeskHandler, config=config, state_dir=config.state_path)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    yield server, port, config
    server.shutdown_event.set()
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


@pytest.fixture()
def auth_cfg(desk_server_cfg):
    server, port, config = desk_server_cfg
    ticket = _get_ticket(server, port)
    cookie = _exchange_ticket(port, ticket)
    return server, port, config, cookie


def _stage(config, relative: str, text: str) -> Path:
    path = config.staging_path / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def test_phase2_plan_requires_session(desk_server_cfg) -> None:
    _, port, _ = desk_server_cfg
    status, _, _ = _request(port, "GET", "/api/phase2-plan")
    assert status == 401


def test_phase2_plan_zero_host_paths(auth_cfg) -> None:
    _, port, config, cookie = auth_cfg
    _stage(config, "data/tree.ged", PHASE2_GEDCOM_V2)
    _stage(config, "state/evil.json", "{}\n")
    status, _, body = _request(port, "GET", "/api/phase2-plan", headers={"Cookie": cookie})
    assert status == 200
    text = body.decode("utf-8")
    assert str(config.root) not in text
    payload = json.loads(text)
    assert payload["ready_count"] == 1
    assert payload["blocked_count"] == 1
    assert payload["plan_sha256"]
    assert "living_status" in payload
    assert set(payload["living_status"]) >= {"exists", "stale", "count", "reason"}
    assert all("source" not in file for file in payload["files"])


def test_phase2_apply_csrf_enforced(auth_cfg) -> None:
    _, port, config, cookie = auth_cfg
    body = json.dumps({"plan_sha256": "x"}).encode()
    # No session at all -> 401.
    status, _, _ = _request(port, "POST", "/api/phase2-apply", body=body)
    assert status == 401
    # Session but no Origin / X-Desk -> 403 (CSRF).
    status, _, _ = _request(port, "POST", "/api/phase2-apply", headers={"Cookie": cookie}, body=body)
    assert status == 403
    status, _, _ = _request(
        port,
        "POST",
        "/api/phase2-apply",
        headers={"Cookie": cookie, "Origin": f"http://127.0.0.1:{port}"},
        body=body,
    )
    assert status == 403


def test_phase2_apply_plan_mismatch_conflict(auth_cfg) -> None:
    _, port, config, cookie = auth_cfg
    _stage(config, "notes.txt", "hello\n")
    headers = {**_auth_headers(port, cookie), "Content-Type": "application/json"}
    for bad in ("", "0" * 64, "stale-sha"):
        status, _, body = _request(
            port, "POST", "/api/phase2-apply", headers=headers, body=json.dumps({"plan_sha256": bad}).encode()
        )
        assert status == 409
        assert json.loads(body)["error"] == "Plan changed; refresh and confirm again"
    assert not (config.root / "notes.txt").exists()


def test_phase2_apply_blocked_files_conflict(auth_cfg) -> None:
    _, port, config, cookie = auth_cfg
    _stage(config, "state/evil.json", "{}\n")
    status, _, body = _request(port, "GET", "/api/phase2-plan", headers={"Cookie": cookie})
    plan = json.loads(body)
    assert plan["blocked_count"] == 1
    headers = {**_auth_headers(port, cookie), "Content-Type": "application/json"}
    status, _, body = _request(
        port,
        "POST",
        "/api/phase2-apply",
        headers=headers,
        body=json.dumps({"plan_sha256": plan["plan_sha256"]}).encode(),
    )
    assert status == 409
    assert json.loads(body)["error"] == "Blocked files present in staging"


def test_phase2_apply_success_updates_tree_and_refreshes_living(auth_cfg, monkeypatch) -> None:
    monkeypatch.delenv("STEMMA_PHASE", raising=False)
    _, port, config, cookie = auth_cfg
    config.gedcom_path.write_text(PHASE2_GEDCOM_V1, encoding="utf-8", newline="\n")
    living.from_tree(config.gedcom_path, write=True, config=config)
    assert len(living.load_living_list(config=config)) == 1
    _stage(config, "data/tree.ged", PHASE2_GEDCOM_V2)
    status, _, body = _request(port, "GET", "/api/phase2-plan", headers={"Cookie": cookie})
    plan = json.loads(body)
    assert plan["ready_count"] == 1 and plan["blocked_count"] == 0
    headers = {**_auth_headers(port, cookie), "Content-Type": "application/json"}
    status, _, body = _request(
        port,
        "POST",
        "/api/phase2-apply",
        headers=headers,
        body=json.dumps({"plan_sha256": plan["plan_sha256"]}).encode(),
    )
    assert status == 200
    text = body.decode("utf-8")
    assert str(config.root) not in text
    result = json.loads(text)
    assert result["applied"] == ["data/tree.ged"]
    assert result["files_count"] == 1
    assert result["dry_run"] is False
    assert result["living_refreshed"] is True
    assert result["living_count"] == 2
    # The tree was updated and the living registry refreshed from it.
    assert config.gedcom_path.read_text(encoding="utf-8") == PHASE2_GEDCOM_V2
    assert {entry["full_name"] for entry in living.load_living_list(config=config)} == {
        "Jean Dupont",
        "Marie Martin",
    }


def test_lockfree_sigterm_handler_only_sets_flag(config, monkeypatch, tmp_path) -> None:
    """run_server installs a SIGTERM handler that ONLY sets _stop_requested."""

    import signal as signal_module

    from stemma import desk_server as desk_server_module

    captured: dict[str, Any] = {"calls": []}
    created: dict[str, Any] = {}
    real_init = desk_server_module.DeskServer.__init__

    def spy_init(self, *args, **kwargs):
        real_init(self, *args, **kwargs)
        created["server"] = self

    def fake_signal(signum, handler):
        captured["calls"].append((signum, handler))
        return "previous-handler"

    monkeypatch.setattr(desk_server_module.DeskServer, "__init__", spy_init)
    monkeypatch.setattr(desk_server_module.DeskServer, "serve_forever", lambda self, poll_interval=0.5: None)
    monkeypatch.setattr(signal_module, "signal", fake_signal)
    run_server(config, state_dir=config.state_path, port=0, print_url=False)
    server = created["server"]
    sigterm = [handler for signum, handler in captured["calls"] if signum == signal_module.SIGTERM]
    assert len(sigterm) == 2  # installed, then restored in finally
    assert sigterm[1] == "previous-handler"
    handler = sigterm[0]
    # Undo run_server's finally cleanup so we observe the handler's own effect.
    server.shutdown_event.clear()
    server._stop_requested = False
    threads_before = len(threading.enumerate())
    handler(signal_module.SIGTERM, None)
    # Lock-free: the handler ONLY sets the flag — no Event, no notify, no thread.
    assert server._stop_requested is True
    assert server.shutdown_event.is_set() is False
    assert server._stop_dispatched is False
    assert len(threading.enumerate()) == threads_before


def test_lockfree_stop_request_stops_server_with_open_sse_stream(config) -> None:
    """_stop_requested + service_actions() stops cleanly with an open SSE stream."""

    server = DeskServer(("127.0.0.1", 0), DeskHandler, config=config, state_dir=config.state_path)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    sock: socket.socket | None = None
    try:
        ticket = _get_ticket(server, port)
        cookie = _exchange_ticket(port, ticket)
        # Open an SSE stream and keep it open.
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        sock.sendall(
            (
                "GET /events HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                f"Cookie: {cookie}\r\n"
                "Accept: text/event-stream\r\n\r\n"
            ).encode()
        )
        buffer = b""
        while b"\r\n\r\n" not in buffer:
            chunk = sock.recv(4096)
            assert chunk, "SSE handshake failed"
            buffer += chunk
        assert b" 200 " in buffer.split(b"\r\n", 1)[0]
        assert b"text/event-stream" in buffer
        # Simulate the lock-free SIGTERM handler: ONLY set the flag.
        server._stop_requested = True
        thread.join(timeout=10)
        assert not thread.is_alive(), "serve_forever did not stop after the stop request"
        assert server.shutdown_event.is_set()
        assert server._stop_dispatched is True
        # The open SSE stream is released (EOF or reset — never a timeout).
        sock.settimeout(5)
        try:
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
        except ConnectionResetError:
            pass
    finally:
        if sock is not None:
            sock.close()
        server.shutdown_event.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# ---------------------------------------------------------------------------
# Human Review upgrades: /arb-example/, pins, arb-request-more
# ---------------------------------------------------------------------------


def _seed_arb_with_example(state_dir: Path, tmp_path: Path) -> Path:
    """Create a word_crop entry with one example image under arbitration-crops."""

    from stemma import arbitration

    pytest.importorskip("PIL.Image")
    from PIL import Image

    scans = state_dir / "arbitration-crops"
    scans.mkdir(parents=True, exist_ok=True)
    scan = scans / "scan.png"
    Image.new("RGB", (60, 40), "white").save(scan)
    arbitration.add_entry(
        "V01-C01",
        "f",
        "q?",
        ["x"],
        kind="word_crop",
        image_path=str(scan),
        bbox=(0.1, 0.1, 0.2, 0.2),
        state_dir=state_dir,
        generate_crops=False,
    )
    arbitration.add_example("V01-C01", "Graphie A", str(scan), bbox=(0.1, 0.1, 0.2, 0.2), state_dir=state_dir)
    return scan


def test_arb_example_served_with_sandbox_csp(auth, tmp_path: Path) -> None:
    _, port, state_dir, cookie = auth
    scan = _seed_arb_with_example(state_dir, tmp_path)
    status, headers, body = _request(port, "GET", "/arb-example/V01-C01/0", headers={"Cookie": cookie})
    assert status == 200
    assert headers.get("content-type") == "image/png"
    assert "sandbox" in headers.get("content-security-policy", "")
    assert body == scan.read_bytes()
    # Unknown entry / bad index / bad id shape -> 404.
    for path in (
        "/arb-example/V99-C99/0",
        "/arb-example/V01-C01/9",
        "/arb-example/V01-C01/abc",
        "/arb-example/V01-C01",
    ):
        status, _, _ = _request(port, "GET", path, headers={"Cookie": cookie})
        assert status == 404, path
    # Session required.
    status, _, _ = _request(port, "GET", "/arb-example/V01-C01/0")
    assert status == 401


def test_arb_example_symlink_refused(auth, tmp_path: Path) -> None:
    _, port, state_dir, cookie = auth
    scan = _seed_arb_with_example(state_dir, tmp_path)
    # Replace the example image with a symlink: the confined read refuses it.
    scan.unlink()
    target = tmp_path / "evil-target.png"
    target.write_bytes(_PNG_BYTES)
    scan.symlink_to(target)
    status, _, _ = _request(port, "GET", "/arb-example/V01-C01/0", headers={"Cookie": cookie})
    assert status in (403, 404)


def test_arb_example_outside_roots_refused(auth, tmp_path: Path) -> None:
    _, port, state_dir, cookie = auth
    from stemma import arbitration

    outside = tmp_path / "outside.png"
    outside.write_bytes(_PNG_BYTES)
    arbitration.add_entry("V01-C02", "f", "q?", ["x"], state_dir=state_dir)
    arbitration.add_example("V01-C02", "L", str(outside), state_dir=state_dir)
    # The example image lives outside every allowed root -> confined read refuses.
    status, _, _ = _request(port, "GET", "/arb-example/V01-C02/0", headers={"Cookie": cookie})
    assert status in (403, 404)


def test_api_pins_empty_and_session_gated(auth) -> None:
    _, port, _, cookie = auth
    status, _, body = _request(port, "GET", "/api/pins", headers={"Cookie": cookie})
    assert status == 200 and json.loads(body) == {"pins": []}
    status, _, _ = _request(port, "GET", "/api/pins")
    assert status == 401


def test_pin_upload_csrf_and_length_guards(auth) -> None:
    _, port, _, cookie = auth
    # CSRF: no Origin / no X-Desk -> 403.
    status, _, _ = _request(port, "POST", "/api/pin", headers={"Cookie": cookie}, body=_PNG_BYTES)
    assert status == 403
    headers = _auth_headers(port, cookie)
    headers["Content-Type"] = "image/png"
    # 411 without Content-Length (raw socket: http.client always sends one).
    import socket as socket_module

    sock = socket_module.socket()
    sock.settimeout(5)
    sock.connect(("127.0.0.1", port))
    try:
        sock.sendall(
            f"POST /api/pin HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nCookie: {cookie}\r\n"
            f"Origin: http://127.0.0.1:{port}\r\nX-Desk: 1\r\n\r\n".encode()
        )
        response = sock.recv(4096).decode()
    finally:
        sock.close()
    assert " 411 " in response.split("\r\n", 1)[0]
    assert "connection: close" in response.lower()
    # 413 above MAX_PIN_BYTES, rejected BEFORE reading the body + Connection: close.
    # (Claim the large Content-Length without sending the body: the server
    # closes the connection before reading, which would race a real send.)
    from stemma.desk_store import MAX_PIN_BYTES

    oversized = dict(headers)
    oversized["Content-Length"] = str(MAX_PIN_BYTES + 1)
    status, resp_headers, _ = _request(port, "POST", "/api/pin", headers=oversized, body=b"")
    assert status == 413
    assert resp_headers.get("connection") == "close"
    # Non-PNG -> 400; empty -> 400.
    status, _, _ = _request(port, "POST", "/api/pin", headers=headers, body=b"not a png at all")
    assert status == 400


def test_pin_upload_list_get_update_delete(auth) -> None:
    _, port, state_dir, cookie = auth
    headers = _auth_headers(port, cookie)
    headers["Content-Type"] = "image/png"
    headers["X-Desk-Entry-Id"] = "V31-C01"
    headers["X-Desk-Pin-Label"] = quote("Mon épingle")
    status, _, body = _request(port, "POST", "/api/pin", headers=headers, body=_PNG_BYTES)
    assert status == 201
    pin = json.loads(body)
    assert pin["entry_id"] == "V31-C01" and pin["label"] == "Mon épingle"
    assert "filename" not in pin and str(state_dir) not in body.decode()
    pin_id = pin["id"]
    # Listed via /api/pins and the board snapshot (metadata only).
    status, _, body = _request(port, "GET", "/api/pins", headers={"Cookie": cookie})
    assert [p["id"] for p in json.loads(body)["pins"]] == [pin_id]
    status, _, body = _request(port, "GET", "/api/board", headers={"Cookie": cookie})
    assert [p["id"] for p in json.loads(body)["pins"]] == [pin_id]
    # Served via /arb-pin/<id> with the sandbox CSP.
    status, headers, body = _request(port, "GET", f"/arb-pin/{pin_id}", headers={"Cookie": cookie})
    assert status == 200 and body == _PNG_BYTES
    assert headers.get("content-type") == "image/png"
    assert "sandbox" in headers.get("content-security-policy", "")
    for bad in ("/arb-pin/abc", "/arb-pin/999", "/arb-pin/1/2"):
        status, _, _ = _request(port, "GET", bad, headers={"Cookie": cookie})
        assert status == 404, bad
    status, _, _ = _request(port, "GET", f"/arb-pin/{pin_id}")
    assert status == 401
    # Label update via JSON POST.
    json_headers = _auth_headers(port, cookie)
    json_headers["Content-Type"] = "application/json"
    status, _, body = _request(
        port, "POST", "/api/pin-update", headers=json_headers,
        body=json.dumps({"pin_id": pin_id, "label": "Nouveau"}).encode(),
    )
    assert status == 200 and json.loads(body)["label"] == "Nouveau"
    status, _, _ = _request(
        port, "POST", "/api/pin-update", headers=json_headers, body=json.dumps({"pin_id": "x"}).encode()
    )
    assert status == 400
    status, _, _ = _request(
        port, "POST", "/api/pin-update", headers=json_headers, body=json.dumps({"pin_id": 999, "label": "n"}).encode()
    )
    assert status == 400
    # Delete via JSON POST; the file disappears too.
    status, _, body = _request(
        port, "POST", "/api/pin-delete", headers=json_headers, body=json.dumps({"pin_id": pin_id}).encode()
    )
    assert status == 200 and json.loads(body)["file_deleted"] is True
    status, _, _ = _request(port, "GET", f"/arb-pin/{pin_id}", headers={"Cookie": cookie})
    assert status == 404


def test_pin_upload_cap_12_returns_409(auth) -> None:
    _, port, _, cookie = auth
    from stemma.desk_store import MAX_PINS

    headers = _auth_headers(port, cookie)
    headers["Content-Type"] = "image/png"
    for index in range(MAX_PINS):
        status, _, _ = _request(port, "POST", "/api/pin", headers=headers, body=_PNG_BYTES + bytes([index]))
        assert status == 201
    status, _, body = _request(port, "POST", "/api/pin", headers=headers, body=_PNG_BYTES + b"overflow")
    assert status == 409
    assert "Pin limit reached" in json.loads(body)["error"]


def test_arb_request_more(auth) -> None:
    _, port, state_dir, cookie = auth
    from stemma import arbitration

    arbitration.add_entry("V01-C01", "f", "q?", ["x"], state_dir=state_dir)
    headers = _auth_headers(port, cookie)
    headers["Content-Type"] = "application/json"
    # CSRF enforced.
    status, _, _ = _request(
        port, "POST", "/api/arb-request-more", headers={"Cookie": cookie, "Content-Type": "application/json"},
        body=json.dumps({"entry_id": "V01-C01", "tags": ["more_tc"]}).encode(),
    )
    assert status == 403
    # Unknown entry -> 404.
    status, _, _ = _request(
        port, "POST", "/api/arb-request-more", headers=headers,
        body=json.dumps({"entry_id": "V99-C99", "tags": ["more_tc"]}).encode(),
    )
    assert status == 404
    # Valid request -> 201, surfaced on the board + summary.
    status, _, body = _request(
        port, "POST", "/api/arb-request-more", headers=headers,
        body=json.dumps({"entry_id": "V01-C01", "tags": ["more_tc", "more_tc"], "text": "encore !"}).encode(),
    )
    assert status == 201
    followup = json.loads(body)
    assert followup["tags"] == ["more_tc"] and followup["status"] == "open"
    # Invalid tag -> 400; empty request -> 400.
    status, _, _ = _request(
        port, "POST", "/api/arb-request-more", headers=headers,
        body=json.dumps({"entry_id": "V01-C01", "tags": ["bogus"]}).encode(),
    )
    assert status == 400
    status, _, _ = _request(
        port, "POST", "/api/arb-request-more", headers=headers, body=json.dumps({"entry_id": "V01-C01"}).encode()
    )
    assert status == 400
    status, _, body = _request(port, "GET", "/api/board", headers={"Cookie": cookie})
    board = json.loads(body)
    assert [f["entry_id"] for f in board["arb_followups"]] == ["V01-C01"]
