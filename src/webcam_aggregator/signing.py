"""HMAC signing of proxied manifest and segment URLs; the key is per-process."""

from __future__ import annotations

import hashlib
import hmac
import secrets

_KEY = secrets.token_bytes(32)  # per-process; signed URLs don't survive a restart


def sign(entry_id: str, url: str) -> str:
    """Return the signature for `url` served under the stream `entry_id`."""
    # length-prefixed, so no other (id, url) pair makes the same message
    message = f"{len(entry_id)}:{entry_id}{url}".encode()
    return hmac.new(_KEY, message, hashlib.sha256).hexdigest()[:32]


def verify(entry_id: str, url: str, sig: str) -> bool:
    """Return whether `sig` is the signature for `url` under `entry_id`."""
    # as bytes: compare_digest refuses a str holding non-ASCII, and `sig` is
    # whatever the request carried
    return hmac.compare_digest(sign(entry_id, url).encode(), sig.encode())
