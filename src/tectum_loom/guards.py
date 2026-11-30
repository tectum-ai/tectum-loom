"""Call guards — everything that wraps a tool invocation regardless of backend.

Order for each call:

    AccessVerifier      if a Cloudflare Access assertion is present it decides,
                        and a bad one is fatal — no fallback (fail closed)
    KeyRing.authorise   otherwise: who is calling, may they touch this namespace?
    TokenBucket.take    per-caller, per-namespace rate limit
    Breaker.admit       fail fast while a backend is degraded
    → connector.invoke
    Breaker.report      success resets, failures accumulate
    CallLog.record      latency / outcome ring buffer + Prometheus counters

`credential` is the secret; `caller` is a non-secret label derived from it. Only the
label ever reaches the rate limiter, the call log or the log lines — the secret is
checked and dropped.
"""

from __future__ import annotations

import hashlib
import logging
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from .access import AccessError, AccessVerifier
from .config import GatewaySettings, ScopedKey

log = logging.getLogger("tectum_loom.guards")


class NotAuthorised(PermissionError):
    pass


class RateLimited(RuntimeError):
    pass


class BackendOpen(RuntimeError):
    """The circuit for a namespace is open."""


def caller_label(credential: str, fallback: str = "anonymous") -> str:
    """Short, non-reversible label for a credential — safe for logs and metrics."""
    if not credential:
        return fallback
    return "key:" + hashlib.sha256(credential.encode()).hexdigest()[:8]


# ── auth ─────────────────────────────────────────────────────────────────────

class KeyRing:
    """Master key (all namespaces) plus optional scoped keys."""

    def __init__(self, master: str, scoped: list[ScopedKey] | None = None,
                 allow_anonymous: bool = False):
        self._master = master
        self._scoped = {k.key: k for k in (scoped or [])}
        self._allow_anonymous = allow_anonymous

    def authorise(self, credential: str, namespace: str) -> None:
        if not credential:
            if self._allow_anonymous:
                return
            raise NotAuthorised("missing API key — pass `agent_key` or an Authorization: Bearer header")
        if self._master and credential == self._master:
            return
        scoped = self._scoped.get(credential)
        if scoped is None:
            raise NotAuthorised("unknown API key")
        if "*" not in scoped.namespaces and namespace not in scoped.namespaces:
            raise NotAuthorised(f"key not permitted for namespace {namespace!r}")

    def label(self, credential: str, fallback: str = "anonymous") -> str:
        scoped = self._scoped.get(credential)
        if scoped and scoped.label:
            return scoped.label
        return caller_label(credential, fallback)


# ── rate limit ───────────────────────────────────────────────────────────────

class TokenBucket:
    """Per (caller, namespace) bucket refilled continuously to `rpm` tokens/minute."""

    def __init__(self, rpm: int = 120, clock: Callable[[], float] = time.monotonic):
        self._rpm = max(1, rpm)
        self._clock = clock
        self._level: dict[str, float] = {}
        self._seen: dict[str, float] = {}

    def take(self, caller: str, namespace: str) -> None:
        key = f"{caller}|{namespace}"
        now = self._clock()
        level = self._level.get(key, float(self._rpm))
        last = self._seen.get(key, now)
        level = min(float(self._rpm), level + (now - last) * self._rpm / 60.0)
        if level < 1.0:
            self._level[key], self._seen[key] = level, now
            raise RateLimited(f"rate limit ({self._rpm}/min) exceeded for {caller} on {namespace}")
        self._level[key], self._seen[key] = level - 1.0, now


# ── circuit breaker ──────────────────────────────────────────────────────────

class Breaker:
    """Per-namespace closed → open → half-open state machine."""

    def __init__(self, threshold: int = 3, reset_after: float = 30.0,
                 clock: Callable[[], float] = time.monotonic):
        self._threshold = max(1, threshold)
        self._reset_after = reset_after
        self._clock = clock
        self._failures: dict[str, int] = defaultdict(int)
        self._opened: dict[str, float] = {}

    def admit(self, namespace: str) -> None:
        opened = self._opened.get(namespace)
        if opened is None:
            return
        elapsed = self._clock() - opened
        if elapsed >= self._reset_after:
            # half-open: let one probe through
            del self._opened[namespace]
            self._failures[namespace] = self._threshold - 1
            return
        raise BackendOpen(f"{namespace} is unavailable — circuit open, retry in "
                          f"{int(self._reset_after - elapsed)}s")

    def report(self, namespace: str, ok: bool) -> None:
        if ok:
            self._failures[namespace] = 0
            self._opened.pop(namespace, None)
            return
        self._failures[namespace] += 1
        if self._failures[namespace] >= self._threshold and namespace not in self._opened:
            self._opened[namespace] = self._clock()
            log.warning("[%s] circuit OPEN after %d failures", namespace, self._failures[namespace])

    def state(self) -> dict[str, str]:
        now = self._clock()
        return {ns: f"open ({max(0, int(self._reset_after - (now - t)))}s left)"
                for ns, t in self._opened.items()}


# ── call log / metrics ───────────────────────────────────────────────────────

