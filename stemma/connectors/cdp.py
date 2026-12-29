"""Chrome DevTools Protocol discovery and a zero-npm Node bridge."""

from __future__ import annotations

import base64
import json
import os
import subprocess
from pathlib import Path
from typing import Any, Mapping
from urllib.request import Request, urlopen

from ..config import USER_AGENT, StemmaConfig
from ..source_integrity import write_bytes_noclobber
from .iiif import call_opener


class CDPError(RuntimeError):
    """Raised for CDP discovery, transport, or command failures."""


def _config(config: Any = None) -> StemmaConfig:
    return config if isinstance(config, StemmaConfig) else StemmaConfig.load(config)


def _get_json(url: str, *, opener: Any = None, timeout: float = 0.8) -> Mapping[str, Any]:
    try:
        if opener is not None:
            response = call_opener(opener, url, headers={"User-Agent": USER_AGENT}, timeout=timeout)
        else:
            response = urlopen(Request(url, headers={"User-Agent": USER_AGENT}), timeout=timeout)
        if isinstance(response, Mapping):
            return response
        body = getattr(response, "body", getattr(response, "content", None))
        if body is None and hasattr(response, "read"):
            body = response.read()
        if isinstance(body, str):
            body = body.encode()
        return json.loads(bytes(body or b""))
    except Exception as exc:
        raise CDPError(f"CDP probe failed for {url}: {exc}") from exc


def _version_url(candidate: str) -> str:
    value = candidate.rstrip("/")
    return value if value.endswith("/json/version") else value + "/json/version"


def discover_cdp_url(
    config: Any = None,
    *,
    probe_urls: list[str] | tuple[str, ...] | None = None,
    env: Mapping[str, str] | None = None,
    opener: Any = None,
    timeout: float = 0.8,
) -> str:
    """Discover a verified WebSocket URL without scanning broad port ranges.

    Each closed-port probe is bounded by ``timeout`` (default 0.8s, under one
    second per closed port).
    """

    cfg = _config(config)
    environment = os.environ if env is None else env
    configured = cfg.connectors
    candidates: list[str] = []
    if environment.get("STEMMA_CDP_URL"):
        candidates.append(environment["STEMMA_CDP_URL"])
    if configured.get("cdp_url"):
        candidates.append(str(configured["cdp_url"]))
    selected_probes = configured.get("cdp_probe_urls", []) if probe_urls is None else probe_urls
    candidates.extend(str(value) for value in selected_probes)
    errors: list[str] = []
    for candidate in dict.fromkeys(candidates):
        if candidate.startswith(("ws://", "wss://")):
            return candidate
        if not candidate.startswith(("http://", "https://")):
            errors.append(f"Unsupported CDP URL: {candidate}")
            continue
        try:
            version = _get_json(_version_url(candidate), opener=opener, timeout=timeout)
            websocket = version.get("webSocketDebuggerUrl")
            if not isinstance(websocket, str) or not websocket.startswith(("ws://", "wss://")):
                raise CDPError("webSocketDebuggerUrl is missing or invalid")
            return websocket
        except CDPError as exc:
            errors.append(str(exc))
    raise CDPError("No usable CDP endpoint discovered; " + " | ".join(errors))


class CDPClient:
    """Run one JSON command through the bundled Node >=22 WebSocket client."""

    def __init__(
        self,
        config: Any = None,
        *,
        websocket_url: str | None = None,
        node_executable: str = "node",
        timeout: float = 60.0,
    ):
        self.config = _config(config)
        self.websocket_url = websocket_url
        self.node_executable = node_executable
        self.timeout = timeout
        self.script = Path(__file__).parent / "_cdp" / "cdp.mjs"

    def discover(self, **kwargs: Any) -> str:
        self.websocket_url = discover_cdp_url(self.config, **kwargs)
        return self.websocket_url

    def _run(self, action: str, **params: Any) -> dict[str, Any]:
        if not self.websocket_url:
            self.discover()
        request = {"action": action, "websocket_url": self.websocket_url, **params}
        try:
            completed = subprocess.run(
                [self.node_executable, str(self.script)],
                input=json.dumps(request),
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            raise CDPError("Node >=22 is required for the CDP bridge") from exc
        except subprocess.TimeoutExpired as exc:
            raise CDPError(f"CDP {action} timed out") from exc
        if completed.returncode != 0:
            raise CDPError(f"CDP {action} failed: {completed.stderr.strip()}")
        try:
            result = json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            raise CDPError(f"CDP {action} returned invalid JSON") from exc
        if not isinstance(result, dict):
            raise CDPError(f"CDP {action} returned a non-object response")
        if result.get("error"):
            raise CDPError(str(result["error"]))
        return result

    def info(self) -> dict[str, Any]:
        return self._run("info")

    def eval(self, expression: str) -> Any:
        return self._run("eval", expression=expression).get("result")

    def navigate(self, url: str) -> dict[str, Any]:
        return self._run("navigate", url=url)

    def fetch(self, url: str) -> dict[str, Any]:
        return self._run("fetch", url=url)

    def fetch_binary(self, url: str, destination: str | Path, *, allowed_root: str | Path | None = None) -> Path:
        result = self._run("fetchBinary", url=url)
        encoded = result.get("data", result.get("base64"))
        if not isinstance(encoded, str):
            raise CDPError("CDP fetchBinary returned no base64 data")
        try:
            data = base64.b64decode(encoded, validate=True)
        except (ValueError, TypeError) as exc:
            raise CDPError("CDP fetchBinary returned invalid base64") from exc
        root = Path(allowed_root) if allowed_root else self.config.staging_path
        target = Path(destination)
        if not target.is_absolute():
            target = root / target
        return write_bytes_noclobber(target, data, allowed_root=root)

    # Keep the protocol spelling available to callers using the Node action.
    fetchBinary = fetch_binary


__all__ = ["CDPClient", "CDPError", "discover_cdp_url"]
