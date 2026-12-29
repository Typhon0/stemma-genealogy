#!/usr/bin/env node
// Node >=22 native WebSocket bridge; intentionally no npm dependencies.
import process from "node:process";

const request = JSON.parse(await new Promise((resolve, reject) => {
  let input = "";
  process.stdin.setEncoding("utf8");
  process.stdin.on("data", (chunk) => { input += chunk; });
  process.stdin.on("end", () => resolve(input));
  process.stdin.on("error", reject);
}));

if (typeof WebSocket === "undefined") {
  throw new Error("Node >=22 with native WebSocket is required");
}

const socket = new WebSocket(request.websocket_url);
const pending = new Map();
let nextId = 1;

const timeout = setTimeout(() => {
  console.error(JSON.stringify({ error: "CDP websocket timeout" }));
  process.exit(2);
}, 55000);

function call(method, params = {}, sessionId = undefined) {
  const id = nextId++;
  return new Promise((resolve, reject) => {
    pending.set(id, { resolve, reject });
    const payload = { id, method, params };
    if (sessionId !== undefined) payload.sessionId = sessionId;
    socket.send(JSON.stringify(payload));
  });
}

socket.addEventListener("message", (event) => {
  const message = JSON.parse(event.data);
  if (!message.id || !pending.has(message.id)) return;
  const handlers = pending.get(message.id);
  pending.delete(message.id);
  if (message.error) handlers.reject(new Error(JSON.stringify(message.error)));
  else handlers.resolve(message.result || {});
});

socket.addEventListener("error", () => {
  clearTimeout(timeout);
  console.error(JSON.stringify({ error: "CDP websocket error" }));
  process.exit(3);
});

await new Promise((resolve, reject) => {
  socket.addEventListener("open", resolve, { once: true });
  socket.addEventListener("error", reject, { once: true });
});

function describeTarget(info) {
  return { targetId: info.targetId, url: info.url, title: info.title };
}

async function ensurePageSession(req) {
  // A direct page-level websocket already speaks to exactly one page target,
  // so no Target.attachToTarget dance is needed (and none would succeed).
  if (String(req.websocket_url || "").includes("/devtools/page/")) {
    return { targetId: null, sessionId: undefined, attached: false };
  }
  const listed = await call("Target.getTargets");
  const pages = (listed.targetInfos || []).filter((info) => info && info.type === "page");
  if (pages.length === 0) {
    throw new Error("No open page target found");
  }
  let chosen = null;
  if (req.target_id) {
    chosen = pages.find((page) => page.targetId === req.target_id) || null;
    if (!chosen) {
      throw new Error(
        `No page target matches target_id ${JSON.stringify(req.target_id)}; open pages: ${JSON.stringify(pages.map(describeTarget))}`,
      );
    }
  } else if (req.url_match) {
    const matches = pages.filter((page) => String(page.url || "").includes(req.url_match));
    if (matches.length !== 1) {
      // Never silently pick one: list the matches, or every open page when
      // nothing matched, so the caller can fix the selector.
      const candidates = matches.length > 0 ? matches : pages;
      throw new Error(
        `url_match ${JSON.stringify(req.url_match)} matched ${matches.length} page targets (exactly one is required); candidates: ${JSON.stringify(candidates.map(describeTarget))}`,
      );
    }
    chosen = matches[0];
  } else {
    if (pages.length > 1) {
      throw new Error(
        `Several page targets are open; pass target_id or url_match to choose one. Open pages: ${JSON.stringify(pages.map(describeTarget))}`,
      );
    }
    chosen = pages[0];
  }
  const attached = await call("Target.attachToTarget", { targetId: chosen.targetId, flatten: true });
  return { targetId: chosen.targetId, sessionId: attached.sessionId, attached: true };
}

let session = null;
try {
  let result = {};
  if (request.action === "info") {
    result = await call("Browser.getVersion");
  } else if (request.action === "targets") {
    const listed = await call("Target.getTargets");
    result = { targets: listed.targetInfos || [] };
  } else if (request.action === "eval") {
    session = await ensurePageSession(request);
    const evaluation = await call("Runtime.evaluate", {
      expression: request.expression,
      returnByValue: true,
      awaitPromise: true,
    }, session.sessionId);
    if (evaluation.exceptionDetails) {
      throw new Error(`Runtime.evaluate raised: ${JSON.stringify(evaluation.exceptionDetails)}`);
    }
    result = { result: evaluation.result ? evaluation.result.value : null };
  } else if (request.action === "navigate") {
    session = await ensurePageSession(request);
    await call("Page.enable", {}, session.sessionId);
    result = await call("Page.navigate", { url: request.url }, session.sessionId);
  } else if (request.action === "fetch" || request.action === "fetchBinary") {
    session = await ensurePageSession(request);
    const binary = request.action === "fetchBinary";
    // Matches MAX_IMAGE_BYTES in connectors/_http.py; the cap is enforced
    // inside the page BEFORE the base64 loop so huge payloads never reach btoa.
    const maxBytes = Number(request.max_bytes) || 100 * 1024 * 1024;
    const expression = `(async () => {
      const response = await fetch(${JSON.stringify(request.url)});
      const buffer = await response.arrayBuffer();
      const bytes = new Uint8Array(buffer);
      if (${binary} && bytes.length > ${maxBytes}) {
        return { status: response.status, error: "response_too_large", size: bytes.length,
          max_bytes: ${maxBytes}, url: response.url };
      }
      let text = "";
      if (!${binary}) text = new TextDecoder().decode(bytes);
      let binary = "";
      if (${binary}) {
        for (let i = 0; i < bytes.length; i += 8192) {
          binary += String.fromCharCode(...bytes.subarray(i, i + 8192));
        }
      }
      return { status: response.status, headers: Object.fromEntries(response.headers), text,
        data: ${binary} ? btoa(binary) : null, url: response.url };
    })()`;
    const evaluation = await call("Runtime.evaluate", {
      expression,
      returnByValue: true,
      awaitPromise: true,
    }, session.sessionId);
    if (evaluation.exceptionDetails) {
      throw new Error(`Runtime.evaluate raised: ${JSON.stringify(evaluation.exceptionDetails)}`);
    }
    result = evaluation.result ? evaluation.result.value : {};
  } else {
    throw new Error(`Unknown CDP action: ${request.action}`);
  }
  console.log(JSON.stringify(result));
} catch (error) {
  console.error(JSON.stringify({ error: String(error) }));
  process.exitCode = 4;
} finally {
  if (session && session.attached && session.sessionId && socket.readyState === WebSocket.OPEN) {
    try {
      await call("Target.detachFromTarget", { sessionId: session.sessionId });
    } catch {
      // A detach failure must never mask an earlier error.
    }
  }
  clearTimeout(timeout);
  if (socket.readyState === WebSocket.OPEN) {
    socket.close();
  }
}
