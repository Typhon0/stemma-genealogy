// api.js — thin fetch wrapper. Always sends X-Desk: 1.
// Session cookie is HttpOnly (set by the server); never stored here.

const JSON_HEADERS = { "Content-Type": "application/json", "X-Desk": "1" };

async function request(method, path, { body, headers } = {}) {
  const response = await fetch(path, {
    method,
    headers: { ...headers, "X-Desk": "1" },
    body,
    credentials: "same-origin",
  });
  if (response.status === 401) {
    window.location.reload();
    throw new Error("unauthenticated");
  }
  const text = await response.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = { raw: text };
  }
  if (!response.ok) {
    const message = data && data.error ? data.error : `HTTP ${response.status}`;
    throw new Error(message);
  }
  return data;
}

export function getBoard() {
  return request("GET", "/api/board");
}

export function getSites() {
  return request("GET", "/api/sites");
}

export function getHandoff() {
  return request("GET", "/api/handoff");
}

export function getPhase2Plan() {
  return request("GET", "/api/phase2-plan");
}

export function applyPhase2Plan(planSha256) {
  return request("POST", "/api/phase2-apply", {
    headers: JSON_HEADERS,
    body: JSON.stringify({ plan_sha256: planSha256 }),
  });
}

export function postJson(action, payload) {
  return request("POST", `/api/${action}`, {
    headers: JSON_HEADERS,
    body: JSON.stringify(payload || {}),
  });
}

export function uploadFile(itemId, file) {
  return request("POST", "/api/upload", {
    headers: {
      "X-Desk-Item-Id": itemId,
      "X-Desk-Filename": encodeURIComponent(file.name),
      "Content-Type": "application/octet-stream",
    },
    body: file,
  });
}

// -- Global pinboard & arb followups -----------------------------------------

export function listPins() {
  return request("GET", "/api/pins");
}

export function uploadPin(blob, { entryId = "", label = "" } = {}) {
  return request("POST", "/api/pin", {
    headers: {
      "X-Desk-Entry-Id": entryId,
      "X-Desk-Pin-Label": encodeURIComponent(label),
      "Content-Type": "image/png",
    },
    body: blob,
  });
}

export function updatePinLabel(pinId, label) {
  return request("POST", "/api/pin-update", {
    headers: JSON_HEADERS,
    body: JSON.stringify({ pin_id: pinId, label }),
  });
}

export function deletePin(pinId) {
  return request("POST", "/api/pin-delete", {
    headers: JSON_HEADERS,
    body: JSON.stringify({ pin_id: pinId }),
  });
}

export function requestMoreArbExamples(entryId, tags, text) {
  return request("POST", "/api/arb-request-more", {
    headers: JSON_HEADERS,
    body: JSON.stringify({ entry_id: entryId, tags, text }),
  });
}

// SSE with graceful polling fallback. onBoard(stamp) is called on each
// board event; onStatus(status) reports "sse" | "polling" | "closed".
export function connectEvents(onBoard, onStatus) {
  let eventSource = null;
  let pollTimer = null;
  let closed = false;

  function startPolling() {
    if (closed || pollTimer) return;
    onStatus("polling");
    let lastStamp = null;
    pollTimer = setInterval(async () => {
      if (closed) return;
      try {
        const board = await getBoard();
        const stamp = JSON.stringify({
          seq: board.event_seq,
          hitl: board.hitl_pauses ? board.hitl_pauses.length : 0,
          arb: board.arbitrations ? board.arbitrations.length : 0,
        });
        if (stamp !== lastStamp) {
          lastStamp = stamp;
          onBoard(board);
        }
      } catch {
        /* transient poll failure — keep polling */
      }
    }, 3000);
  }

  function stopPolling() {
    if (pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  function connect() {
    if (closed) return;
    eventSource = new EventSource("/events");
    eventSource.addEventListener("board", (event) => {
      try {
        onBoard(JSON.parse(event.data));
      } catch {
        /* malformed event — ignore */
      }
    });
    eventSource.onopen = () => {
      stopPolling();
      onStatus("sse");
    };
    eventSource.onerror = () => {
      if (eventSource && eventSource.readyState === EventSource.CLOSED) {
        // Server returned 204 (max streams) or closed: fall back to polling.
        eventSource = null;
        startPolling();
      }
      // Otherwise EventSource auto-reconnects; keep waiting.
    };
  }

  connect();

  return {
    close() {
      closed = true;
      stopPolling();
      if (eventSource) eventSource.close();
    },
  };
}
