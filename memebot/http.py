"""Rate-limited, retrying HTTP client. Every provider goes through this so the dashboard can
show connection health, and so API limits and outages are handled in one place."""
from __future__ import annotations

import threading
import time
from typing import Any, Callable

Transport = Callable[[str, str, dict | None, Any, dict, float], tuple[int, Any, dict]]


class ProviderError(Exception):
    def __init__(self, provider: str, message: str, status: int | None = None):
        super().__init__(f"{provider}: {message}")
        self.provider = provider
        self.status = status


def requests_transport() -> Transport:
    import requests

    session = requests.Session()

    def send(method: str, url: str, params: dict | None, body: Any, headers: dict, timeout: float):
        r = session.request(method, url, params=params, json=body, headers=headers, timeout=timeout)
        try:
            data = r.json()
        except ValueError:
            data = None
        return r.status_code, data, dict(r.headers)

    return send


class HttpClient:
    def __init__(self, name: str, base_url: str, rate_per_min: float = 60, timeout: float = 12,
                 headers: dict | None = None, retries: int = 3, transport: Transport | None = None,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.time,
                 cooldown_429: float = 0.0, fail_fast: bool = False):
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.min_interval = 60.0 / rate_per_min if rate_per_min else 0.0
        self.timeout = timeout
        self.headers = headers or {}
        self.retries = retries
        # When > 0, an HTTP 429 ("too many requests") makes EVERY caller of this client wait before
        # the next request, and the failed request is retried once only. Hammering a rate-limited
        # API just makes the block last longer.
        self.cooldown_429 = cooldown_429
        # fail_fast: while such a cooldown is running, callers get an error straight away instead
        # of sleeping through it, so one blocked feed can never stall the rest of the bot.
        self.fail_fast = fail_fast
        self._cooldown_until = 0.0
        self._transport = transport
        self._sleep = sleep
        self._clock = clock
        self._lock = threading.Lock()
        self._next_at = 0.0
        self.status: dict[str, Any] = {"name": name, "ok": None, "last_success": None, "last_error": None,
                                       "last_error_at": None, "latency_ms": None, "calls": 0, "errors": 0}

    def _throttle(self) -> None:
        with self._lock:
            t = self._clock()
            if self.fail_fast and t < self._cooldown_until:
                raise ProviderError(self.name, "HTTP 429", 429)      # still told to slow down: don't wait, don't ask
            wait = self._next_at - t
            self._next_at = max(t, self._next_at) + self.min_interval
        if wait > 0:
            self._sleep(wait)

    def _fail(self, msg: str) -> None:
        self.status.update(ok=False, last_error=msg[:200], last_error_at=self._clock())
        self.status["errors"] += 1

    def request(self, method: str, path: str, params: dict | None = None, body: Any = None,
                headers: dict | None = None) -> Any:
        if self._transport is None:
            self._transport = requests_transport()
        url = path if path.startswith("http") else f"{self.base_url}{path}"
        hdrs = {"Accept": "application/json", "User-Agent": "memebot/1.0", **self.headers, **(headers or {})}
        last = "unknown error"
        status_code: int | None = None
        for attempt in range(self.retries + 1):
            self._throttle()
            self.status["calls"] += 1
            t0 = self._clock()
            try:
                status_code, data, rh = self._transport(method, url, params, body, hdrs, self.timeout)
            except Exception as e:  # network error, timeout, DNS...
                last = f"network error: {type(e).__name__}"
                status_code = None
                self._fail(last)
                self._sleep(min(2 ** attempt, 8))
                continue
            if status_code == 200 and data is not None:
                self.status.update(ok=True, last_success=self._clock(),
                                   latency_ms=round((self._clock() - t0) * 1000))
                return data
            if status_code == 429 or (status_code is not None and status_code >= 500):
                last = f"HTTP {status_code}"
                self._fail(last)
                retry_after = 0.0
                try:
                    retry_after = float({k.lower(): v for k, v in rh.items()}.get("retry-after", 0))
                except (TypeError, ValueError):
                    pass
                if status_code == 429 and self.cooldown_429:
                    pause = min(max(retry_after, self.cooldown_429 * (attempt + 1)), 180)
                    with self._lock:
                        self._cooldown_until = self._clock() + pause
                        if not self.fail_fast:
                            self._next_at = max(self._next_at, self._cooldown_until)
                    if attempt >= 1 or self.fail_fast:
                        break
                    continue      # _throttle() does the waiting
                self._sleep(min(max(retry_after, 2 ** attempt), 30))
                continue
            last = f"HTTP {status_code}" if status_code != 200 else "response was not JSON"
            self._fail(last)
            break  # 4xx: retrying won't help
        raise ProviderError(self.name, last, status_code)

    def get(self, path: str, params: dict | None = None, headers: dict | None = None) -> Any:
        return self.request("GET", path, params=params, headers=headers)

    def post(self, path: str, body: Any, params: dict | None = None, headers: dict | None = None) -> Any:
        return self.request("POST", path, params=params, body=body, headers=headers)


def fnum(v: Any, default: float | None = None) -> float | None:
    """Safe float: API values arrive as strings, numbers or null."""
    try:
        if v is None or v == "":
            return default
        f = float(v)
        if f != f or f in (float("inf"), float("-inf")):
            return default
        return f
    except (TypeError, ValueError):
        return default
