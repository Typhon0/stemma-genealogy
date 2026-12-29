"""Persistent per-host throttling with Retry-After support."""

from __future__ import annotations

import math
import time
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

from ..config import USER_AGENT, StemmaConfig
from ..state_io import atomic_write_json, file_lock

DEFAULT_MAX_RETRY_AFTER_S = 3600.0
DEFAULT_MAX_REQUESTS_PER_HOUR = 300
DEFAULT_QUARANTINE_403_S = 7200.0
_WINDOW_S = 3600.0


class QuarantinedHostError(RuntimeError):
    """Raised when a host is under automatic quarantine (e.g. after HTTP 403)."""


class RateLimitError(RuntimeError):
    """Raised when the hourly request budget is exhausted in non-blocking mode."""


def host_for(url_or_host: str) -> str:
    """Return a lowercase host for either a URL or a bare host name."""

    value = url_or_host.strip()
    parsed = urlsplit(value if "://" in value else f"//{value}")
    return (parsed.hostname or value).lower()


def retry_after_seconds(
    value: Any,
    *,
    now: float | None = None,
    max_seconds: float = DEFAULT_MAX_RETRY_AFTER_S,
) -> float:
    """Parse delta-seconds or an HTTP-date into non-negative seconds.

    Non-finite values (``inf``/``nan``) are rejected, negative values clamp
    to ``0.0``, and the result is capped at ``max_seconds``.
    """

    if value is None:
        return 0.0
    current = time.time() if now is None else now
    text = str(value).strip()
    try:
        seconds = float(text)
    except ValueError:
        seconds = None
    if seconds is not None:
        if not math.isfinite(seconds):
            raise ValueError(f"Invalid Retry-After value: {value}")
        return min(max(0.0, seconds), float(max_seconds))
    try:
        parsed = parsedate_to_datetime(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        delay = parsed.timestamp() - current
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"Invalid Retry-After value: {value}") from exc
    if not math.isfinite(delay):
        raise ValueError(f"Invalid Retry-After value: {value}")
    return min(max(0.0, delay), float(max_seconds))


def _header_value(headers: Any, name: str) -> Any:
    """Case-insensitive header lookup."""

    if not isinstance(headers, Mapping):
        return None
    lowered = name.lower()
    for key, value in headers.items():
        if str(key).lower() == lowered:
            return value
    return None


def _state_dir(config: Any = None, state_dir: str | Path | None = None) -> Path:
    if state_dir is not None:
        return Path(state_dir).expanduser().resolve()
    cfg = config if isinstance(config, StemmaConfig) else StemmaConfig.load(config)
    return cfg.state_path.resolve()