@dataclass
class Call:
    namespace: str
    tool: str
    caller: str
    latency_ms: float
    ok: bool
    error: str | None = None
    at: float = field(default_factory=time.time)


class CallLog:
    """Ring buffer of recent calls plus running totals per tool."""

    def __init__(self, keep: int = 5000, metric_prefix: str = "loom"):
        self._recent: deque[Call] = deque(maxlen=keep)
        self._prefix = metric_prefix
        self._totals: dict[str, dict[str, float]] = defaultdict(
            lambda: {"calls": 0, "errors": 0, "latency_sum": 0.0, "latency_max": 0.0})

    def record(self, call: Call) -> None:
        self._recent.append(call)
        t = self._totals[f"{call.namespace}__{call.tool}"]
        t["calls"] += 1
        t["errors"] += 0 if call.ok else 1
        t["latency_sum"] += call.latency_ms
        t["latency_max"] = max(t["latency_max"], call.latency_ms)

    def summary(self) -> list[dict[str, Any]]:
        rows = []
        for key, t in self._totals.items():
            ns, _, tool = key.partition("__")
            n = int(t["calls"])
            rows.append({
                "namespace": ns, "tool": tool, "calls": n, "errors": int(t["errors"]),
                "error_rate": round(t["errors"] / n, 3) if n else 0.0,
                "avg_latency_ms": round(t["latency_sum"] / n, 1) if n else 0.0,
                "max_latency_ms": round(t["latency_max"], 1),
            })
        rows.sort(key=lambda r: r["calls"], reverse=True)
        return rows

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        items = list(self._recent)[-max(0, limit):]
        return [{"namespace": c.namespace, "tool": c.tool, "caller": c.caller,
                 "latency_ms": round(c.latency_ms, 1), "ok": c.ok, "error": c.error,
                 "timestamp": c.at} for c in items]

    def prometheus(self) -> str:
        p = self._prefix
        out = [f"# TYPE {p}_calls_total counter", f"# TYPE {p}_errors_total counter",
               f"# TYPE {p}_latency_avg_ms gauge", f"# TYPE {p}_latency_max_ms gauge"]
        for r in self.summary():
            lbl = f'namespace="{r["namespace"]}",tool="{r["tool"]}"'
            out.append(f'{p}_calls_total{{{lbl}}} {r["calls"]}')
            out.append(f'{p}_errors_total{{{lbl}}} {r["errors"]}')
            out.append(f'{p}_latency_avg_ms{{{lbl}}} {r["avg_latency_ms"]}')
            out.append(f'{p}_latency_max_ms{{{lbl}}} {r["max_latency_ms"]}')
        return "\n".join(out) + "\n"


# ── the chain ────────────────────────────────────────────────────────────────

Invoke = Callable[[str, dict[str, Any]], Awaitable[Any]]


class Guards:
    def __init__(self, keys: KeyRing, bucket: TokenBucket, breaker: Breaker, calls: CallLog,
                 default_caller: str = "anonymous", access: AccessVerifier | None = None):
        self.keys, self.bucket, self.breaker, self.calls = keys, bucket, breaker, calls
        self.default_caller = default_caller
        self.access = access

    @classmethod
    def from_settings(cls, g: GatewaySettings) -> "Guards":
        return cls(
            keys=KeyRing(g.auth_key, g.scoped_keys, g.allow_anonymous),
            bucket=TokenBucket(g.rate_limit_rpm),
            breaker=Breaker(g.breaker_threshold, g.breaker_reset_s),
            calls=CallLog(),
            default_caller=g.default_caller,
            access=AccessVerifier(g.access) if g.access.enabled else None,
        )

    async def run(self, namespace: str, tool: str, args: dict[str, Any],
                  credential: str, invoke: Invoke, access_token: str = "") -> Any:
        # A Cloudflare Access assertion, when present and verification is configured,
        # is the authority on identity. It is checked INSTEAD of the key, and a bad
        # one aborts the call — it never degrades to the key path or to anonymous.
        use_access = bool(access_token) and self.access is not None
        caller = ("access:unverified" if use_access
                  else self.keys.label(credential, self.default_caller))
        started = time.monotonic()
        error: str | None = None
        touched_backend = False
        try:
            if use_access:
                try:
                    identity = await self.access.verify_and_authorise(access_token)
                except AccessError as e:
                    raise NotAuthorised(f"Cloudflare Access: {e.message}") from None
                caller = identity.label
            else:
                self.keys.authorise(credential, namespace)
            self.bucket.take(caller, namespace)
            self.breaker.admit(namespace)
            touched_backend = True
            result = await invoke(tool, args)
            self.breaker.report(namespace, True)
            return result
        except Exception as e:  # noqa: BLE001 — every failure is recorded, then re-raised
            error = f"{type(e).__name__}: {e}"
            if touched_backend:
                self.breaker.report(namespace, False)
            raise
        finally:
            ms = (time.monotonic() - started) * 1000
            self.calls.record(Call(namespace, tool, caller, ms, error is None, error))
            log.info("[%s/%s] caller=%s %.0fms %s", namespace, tool, caller, ms,
                     "ok" if error is None else f"err {error}")
