"""Checks that a call came from Sim Hours and is fresh.

Sim Hours sends:
  Authorization: Bearer <registration secret>
  X-SimHours-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256 of "<t>.<raw body>">
keyed with the same secret (RFC 2104).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Awaitable, Callable

Scope = dict
Receive = Callable[[], Awaitable[dict]]
Send = Callable[[dict], Awaitable[None]]


class SignatureError(Exception):
    pass


def sign(secret: str, body: bytes, t: int | None = None) -> str:
    """Build a signature header value. Used by our own test client."""
    t = int(time.time()) if t is None else t
    mac = hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={t},v1={mac}"


def verify_signature(secret: str, header: str | None, body: bytes, tolerance_s: int, now: float | None = None) -> None:
    if not header:
        raise SignatureError("missing X-SimHours-Signature")
    parts: dict[str, list[str]] = {}
    for item in header.split(","):
        k, sep, v = item.strip().partition("=")
        if sep:
            parts.setdefault(k, []).append(v)
    try:
        t = int(parts["t"][0])
    except (KeyError, ValueError):
        raise SignatureError("bad timestamp") from None
    now = time.time() if now is None else now
    if abs(now - t) > tolerance_s:
        raise SignatureError("stale signature")
    expected = hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    # Accept any v1 value that matches (allows secret rotation with two signatures).
    if not any(hmac.compare_digest(expected, v) for v in parts.get("v1", [])):
        raise SignatureError("signature mismatch")


def verify_bearer(secret: str, header: str | None) -> None:
    if not header or not header.startswith("Bearer "):
        raise SignatureError("missing bearer token")
    if not hmac.compare_digest(header[len("Bearer "):].encode(), secret.encode()):
        raise SignatureError("bad bearer token")


class SimHoursAuthMiddleware:
    """ASGI middleware: Bearer on every request, HMAC on every request with a body.

    It reads the whole raw body first (the HMAC covers the exact bytes), then replays it
    to the inner app. Paths in `open_paths` (health checks) skip the check.
    """

    def __init__(self, app, secret: str, tolerance_s: int, open_paths: tuple[str, ...] = ("/health",), enabled: bool = True):
        self.app = app
        self.secret = secret
        self.tolerance_s = tolerance_s
        self.open_paths = open_paths
        self.enabled = enabled

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self.enabled or scope["path"] in self.open_paths:
            await self.app(scope, receive, send)
            return

        body = b""
        more = True
        while more:
            msg = await receive()
            if msg["type"] == "http.disconnect":
                return
            body += msg.get("body", b"")
            more = msg.get("more_body", False)

        headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
        try:
            verify_bearer(self.secret, headers.get("authorization"))
            # POST carries the JSON-RPC body; sign-check it. Body-less GET/DELETE are checked
            # only if Sim Hours sends a signature on them.
            if scope["method"] == "POST" or "x-simhours-signature" in headers:
                verify_signature(self.secret, headers.get("x-simhours-signature"), body, self.tolerance_s)
        except SignatureError as e:
            payload = json.dumps({"error": "unauthorized", "detail": str(e)}).encode()
            await send({"type": "http.response.start", "status": 401,
                        "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())]})
            await send({"type": "http.response.body", "body": payload})
            return

        replayed = False

        async def replay() -> dict:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)