class Throttle:
    """A flock-protected persistent schedule for one or more hosts.

    Besides the per-host ``min_delay_s`` spacing and server-requested
    ``Retry-After`` delays, the throttle tracks a sliding one-hour request
    budget per host (``max_requests_per_hour``) and an automatic quarantine
    after an HTTP 403 (``quarantine_403_s``).  A quarantined host raises
    :class:`QuarantinedHostError` from :meth:`wait` immediately instead of
    sleeping through the quarantine.
    """

    def __init__(
        self,
        config: Any = None,
        *,
        state_dir: str | Path | None = None,
        min_delay_s: float | None = None,
        user_agent: str = USER_AGENT,
        clock: Any = None,
        sleep: Any = None,
        max_retry_after_s: float | None = None,
        max_requests_per_hour: int | None = None,
        quarantine_403_s: float | None = None,
        block_on_budget: bool = True,
    ):
        self.config = config if isinstance(config, StemmaConfig) else None
        self.state_dir = _state_dir(config, state_dir)
        connectors = self.config.connectors if self.config else {}
        configured_delay = connectors.get("min_delay_s", 1.5) if self.config else 1.5
        self.min_delay_s = float(configured_delay if min_delay_s is None else min_delay_s)
        self.user_agent = user_agent
        self.clock = clock or time.time
        self.sleep = sleep or time.sleep
        self.max_retry_after_s = float(
            connectors.get("max_retry_after_s", DEFAULT_MAX_RETRY_AFTER_S)
            if max_retry_after_s is None
            else max_retry_after_s
        )
        configured_budget = connectors.get("max_requests_per_hour", DEFAULT_MAX_REQUESTS_PER_HOUR)
        self.max_requests_per_hour = int(configured_budget if max_requests_per_hour is None else max_requests_per_hour)
        self.quarantine_403_s = float(
            connectors.get("quarantine_403_s", DEFAULT_QUARANTINE_403_S)
            if quarantine_403_s is None
            else quarantine_403_s
        )
        self.block_on_budget = block_on_budget
        self.path = self.state_dir / "rate_limits.json"
        self.lock_path = self.state_dir / "rate_limits.lock"

    def _read(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {"version": 1, "hosts": {}}
        import json

        value = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or not isinstance(value.get("hosts", {}), dict):
            raise ValueError("rate_limits.json must contain a hosts mapping")
        value.setdefault("hosts", {})
        return value

    def wait(self, url_or_host: str) -> float:
        """Reserve a host slot, sleeping outside the state-file lock.

        Raises :class:`QuarantinedHostError` immediately when the host is
        quarantined, and :class:`RateLimitError` when the hourly budget is
        exhausted in non-blocking mode; otherwise waits until the oldest
        in-window request expires.
        """

        host = host_for(url_or_host)
        waited = 0.0
        while True:
            with file_lock(self.lock_path):
                state = self._read()
                entry = state["hosts"].get(host, {})
                now = self.clock()
                quarantine_until = float(entry.get("quarantine_until", 0) or 0)
                if quarantine_until > now:
                    raise QuarantinedHostError(
                        f"Host {host} is quarantined for {quarantine_until - now:.0f}s more (HTTP 403)"
                    )
                next_allowed = float(entry.get("next_allowed", 0))
                delay = max(0.0, next_allowed - now)
                requests_ts = [
                    float(ts) for ts in entry.get("requests_ts", []) if now - float(ts) < _WINDOW_S
                ]
                if self.max_requests_per_hour > 0 and len(requests_ts) >= self.max_requests_per_hour:
                    budget_delay = min(requests_ts) + _WINDOW_S - now
                    if budget_delay > 0:
                        if not self.block_on_budget:
                            raise RateLimitError(
                                f"Host {host} exhausted its {self.max_requests_per_hour} requests/hour budget"
                            )
                        delay = max(delay, budget_delay)
                if delay <= 0:
                    requests_ts.append(now)
                    state["hosts"][host] = {
                        **entry,
                        "next_allowed": now + self.min_delay_s,
                        "requests_ts": requests_ts,
                        "min_delay_s": self.min_delay_s,
                        "user_agent": self.user_agent,
                    }
                    atomic_write_json(self.path, state)
                    return waited
            self.sleep(delay)
            waited += delay

    throttle = wait

    def record_response(
        self,
        url_or_host: str,
        response: Any = None,
        retry_after: Any = None,
        *,
        status: int | None = None,
    ) -> float:
        """Persist a server-requested delay from a response or header value.

        An HTTP 403 response additionally quarantines the host for
        ``quarantine_403_s`` seconds.  Header lookup is case-insensitive.
        """

        host = host_for(url_or_host)
        headers = retry_after
        if headers is None and response is not None:
            if isinstance(response, Mapping):
                headers = response.get("headers", response)
                if status is None:
                    raw_status = response.get("status", response.get("status_code"))
                    status = int(raw_status) if raw_status is not None else None
            else:
                headers = getattr(response, "headers", {})
                if status is None:
                    raw_status = getattr(response, "status", getattr(response, "status_code", None))
                    status = int(raw_status) if raw_status is not None else None
            headers = _header_value(headers, "Retry-After")
        seconds = retry_after_seconds(headers, max_seconds=self.max_retry_after_s)
        with file_lock(self.lock_path):
            state = self._read()
            entry = state["hosts"].get(host, {})
            now = self.clock()
            next_allowed = max(float(entry.get("next_allowed", 0)), now + seconds, now + self.min_delay_s)
            updated = {
                **entry,
                "next_allowed": next_allowed,
                "retry_after_s": seconds,
                "min_delay_s": self.min_delay_s,
                "user_agent": self.user_agent,
            }
            if status == 403:
                quarantine_until = now + self.quarantine_403_s
                updated["quarantine_until"] = quarantine_until
                updated["next_allowed"] = max(next_allowed, quarantine_until)
            state["hosts"][host] = updated
            atomic_write_json(self.path, state)
        return seconds

    def headers(self) -> dict[str, str]:
        return {"User-Agent": self.user_agent, "Accept": "application/json, image/*, */*;q=0.1"}


RateLimiter = Throttle


def throttle(url_or_host: str, *, config: Any = None, state_dir: str | Path | None = None, **kwargs: Any) -> float:
    return Throttle(config, state_dir=state_dir, **kwargs).wait(url_or_host)


def record_retry_after(
    url_or_host: str,
    value: Any,
    *,
    config: Any = None,
    state_dir: str | Path | None = None,
    **kwargs: Any,
) -> float:
    return Throttle(config, state_dir=state_dir, **kwargs).record_response(url_or_host, retry_after=value)


__all__ = [
    "DEFAULT_MAX_REQUESTS_PER_HOUR",
    "DEFAULT_MAX_RETRY_AFTER_S",
    "DEFAULT_QUARANTINE_403_S",
    "QuarantinedHostError",
    "RateLimitError",
    "RateLimiter",
    "Throttle",
    "host_for",
    "record_retry_after",
    "retry_after_seconds",
    "throttle",
]
