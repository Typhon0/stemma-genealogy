"""Regression tests for the v4.2.1 pre-v3.0 fixes.

Covers the CDP page-session bridge (cdp.mjs + cdp.py), the vision_transcribe
crop collision/reuse and double-preprocessing fixes, and the hardened
_agy_dispatch command construction.  The CDP tests run the real Node bridge
against an inline zero-dependency mock WebSocket server on localhost only.
"""

from __future__ import annotations

import base64
import io
import json
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from stemma import vision
from stemma.connectors.cdp import CDPClient, CDPError
from stemma.imaging import crop_sidecar_status, enhance_crop
from stemma.vision import VisionError, VisionResponseError, vision_transcribe

CDP_SCRIPT = Path(__file__).resolve().parent.parent / "stemma" / "connectors" / "_cdp" / "cdp.mjs"
NODE = shutil.which("node")

# Inline zero-dependency mock: a minimal WebSocket server (handshake + frame
# codec) that also serves scripted HTTP routes, so the bridge's in-page
# `fetch` expressions execute for real against localhost.  Every received
# CDP message is appended to a JSONL log the tests can assert on.
MOCK_CDP_SERVER_JS = r"""
import http from "node:http";
import crypto from "node:crypto";
import fs from "node:fs";

const logPath = process.argv[2];
const script = JSON.parse(process.argv[3]);
const targetInfos = script.targetInfos || [];
const sessionId = script.sessionId || "mock-session-1";
const routes = script.routes || {};

function log(entry) {
  fs.appendFileSync(logPath, JSON.stringify(entry) + "\n");
}

function sendFrame(socket, opcode, payload) {
  const length = payload.length;
  let header;
  if (length < 126) {
    header = Buffer.from([0x80 | opcode, length]);
  } else if (length < 65536) {
    header = Buffer.alloc(4);
    header[0] = 0x80 | opcode;
    header[1] = 126;
    header.writeUInt16BE(length, 2);
  } else {
    header = Buffer.alloc(10);
    header[0] = 0x80 | opcode;
    header[1] = 127;
    header.writeBigUInt64BE(BigInt(length), 2);
  }
  socket.write(Buffer.concat([header, payload]));
}

function parseFrames(buffer) {
  const frames = [];
  let offset = 0;
  while (true) {
    if (buffer.length - offset < 2) break;
    const b0 = buffer[offset];
    const b1 = buffer[offset + 1];
    const fin = (b0 & 0x80) !== 0;
    const opcode = b0 & 0x0f;
    const masked = (b1 & 0x80) !== 0;
    let length = b1 & 0x7f;
    let cursor = offset + 2;
    if (length === 126) {
      if (buffer.length - cursor < 2) break;
      length = buffer.readUInt16BE(cursor);
      cursor += 2;
    } else if (length === 127) {
      if (buffer.length - cursor < 8) break;
      length = Number(buffer.readBigUInt64BE(cursor));
      cursor += 8;
    }
    let mask = null;
    if (masked) {
      if (buffer.length - cursor < 4) break;
      mask = buffer.subarray(cursor, cursor + 4);
      cursor += 4;
    }
    if (buffer.length - cursor < length) break;
    let payload = buffer.subarray(cursor, cursor + length);
    if (mask) {
      const unmasked = Buffer.alloc(length);
      for (let i = 0; i < length; i++) unmasked[i] = payload[i] ^ mask[i % 4];
      payload = unmasked;
    }
    frames.push({ fin, opcode, payload });
    offset = cursor + length;
  }
  return { frames, rest: buffer.subarray(offset) };
}

async function handleMessage(message) {
  const { id, method, params = {} } = message;
  if (method === "Target.getTargets") {
    return { id, result: { targetInfos } };
  }
  if (method === "Target.attachToTarget") {
    return { id, result: { sessionId } };
  }
  if (method === "Target.detachFromTarget") {
    return { id, result: {} };
  }
  if (method === "Browser.getVersion") {
    return { id, result: { product: "MockBrowser/1.0", protocolVersion: "1.3", userAgent: "mock" } };
  }
  if (method === "Page.enable") {
    return { id, result: {} };
  }
  if (method === "Page.navigate") {
    return { id, result: { frameId: "mock-frame", loaderId: "mock-loader" } };
  }
  if (method === "Runtime.evaluate") {
    try {
      const value = await (0, eval)(params.expression);
      return {
        id,
        result: {
          result: { type: value === null ? "object" : typeof value, value: value === undefined ? null : value },
        },
      };
    } catch (error) {
      return {
        id,
        result: {
          result: { type: "object", subtype: "error" },
          exceptionDetails: { text: String((error && error.stack) || error) },
        },
      };
    }
  }
  return { id, error: { code: -32601, message: `Unknown method: ${method}` } };
}

const server = http.createServer((req, res) => {
  const path = (req.url || "").split("?")[0];
  const route = routes[path];
  if (!route) {
    res.writeHead(404, { "Content-Type": "text/plain" });
    res.end("not found");
    return;
  }
  const headers = { "Content-Type": route.content_type || "application/octet-stream", ...(route.headers || {}) };
  let body;
  if (route.text !== undefined) {
    body = Buffer.from(route.text, "utf8");
  } else {
    body = Buffer.alloc(route.size || 0, route.byte !== undefined ? route.byte : 65);
  }
  res.writeHead(route.status || 200, headers);
  res.end(body);
});

server.on("upgrade", (req, socket) => {
  const key = req.headers["sec-websocket-key"];
  const accept = crypto
    .createHash("sha1")
    .update(key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11")
    .digest("base64");
  socket.write(
    "HTTP/1.1 101 Switching Protocols\r\n" +
      "Upgrade: websocket\r\n" +
      "Connection: Upgrade\r\n" +
      `Sec-WebSocket-Accept: ${accept}\r\n\r\n`,
  );
  socket.setNoDelay(true);
  let buffer = Buffer.alloc(0);
  let fragmentedOpcode = null;
  let fragmentedChunks = [];
  socket.on("data", (chunk) => {
    buffer = Buffer.concat([buffer, chunk]);
    const { frames, rest } = parseFrames(buffer);
    buffer = rest;
    for (const frame of frames) {
      if (frame.opcode === 0x8) {
        sendFrame(socket, 0x8, Buffer.alloc(0));
        socket.end();
        return;
      }
      if (frame.opcode === 0x9) {
        sendFrame(socket, 0xa, frame.payload);
        continue;
      }
      if (frame.opcode === 0xa) continue;
      let opcode = frame.opcode;
      let payload = frame.payload;
      if (frame.opcode === 0x0) {
        fragmentedChunks.push(frame.payload);
        if (!frame.fin) continue;
        payload = Buffer.concat(fragmentedChunks);
        opcode = fragmentedOpcode;
        fragmentedChunks = [];
        fragmentedOpcode = null;
      } else if (!frame.fin) {
        fragmentedOpcode = frame.opcode;
        fragmentedChunks = [frame.payload];
        continue;
      }
      if (opcode !== 0x1) continue;
      let message;
      try {
        message = JSON.parse(payload.toString("utf8"));
      } catch {
        continue;
      }
      log({ direction: "received", message });
      handleMessage(message)
        .then((response) => {
          log({ direction: "sent", message: response });
          sendFrame(socket, 0x1, Buffer.from(JSON.stringify(response), "utf8"));
        })
        .catch((error) => {
          const response = { id: message.id, error: { code: -32000, message: String(error) } };
          log({ direction: "sent", message: response });
          sendFrame(socket, 0x1, Buffer.from(JSON.stringify(response), "utf8"));
        });
    }
  });
  socket.on("error", () => {});
});

server.listen(0, "127.0.0.1", () => {
  process.stdout.write(JSON.stringify({ port: server.address().port }) + "\n");
});
"""

