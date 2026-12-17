"""Checks that an HTTPS call came from Sim Hours and is fresh (Standard Webhooks).

Sim Hours sends on every request:
  webhook-id:        unique per message; a retry re-sends the same id (new timestamp, new signature)
  webhook-timestamp: unix seconds
  webhook-signature: v1,<base64 HMAC-SHA256 of "{webhook-id}.{webhook-timestamp}.{raw body}">
                     (space-separated if several, e.g. during secret rotation)
keyed with the whsec_... secret. Calls more than 5 minutes off are refused.

A repeated webhook-id is not rejected: it gets the first answer back (see WebhookReplayCache).
Over the relay transport nothing is signed; the relay key authenticates the connection instead.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import time
from typing import Awaitable, Callable, Protocol

Scope = dict
Receive = Callable[[], Awaitable[dict]]
Send = Callable[[dict], Awaitable[None]]


class SignatureError(Exception):
    pass


def secret_keys(secret: str) -> list[bytes]:
    """HMAC keys to try. Standard Webhooks: the base64 part after "whsec_", decoded.
    Also the raw secret string, in case the server keys with it as-is."""
    keys = []
    if secret.startswith("whsec_"):
        try:
            keys.append(base64.b64decode(secret[len("whsec_"):], validate=True))
        except (binascii.Error, ValueError):
            pass
    keys.append(secret.encode())
    return keys


def _mac(key: bytes, msg_id: str, ts: str, body: bytes) -> str:
    return base64.b64encode(hmac.new(key, f"{msg_id}.{ts}.".encode() + body, hashlib.sha256).digest()).decode()


def sign(secret: str, msg_id: str, body: bytes, t: int | None = None) -> dict[str, str]:
    """Headers for a signed request, as Sim Hours sends them. Used by our own test client."""
    ts = str(int(time.time()) if t is None else t)
    return {"webhook-id": msg_id, "webhook-timestamp": ts,
            "webhook-signature": "v1," + _mac(secret_keys(secret)[0], msg_id, ts, body)}


def verify_signature(secret: str, headers: dict[str, str], body: bytes, tolerance_s: int,
                     now: float | None = None) -> str:
    """Raise SignatureError unless the headers sign this body. Returns the webhook-id."""
    msg_id = headers.get("webhook-id")
    ts = headers.get("webhook-timestamp")
    sig = headers.get("webhook-signature")
    if not msg_id or not ts or not sig:
        raise SignatureError("missing webhook-id, webhook-timestamp or webhook-signature")
    try:
        t = int(ts)
    except ValueError:
        raise SignatureError("bad timestamp") from None
    now = time.time() if now is None else now
    if abs(now - t) > tolerance_s:
        raise SignatureError("timestamp too far from now")
    given = [part.split(",", 1)[1] for part in sig.split() if part.startswith("v1,")]
    for key in secret_keys(secret):
        expected = _mac(key, msg_id, ts, body)
        if any(hmac.compare_digest(expected, g) for g in given):
            return msg_id
    raise SignatureError("signature mismatch")


class ResponseStore(Protocol):
    def get_webhook_response(self, webhook_id: str) -> dict | None: ...
    def save_webhook_response(self, webhook_id: str, response: dict) -> None: ...


class SimHoursAuthMiddleware:
    """ASGI middleware for the HTTPS transport.

    1. Reads the whole raw body (the HMAC covers the exact bytes) and checks the signature.
    2. A webhook-id seen before gets the first stored response back, without running again.
       A repeat that arrives while the first is still running waits for it.
    Only successful answers are stored: if the first attempt failed, the retry runs again
    (tools are idempotent on order_id / request_id underneath, so that cannot act twice).
    Paths in `open_paths` (health checks) skip all of this.
    """

    def __init__(self, app, secret: str, tolerance_s: int, store: ResponseStore | None = None,
                 open_paths: tuple[str, ...] = ("/health",), enabled: bool = True,
                 own_auth_prefixes: tuple[str, ...] = ("/webhooks/",)):
        self.app = app
        self.secret = secret
        self.tolerance_s = tolerance_s
        self.store = store
        self.open_paths = open_paths
        self.enabled = enabled
        # Routes that check their own signature with another secret (world webhooks: world.webhook_secret)
        self.own_auth_prefixes = own_auth_prefixes
        self._locks: dict[str, asyncio.Lock] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (scope["type"] != "http" or scope["path"] in self.open_paths
                or scope["path"].startswith(self.own_auth_prefixes)):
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
        msg_id = headers.get("webhook-id")
        if self.enabled:
            try:
                msg_id = verify_signature(self.secret, headers, body, self.tolerance_s)
            except SignatureError as e:
                await _send_json(send, 401, {"error": "unauthorized", "detail": str(e)})
                return

        async def run_inner(capture: dict | None) -> None:
            replayed = False

            async def replay() -> dict:
                nonlocal replayed
                if not replayed:
                    replayed = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return await receive()

            async def send_capturing(message: dict) -> None:
                if capture is not None:
                    if message["type"] == "http.response.start":
                        capture["status"] = message["status"]
                        capture["headers"] = [[k.decode(), v.decode()] for k, v in message.get("headers", [])]
                    elif message["type"] == "http.response.body":
                        capture["body"] = capture.get("body", "") + message.get("body", b"").decode()
                await send(message)

            await self.app(scope, replay, send_capturing)

        if not msg_id or self.store is None or scope["method"] != "POST":
            await run_inner(None)
            return

        lock = self._locks.setdefault(msg_id, asyncio.Lock())
        async with lock:
            first = self.store.get_webhook_response(msg_id)
            if first:
                await send({"type": "http.response.start", "status": first["status"],
                            "headers": [(k.encode(), v.encode()) for k, v in first["headers"]]})
                await send({"type": "http.response.body", "body": first["body"].encode()})
                return
            capture: dict = {}
            await run_inner(capture)
            if _is_success(capture):
                self.store.save_webhook_response(msg_id, capture)
        self._locks.pop(msg_id, None)


def _is_success(resp: dict) -> bool:
    """A 2xx JSON-RPC answer that is not an error. Notifications (202, empty) are not stored."""
    if resp.get("status") != 200 or not resp.get("body"):
        return False
    try:
        msg = json.loads(resp["body"])
    except json.JSONDecodeError:
        return False
    result = msg.get("result") if isinstance(msg, dict) else None
    return isinstance(result, dict) and not result.get("isError")


async def _send_json(send: Send, status: int, payload: dict) -> None:
    data = json.dumps(payload).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(data)).encode())]})
    await send({"type": "http.response.body", "body": data})
