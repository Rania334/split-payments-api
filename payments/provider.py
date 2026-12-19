"""A pretend card provider, so the project runs with no account and no real money.

It behaves like a real one where it matters: charges finish later, the result arrives
as a signed webhook, and the same event can arrive twice, late or out of order.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
import uuid
from dataclasses import dataclass, field

MAX_AGE_SECONDS = 300


class BadSignature(Exception):
    pass


def sign(secret: str, body: bytes, timestamp: int) -> str:
    return hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()


def verify(secret: str, body: bytes, timestamp: str, signature: str, at: float | None = None) -> None:
    """Reject a webhook that was changed, forged, or is too old to trust."""
    try:
        ts = int(timestamp)
    except ValueError:
        raise BadSignature("bad timestamp") from None
    if abs((time.time() if at is None else at) - ts) > MAX_AGE_SECONDS:
        raise BadSignature("too old")
    if not hmac.compare_digest(sign(secret, body, ts).encode(), signature.encode()):
        raise BadSignature("signature does not match")


@dataclass
class FakeProvider:
    secret: str
    charges: dict[str, dict] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def create_charge(self, amount_cents: int, currency: str, key: str) -> str:
        """The same key always returns the same charge, as real providers do."""
        with self._lock:
            for ref, c in self.charges.items():
                if c["key"] == key:
                    return ref
            ref = f"ch_{uuid.uuid4().hex[:16]}"
            self.charges[ref] = {"key": key, "amount_cents": amount_cents, "currency": currency, "status": "pending"}
            return ref

    def finish(self, ref: str, success: bool = True) -> tuple[bytes, dict[str, str]]:
        """Finish a charge. Returns the webhook body and headers the provider would send."""
        c = self.charges[ref]
        c["status"] = "paid" if success else "failed"
        body = json.dumps({"event_id": f"evt_{uuid.uuid4().hex[:16]}", "charge": ref, "status": c["status"],
                           "amount_cents": c["amount_cents"], "currency": c["currency"]}).encode()
        ts = int(time.time())
        return body, {"X-Timestamp": str(ts), "X-Signature": sign(self.secret, body, ts)}

    def status(self, ref: str) -> dict | None:
        return self.charges.get(ref)