_NODE_MAJOR_CACHE: dict[str, int | None] = {}


def _node_major(node: str) -> int | None:
    if node not in _NODE_MAJOR_CACHE:
        try:
            completed = subprocess.run(
                [node, "--version"], capture_output=True, text=True, timeout=15, check=False
            )
            _NODE_MAJOR_CACHE[node] = int(completed.stdout.strip().lstrip("v").split(".", 1)[0])
        except (OSError, ValueError, subprocess.TimeoutExpired):
            _NODE_MAJOR_CACHE[node] = None
    return _NODE_MAJOR_CACHE[node]


ONE_PAGE = {
    "targetInfos": [
        {"targetId": "page-1", "type": "page", "url": "http://example.test/acte/1", "title": "Acte 1"},
        {"targetId": "worker-1", "type": "service_worker", "url": "http://example.test/sw.js", "title": ""},
    ]
}

TWO_PAGES = {
    "targetInfos": [
        {"targetId": "page-1", "type": "page", "url": "http://example.test/acte/1", "title": "Acte 1"},
        {"targetId": "page-2", "type": "page", "url": "http://example.test/acte/2", "title": "Acte 2"},
    ]
}


class MockCDPServer:
    """Context manager running the inline Node mock on an ephemeral port."""

    def __init__(self, tmp_path: Path, script: dict):
        if NODE is None:
            pytest.skip("Node.js is required for the CDP bridge tests")
        major = _node_major(NODE)
        if major is None or major < 22:
            pytest.skip("Node >=22 with native WebSocket is required for the CDP bridge tests")
        self.node = NODE
        self.script = script
        self.log_path = tmp_path / "cdp_mock_log.jsonl"
        self.server_path = tmp_path / "mock_cdp_server.mjs"
        self.process: subprocess.Popen[str] | None = None
        self.port: int | None = None

    def __enter__(self) -> "MockCDPServer":
        self.server_path.write_text(MOCK_CDP_SERVER_JS, encoding="utf-8")
        self.process = subprocess.Popen(
            [self.node, str(self.server_path), str(self.log_path), json.dumps(self.script)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert self.process.stdout is not None
        line = self.process.stdout.readline()
        if not line:
            stderr = self.process.stderr.read() if self.process.stderr is not None else ""
            raise RuntimeError(f"mock CDP server failed to start: {stderr}")
        self.port = int(json.loads(line)["port"])
        return self

    def __exit__(self, *exc_info: object) -> None:
        if self.process is not None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)

    @property
    def browser_ws_url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/devtools/browser/mock-browser"

    def page_ws_url(self, target_id: str = "page-1") -> str:
        return f"ws://127.0.0.1:{self.port}/devtools/page/{target_id}"

    def http_url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def received_messages(self, timeout: float = 5.0) -> list[dict]:
        deadline = time.monotonic() + timeout
        previous: list[dict] | None = None
        while time.monotonic() < deadline:
            messages = self._read_log()
            if messages and messages == previous:
                return messages
            previous = messages
            time.sleep(0.05)
        return self._read_log()

    def _read_log(self) -> list[dict]:
        if not self.log_path.is_file():
            return []
        messages = []
        for line in self.log_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            entry = json.loads(line)
            if entry.get("direction") == "received":
                messages.append(entry["message"])
        return messages


def _methods(messages: list[dict]) -> list[str]:
    return [str(message.get("method")) for message in messages]


# ---------------------------------------------------------------------------
# cdp.mjs page-session bridge (real Node bridge against the localhost mock)
# ---------------------------------------------------------------------------


def test_cdp_browser_level_attach_sends_session_id_and_detaches(config, tmp_path: Path) -> None:
    with MockCDPServer(tmp_path, ONE_PAGE) as server:
        client = CDPClient(config, websocket_url=server.browser_ws_url, node_executable=server.node)
        result = client.navigate("http://example.test/acte/2")
        assert result.get("frameId") == "mock-frame"
        messages = server.received_messages()
        assert _methods(messages) == [
            "Target.getTargets",
            "Target.attachToTarget",
            "Page.enable",
            "Page.navigate",
            "Target.detachFromTarget",
        ]
        by_method = {message["method"]: message for message in messages}
        assert "sessionId" not in by_method["Target.getTargets"]
        attach = by_method["Target.attachToTarget"]
        assert attach["params"] == {"targetId": "page-1", "flatten": True}
        assert "sessionId" not in attach
        assert by_method["Page.enable"]["sessionId"] == "mock-session-1"
        navigate = by_method["Page.navigate"]
        assert navigate["sessionId"] == "mock-session-1"
        assert navigate["params"]["url"] == "http://example.test/acte/2"
        assert by_method["Target.detachFromTarget"]["params"] == {"sessionId": "mock-session-1"}


def test_cdp_eval_runs_inside_the_attached_page_session(config, tmp_path: Path) -> None:
    with MockCDPServer(tmp_path, ONE_PAGE) as server:
        client = CDPClient(config, websocket_url=server.browser_ws_url, node_executable=server.node)
        assert client.eval("6 * 7") == 42
        messages = server.received_messages()
        evaluates = [message for message in messages if message.get("method") == "Runtime.evaluate"]
        assert len(evaluates) == 1
        assert evaluates[0]["sessionId"] == "mock-session-1"
        assert evaluates[0]["params"]["expression"] == "6 * 7"
        methods = _methods(messages)
        assert methods[0] == "Target.getTargets"
        assert "Target.attachToTarget" in methods
        assert methods[-1] == "Target.detachFromTarget"


def test_cdp_direct_page_websocket_skips_attach(config, tmp_path: Path) -> None:
    with MockCDPServer(tmp_path, ONE_PAGE) as server:
        client = CDPClient(config, websocket_url=server.page_ws_url("page-1"), node_executable=server.node)
        assert client.eval("1 + 1") == 2
        messages = server.received_messages()
        assert _methods(messages) == ["Runtime.evaluate"]
        assert "sessionId" not in messages[0]


def test_cdp_no_open_page_target_fails_cleanly(config, tmp_path: Path) -> None:
    script = {"targetInfos": [{"targetId": "w", "type": "service_worker", "url": "", "title": ""}]}
    with MockCDPServer(tmp_path, script) as server:
        client = CDPClient(config, websocket_url=server.browser_ws_url, node_executable=server.node)
        with pytest.raises(CDPError, match="No open page target found"):
            client.eval("1")


def test_cdp_url_match_must_select_exactly_one_page(config, tmp_path: Path) -> None:
    with MockCDPServer(tmp_path, TWO_PAGES) as server:
        client = CDPClient(config, websocket_url=server.browser_ws_url, node_executable=server.node)
        with pytest.raises(CDPError) as zero:
            client.eval("1", url_match="no-such-page")
        assert "matched 0" in str(zero.value)
        assert "page-1" in str(zero.value) and "page-2" in str(zero.value)
        with pytest.raises(CDPError) as many:
            client.eval("1", url_match="example.test")
        assert "matched 2" in str(many.value)
        assert "page-1" in str(many.value) and "page-2" in str(many.value)
        assert client.eval("2 + 3", url_match="acte/2") == 5


def test_cdp_multiple_pages_require_an_explicit_selector(config, tmp_path: Path) -> None:
    with MockCDPServer(tmp_path, TWO_PAGES) as server:
        client = CDPClient(config, websocket_url=server.browser_ws_url, node_executable=server.node)
        with pytest.raises(CDPError) as exc:
            client.eval("1")
        assert "page-1" in str(exc.value) and "page-2" in str(exc.value)
        assert client.eval("40 + 2", target_id="page-2") == 42
        with pytest.raises(CDPError) as missing:
            client.eval("1", target_id="page-9")
        assert "page-1" in str(missing.value) and "page-2" in str(missing.value)


def test_cdp_targets_lists_target_infos_without_attaching(config, tmp_path: Path) -> None:
    with MockCDPServer(tmp_path, TWO_PAGES) as server:
        client = CDPClient(config, websocket_url=server.browser_ws_url, node_executable=server.node)
        targets = client.targets()
        assert [target["targetId"] for target in targets] == ["page-1", "page-2"]
        assert _methods(server.received_messages()) == ["Target.getTargets"]


def test_cdp_fetch_binary_cap_runs_before_base64(config, tmp_path: Path) -> None:
    script = {
        "targetInfos": ONE_PAGE["targetInfos"],
        "routes": {
            "/large": {"status": 200, "content_type": "application/octet-stream", "size": 5000, "byte": 7},
            "/small": {
                "status": 200,
                "content_type": "image/png",
                "size": 100,
                "byte": 3,
                "headers": {"X-Mock": "yes"},
            },
        },
    }
    with MockCDPServer(tmp_path, script) as server:
        # Raw bridge invocation so the full result payload can be inspected.
        request = {
            "action": "fetchBinary",
            "websocket_url": server.browser_ws_url,
            "url": server.http_url("/large"),
            "max_bytes": 1000,
        }
        completed = subprocess.run(
            [server.node, str(CDP_SCRIPT)],
            input=json.dumps(request),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        result = json.loads(completed.stdout)
        assert result["error"] == "response_too_large"
        assert result["status"] == 200
        assert result["size"] == 5000
        assert result["max_bytes"] == 1000
        assert "data" not in result  # rejected before the btoa loop ran
        # The generated in-page expression checks the size before encoding.
        messages = server.received_messages()
        expression = next(
            message for message in messages if message.get("method") == "Runtime.evaluate"
        )["params"]["expression"]
        assert 0 < expression.index("response_too_large") < expression.index("btoa(")
        # Under the cap the same bridge round-trips bytes, status, headers, url.
        client = CDPClient(config, websocket_url=server.browser_ws_url, node_executable=server.node)
        response = client.fetch_binary_response(server.http_url("/small"), max_bytes=1000)
        assert response.status == 200
        assert response.body == bytes([3]) * 100
        assert response.url == server.http_url("/small")
        headers = {str(key).lower(): str(value) for key, value in response.headers.items()}
        assert headers.get("x-mock") == "yes"
        # Over the cap the client surfaces a clean CDPError.
        with pytest.raises(CDPError, match="response_too_large"):
            client.fetch_binary_response(server.http_url("/large"), max_bytes=1000)


# ---------------------------------------------------------------------------
# cdp.py fetch_binary_response (transport-level, no Node required)
# ---------------------------------------------------------------------------


def test_fetch_binary_response_preserves_status_headers_body_url(config, monkeypatch: pytest.MonkeyPatch) -> None:
    client = CDPClient(config, websocket_url="ws://127.0.0.1:9/devtools/browser/unused")
    captured: dict = {}

    def fake_run(action: str, **params):
        captured["action"] = action
        captured["params"] = params
        return {
            "status": 201,
            "headers": {"Content-Type": "image/png"},
            "data": base64.b64encode(b"png-bytes").decode("ascii"),
            "url": "http://example.test/final.png",
        }

    monkeypatch.setattr(client, "_run", fake_run)
    result = client.fetch_binary_response(
        "http://example.test/image.png", target_id="page-1", url_match="acte", max_bytes=1024
    )
    assert captured["action"] == "fetchBinary"
    assert captured["params"]["url"] == "http://example.test/image.png"
    assert captured["params"]["max_bytes"] == 1024
    assert captured["params"]["target_id"] == "page-1"
    assert captured["params"]["url_match"] == "acte"
    assert result.status == 201
    assert result.headers == {"Content-Type": "image/png"}
    assert result.body == b"png-bytes"
    assert result.url == "http://example.test/final.png"

    # Target hints are forwarded only when the caller set them.
    client.fetch_binary_response("http://example.test/image.png")
    assert "target_id" not in captured["params"]
    assert "url_match" not in captured["params"]


def test_fetch_binary_response_validates_and_caps_payload(config, monkeypatch: pytest.MonkeyPatch) -> None:
    client = CDPClient(config, websocket_url="ws://127.0.0.1:9/devtools/browser/unused")

    monkeypatch.setattr(client, "_run", lambda action, **params: {"error": "response_too_large"})
    with pytest.raises(CDPError, match="response_too_large"):
        client.fetch_binary_response("http://example.test/x")

    monkeypatch.setattr(client, "_run", lambda action, **params: {"status": 200, "data": "!!!not-base64!!!"})
    with pytest.raises(CDPError, match="invalid base64"):
        client.fetch_binary_response("http://example.test/x")

    big = base64.b64encode(b"x" * 2048).decode("ascii")
    monkeypatch.setattr(client, "_run", lambda action, **params: {"status": 200, "data": big})
    with pytest.raises(CDPError, match="byte cap"):
        client.fetch_binary_response("http://example.test/x", max_bytes=100)

    # Non-200 without a payload yields an empty body, not an exception.
    monkeypatch.setattr(client, "_run", lambda action, **params: {"status": 403, "headers": {"X-H": "1"}})
    result = client.fetch_binary_response("http://example.test/x")
    assert result.status == 403
    assert result.body == b""

    # Text-only (HTML challenge) responses keep their bytes.
    monkeypatch.setattr(
        client, "_run", lambda action, **params: {"status": 200, "text": "<html>challenge</html>"}
    )
    result = client.fetch_binary_response("http://example.test/x")
    assert result.body == b"<html>challenge</html>"

    # A 200 without any payload is a protocol error.
    monkeypatch.setattr(client, "_run", lambda action, **params: {"status": 200})
    with pytest.raises(CDPError, match="no base64 data"):
        client.fetch_binary_response("http://example.test/x")


def test_fetch_binary_stays_backward_compatible_no_clobber(
    config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = CDPClient(config, websocket_url="ws://127.0.0.1:9/devtools/browser/unused")
    payload = base64.b64encode(b"image-bytes").decode("ascii")
    monkeypatch.setattr(client, "_run", lambda action, **params: {"status": 200, "data": payload})
    root = tmp_path / "staging"
    root.mkdir()
    written = client.fetch_binary("http://example.test/img.png", "img.png", allowed_root=root)
    assert written.read_bytes() == b"image-bytes"
    with pytest.raises(FileExistsError):
        client.fetch_binary("http://example.test/img.png", "img.png", allowed_root=root)
    assert written.read_bytes() == b"image-bytes"


# ---------------------------------------------------------------------------
# vision_transcribe crop collision, reuse, and padding fixes
# ---------------------------------------------------------------------------


def _recording_backend(calls: list) -> object:
    def backend(request):
        calls.append(request)
        return {"text": "ok", "zones_floues": [], "needs_escalation": False}

    return backend


def test_transcribe_distinct_boxes_create_distinct_crops(config, image_file: Path) -> None:
    calls: list = []
    backend = _recording_backend(calls)
    first = vision_transcribe(image_file, (10, 10, 100, 100), config=config, backend=backend)
    second = vision_transcribe(image_file, (30, 30, 140, 120), config=config, backend=backend)
    assert len(calls) == 2
    first_path = Path(calls[0]["image_path"])
    second_path = Path(calls[1]["image_path"])
    assert first_path != second_path
    assert first_path.parent != second_path.parent
    assert first_path.is_file() and second_path.is_file()
    assert first_path.is_relative_to(config.crops_path)
    assert second_path.is_relative_to(config.crops_path)
    assert first["reading"]["text"] == "ok"
    assert second["reading"]["text"] == "ok"


def test_transcribe_same_box_reuses_verified_crop_without_overwrite(config, image_file: Path) -> None:
    calls: list = []
    backend = _recording_backend(calls)
    vision_transcribe(image_file, (10, 10, 100, 100), config=config, backend=backend)
    first_path = Path(calls[0]["image_path"])
    first_mtime = first_path.stat().st_mtime_ns
    first_bytes = first_path.read_bytes()
    vision_transcribe(image_file, (10, 10, 100, 100), config=config, backend=backend)
    assert len(calls) == 2
    second_path = Path(calls[1]["image_path"])
    assert second_path == first_path
    assert first_path.stat().st_mtime_ns == first_mtime
    assert first_path.read_bytes() == first_bytes
    assert crop_sidecar_status(first_path)["valid"] is True


def test_transcribe_same_stem_in_different_directories_does_not_collide(config, tmp_path: Path) -> None:
    Image = pytest.importorskip("PIL.Image")
    dir_a = tmp_path / "archive_a"
    dir_b = tmp_path / "archive_b"
    dir_a.mkdir()
    dir_b.mkdir()
    image_a = dir_a / "page.png"
    image_b = dir_b / "page.png"
    Image.new("RGB", (240, 160), "white").save(image_a)
    Image.new("RGB", (240, 160), "black").save(image_b)  # same stem, different bytes
    calls: list = []
    backend = _recording_backend(calls)
    vision_transcribe(image_a, (10, 10, 100, 100), config=config, backend=backend)
    vision_transcribe(image_b, (10, 10, 100, 100), config=config, backend=backend)
    first_path = Path(calls[0]["image_path"])
    second_path = Path(calls[1]["image_path"])
    assert first_path != second_path
    assert first_path.is_file() and second_path.is_file()


def test_transcribe_full_page_box_rejected_and_padding_never_regrows_full_page(config, image_file: Path) -> None:
    calls: list = []
    backend = _recording_backend(calls)
    with pytest.raises(VisionError) as exc:
        vision_transcribe(image_file, (0, 0, 240, 160), config=config, backend=backend)
    assert exc.value.code == "crop_required"
    # Strictly smaller box whose default 60px padding would reach the full
    # page: the padding must be clamped so the effective crop stays smaller.
    vision_transcribe(image_file, (0, 0, 200, 100), config=config, backend=backend)
    crop_path = Path(calls[0]["image_path"])
    status = crop_sidecar_status(crop_path)
    assert status["valid"] is True
    meta = status["metadata"]
    assert meta["is_act_crop"] is True
    assert meta["box"] == [0, 0, 200, 100]
    rect = meta["crop_rect"]
    assert (rect["x"], rect["y"]) == (0, 0)
    assert rect["w"] < 240 or rect["h"] < 160


def test_transcribe_preprocessed_sidecar_crop_disables_double_processing(config, tmp_path: Path) -> None:
    Image = pytest.importorskip("PIL.Image")
    source = tmp_path / "small_page.png"
    Image.new("RGB", (500, 700), "white").save(source)
    crop = enhance_crop(
        source,
        (0, 0, 400, 600),
        tmp_path / "preprocessed.png",
        config=config,
        preset="paleo_auto",
        upscale=2.0,
        pad_right=0,
        pad_bottom=0,
    )
    crop_path = Path(crop["output_path"])
    with Image.open(crop_path) as saved:
        assert saved.size == (800, 1200)  # 400x600 crop upscaled 2x at creation
    calls: list = []
    result = vision_transcribe(crop_path, config=config, backend=_recording_backend(calls))
    request = calls[0]
    assert request["preprocess"] == "raw_crop"
    assert request["upscale"] == 1.0
    assert result["effective_preprocess"] == "raw_crop"
    assert result["effective_upscale"] == 1.0
    attempt = result["attempts"][0]
    assert attempt["effective_preprocess"] == "raw_crop"
    assert attempt["effective_upscale"] == 1.0
    # Zero growth: encoding at upscale=1.0 keeps the already-upscaled size.
    data, factor = vision._encoded_image(crop_path, "raw_crop", None, upscale=1.0)
    assert factor == 1.0
    with Image.open(io.BytesIO(data)) as encoded:
        assert encoded.size == (800, 1200)


# ---------------------------------------------------------------------------
# _agy_dispatch command construction, temp hygiene, and output parsing
# ---------------------------------------------------------------------------


class _Completed:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = ""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _reading_stdout() -> str:
    return json.dumps({"text": "ok", "zones_floues": [], "needs_escalation": False})


def test_agy_model_flag_forwarded_only_when_set(image_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    commands: list = []

    def fake_run(command, **kwargs):
        commands.append(command)
        return _Completed(0, _reading_stdout(), "")

    monkeypatch.setattr(vision.subprocess, "run", fake_run)
    raw = vision._agy_dispatch(image_file, "prompt", preprocess="raw_crop", model_name="my-model")
    assert json.loads(raw)["text"] == "ok"
    assert commands[0][commands[0].index("--model") + 1] == "my-model"
    vision._agy_dispatch(image_file, "prompt", preprocess="raw_crop", model_name="server-default")
    assert "--model" not in commands[1]
    vision._agy_dispatch(image_file, "prompt", preprocess="raw_crop", model_name="")
    assert "--model" not in commands[2]
    vision._agy_dispatch(image_file, "prompt", preprocess="raw_crop")
    assert "--model" not in commands[3]


def test_agy_temp_files_live_outside_image_dir_and_are_cleaned(
    image_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list = []

    def fake_run(command, **kwargs):
        schema_path = Path(command[command.index("--json-schema") + 1])
        prompt_arg = command[command.index("-p") + 1]
        crop_path = schema_path.parent / "crop.png"
        # During the call both artifacts exist inside one temp directory.
        assert schema_path.is_file()
        assert crop_path.is_file()
        assert str(crop_path) in prompt_arg
        assert schema_path.parent != image_file.parent
        assert not schema_path.parent.is_relative_to(image_file.parent)
        assert schema_path.parent.name.startswith("stemma-agy-")
        assert kwargs["cwd"] == schema_path.parent
        seen.append((crop_path, schema_path))
        return _Completed(0, _reading_stdout(), "")

    monkeypatch.setattr(vision.subprocess, "run", fake_run)
    raw = vision._agy_dispatch(image_file, "prompt", preprocess="raw_crop")
    assert json.loads(raw)["text"] == "ok"
    assert seen
    for crop_path, schema_path in seen:
        assert not crop_path.exists()
        assert not schema_path.exists()
        assert not crop_path.parent.exists()

    # The same guarantee holds on the error path.
    seen.clear()

    def failing_run(command, **kwargs):
        schema_path = Path(command[command.index("--json-schema") + 1])
        seen.append((schema_path.parent / "crop.png", schema_path))
        return _Completed(1, "", "boom")

    monkeypatch.setattr(vision.subprocess, "run", failing_run)
    with pytest.raises(VisionError):
        vision._agy_dispatch(image_file, "prompt", preprocess="raw_crop")
    assert seen
    for crop_path, schema_path in seen:
        assert not crop_path.exists()
        assert not schema_path.exists()
        assert not crop_path.parent.exists()


def test_agy_subprocess_timeout_is_195_with_grace(image_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    def fake_run(command, **kwargs):
        captured.update(kwargs)
        return _Completed(0, _reading_stdout(), "")

    monkeypatch.setattr(vision.subprocess, "run", fake_run)
    vision._agy_dispatch(image_file, "prompt", preprocess="raw_crop")
    assert captured["timeout"] == 195
    assert captured["capture_output"] is True
    assert captured["text"] is True
    assert captured["check"] is False


def test_agy_schema_matches_reading_kind(image_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    schemas: list = []

    def fake_run(command, **kwargs):
        schema_path = Path(command[command.index("--json-schema") + 1])
        schemas.append(json.loads(schema_path.read_text(encoding="utf-8")))
        return _Completed(0, _reading_stdout(), "")

    monkeypatch.setattr(vision.subprocess, "run", fake_run)
    vision._dispatch(image_file, "prompt", backend_name="agy", model_name="", preprocess="raw_crop", kind="screen")
    vision._dispatch(
        image_file, "prompt", backend_name="agy", model_name="", preprocess="raw_crop", kind="transcribe"
    )
    assert schemas[0] == vision.SCREEN_SCHEMA
    assert schemas[1] == vision.TRANSCRIBE_SCHEMA


def test_parse_agy_output_unwraps_envelopes() -> None:
    reading = {"text": "ok", "zones_floues": [], "needs_escalation": False}
    # Direct reading object.
    assert json.loads(vision._parse_agy_output(json.dumps(reading))) == reading
    # structured_output dict inside a status envelope.
    envelope = {"status": "SUCCESS", "structured_output": reading}
    assert json.loads(vision._parse_agy_output(json.dumps(envelope))) == reading
    # response string wrapped in markdown code fences.
    fenced = "```json\n" + json.dumps(reading) + "\n```"
    assert json.loads(vision._parse_agy_output(json.dumps({"response": fenced}))) == reading
    # result key carrying a plain JSON string.
    assert json.loads(vision._parse_agy_output(json.dumps({"result": json.dumps(reading)}))) == reading
    # Raw fenced stdout fallback.
    assert json.loads(vision._parse_agy_output(fenced)) == reading


def test_agy_dispatch_unwraps_structured_output_envelope(
    image_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reading = {"text": "ok", "zones_floues": [], "needs_escalation": False}
    envelope = {"status": "SUCCESS", "structured_output": reading}
    monkeypatch.setattr(
        vision.subprocess, "run", lambda command, **kwargs: _Completed(0, json.dumps(envelope), "")
    )
    raw = vision._agy_dispatch(image_file, "prompt", preprocess="raw_crop")
    assert json.loads(raw) == reading


def test_screen_schema_is_closed_and_enforced() -> None:
    assert vision.SCREEN_SCHEMA["additionalProperties"] is False
    with pytest.raises(VisionResponseError) as exc:
        vision.validate_reading(
            {"doc_type": "act", "zones_floues": [], "needs_escalation": False, "extra": 1}, "screen"
        )
    assert exc.value.code == "unexpected_keys"
    # Promotable keys keep their dedicated navigation-only error code.
    with pytest.raises(VisionResponseError) as exc:
        vision.validate_reading(
            {"doc_type": "act", "zones_floues": [], "needs_escalation": False, "parents": []}, "screen"
        )
    assert exc.value.code == "screen_navigation_only"


def test_agy_error_codes_are_english_and_machine_readable(
    image_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def run_with(returncode: int, stdout: str, stderr: str) -> None:
        monkeypatch.setattr(
            vision.subprocess, "run", lambda command, **kwargs: _Completed(returncode, stdout, stderr)
        )

    run_with(1, "", "Error: authentication required, please login")
    with pytest.raises(VisionError) as exc:
        vision._agy_dispatch(image_file, "prompt", preprocess="raw_crop")
    assert exc.value.code == "agy_auth_required"

    run_with(1, "", "permission denied by sandbox")
    with pytest.raises(VisionError) as exc:
        vision._agy_dispatch(image_file, "prompt", preprocess="raw_crop")
    assert exc.value.code == "agy_permission_denied"

    run_with(1, "", "unexpected crash")
    with pytest.raises(VisionError) as exc:
        vision._agy_dispatch(image_file, "prompt", preprocess="raw_crop")
    assert exc.value.code == "agy_failed"

    run_with(0, json.dumps({"status": "ERROR", "message": "bad"}), "")
    with pytest.raises(VisionError) as exc:
        vision._agy_dispatch(image_file, "prompt", preprocess="raw_crop")
    assert exc.value.code == "agy_status_error"

    run_with(0, "this is not json", "")
    with pytest.raises(VisionError) as exc:
        vision._agy_dispatch(image_file, "prompt", preprocess="raw_crop")
    assert exc.value.code == "agy_invalid_json"
