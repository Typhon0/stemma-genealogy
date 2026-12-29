#!/usr/bin/env node
// Node >=22 native WebSocket bridge; intentionally no npm dependencies.
import process from "node:process";

const request = JSON.parse(await new Promise((resolve, reject) => {
  let input = "";
  process.stdin.setEncoding("utf8");
  process.stdin.on("data", (chunk) => { input += chunk; });
  process.stdin.on("end", () => {
    try { resolve(JSON.parse(input)); } catch (error) { reject(error); }
  });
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

function call(method, params = {}) {
  const id = nextId++;
  return new Promise((resolve, reject) => {
    pending.set(id, { resolve, reject });
    socket.send(JSON.stringify({ id, method, params }));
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

try {
  let result = {};
  if (request.action === "info") {
    result = await call("Browser.getVersion");
  } else if (request.action === "eval") {
    const evaluation = await call("Runtime.evaluate", {
      expression: request.expression,
      returnByValue: true,
      awaitPromise: true,
    });
    result = { result: evaluation.result ? evaluation.result.value : null };
  } else if (request.action === "navigate") {
    await call("Page.enable");
    result = await call("Page.navigate", { url: request.url });
  } else if (request.action === "fetch" || request.action === "fetchBinary") {
    const binary = request.action === "fetchBinary";
    const expression = `(async () => {
      const response = await fetch(${JSON.stringify(request.url)});
      const buffer = await response.arrayBuffer();
      const bytes = new Uint8Array(buffer);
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
    });
    result = evaluation.result ? evaluation.result.value : {};
  } else {
    throw new Error(`Unknown CDP action: ${request.action}`);
  }
  clearTimeout(timeout);
  console.log(JSON.stringify(result));
  socket.close();
} catch (error) {
  clearTimeout(timeout);
  console.error(JSON.stringify({ error: String(error) }));
  socket.close();
  process.exitCode = 4;
}
