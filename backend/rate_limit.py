"""Throttle failed logins so passwords can't be guessed by brute force.

Two limits, both counted over a sliding 15-minute window and only on FAILED
attempts (a successful login clears that username's count):

- per username: 5 failures  -> that username is locked until the window clears
- per client IP: 20 failures -> that client is locked until the window clears

Kept in memory, which is right for this deployment: a single uvicorn worker.
With several workers each would keep its own counts (limits multiply by the
worker count), so move this to Postgres/Redis before adding workers.
"""
from __future__ import annotations

import ipaddress
import logging
import math
import threading
import time
from collections import deque

from fastapi import HTTPException, Request

WINDOW_SECONDS = 15 * 60
MAX_FAILS_PER_USER = 5
MAX_FAILS_PER_IP = 20
_MAX_KEYS = 10_000  # cap memory if someone sprays thousands of usernames

log = logging.getLogger(__name__)
_lock = threading.Lock()
_fails: dict[str, deque[float]] = {}


def client_ip(request: Request) -> str | None:
    """The client's public IP, or None if we can't tell.

    Requests arrive via Tailscale Funnel -> nginx -> here, and each proxy
    appends to X-Forwarded-For. A client can put anything at the front of
    that header, so take the RIGHTMOST public address (the one our own
    proxies recorded), not the leftmost.

    If no public address is present (tailnet or LAN traffic, or a proxy that
    doesn't pass the client on), return None and skip the per-IP limit:
    otherwise every such request would share one bucket and a single
    attacker could lock the whole family out.
    """
    chain = [p.strip() for p in request.headers.get("x-forwarded-for", "").split(",") if p.strip()]
    for candidate in reversed(chain):
        try:
            ip = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        if ip.is_global:
            return str(ip)
    host = request.client.host if request.client else None
    try:
        if host and ipaddress.ip_address(host).is_global:
            return host
    except ValueError:
        pass
    return None


def _recent(key: str, now: float) -> deque[float]:
    q = _fails.get(key)
    if q is None:
        return deque()
    while q and now - q[0] >= WINDOW_SECONDS:
        q.popleft()
    if not q:
        _fails.pop(key, None)
    return q


def _keys(username: str, ip: str | None) -> list[tuple[str, int]]:
    keys = [(f"u:{username.lower()}", MAX_FAILS_PER_USER)]
    if ip:
        keys.append((f"ip:{ip}", MAX_FAILS_PER_IP))
    return keys


def check(username: str, ip: str | None) -> None:
    """Raise 429 if this username or client is locked out."""
    now = time.monotonic()
    with _lock:
        for key, limit in _keys(username, ip):
            q = _recent(key, now)
            if len(q) >= limit:
                wait = max(1, math.ceil((q[0] + WINDOW_SECONDS - now) / 60))
                log.warning("login locked: %s (%d failures in 15 min)", key, len(q))
                raise HTTPException(
                    status_code=429,
                    detail=f"Too many failed login attempts. Try again in {wait} minute{'s' if wait != 1 else ''}.",
                    headers={"Retry-After": str(wait * 60)},
                )


def record_failure(username: str, ip: str | None) -> None:
    now = time.monotonic()
    with _lock:
        if len(_fails) > _MAX_KEYS:
            for key in list(_fails):
                _recent(key, now)
        for key, _ in _keys(username, ip):
            _fails.setdefault(key, deque()).append(now)


def record_success(username: str) -> None:
    with _lock:
        _fails.pop(f"u:{username.lower()}", None)


def reset() -> None:
    """For tests."""
    with _lock:
        _fails.clear()
