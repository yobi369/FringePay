"""Provider webhook signature verification helpers."""

from __future__ import annotations

import hashlib
import hmac
import time


class InvalidWebhookSignature(ValueError):
    """Raised when a provider webhook signature is malformed or invalid."""


class StaleWebhookSignature(InvalidWebhookSignature):
    """Raised when a correctly formatted signature is outside the time window."""


def verify_hmac_webhook(
    secret: str,
    signature_header: str,
    body: bytes,
    *,
    tolerance_seconds: int = 300,
    now: int | None = None,
) -> None:
    """Verify an unambiguous timestamped HMAC-SHA256 signature over timestamp plus body."""
    if not secret:
        raise InvalidWebhookSignature("webhook secret is not configured")
    if tolerance_seconds < 0:
        raise ValueError("webhook timestamp tolerance cannot be negative")

    fields: dict[str, str] = {}
    for item in signature_header.split(","):
        key, separator, value = item.strip().partition("=")
        if not separator or not key or not value or key in fields:
            raise InvalidWebhookSignature("malformed webhook signature")
        fields[key] = value

    if set(fields) != {"t", "v1"}:
        raise InvalidWebhookSignature("malformed webhook signature")

    timestamp_text = fields["t"]
    supplied_signature = fields["v1"]
    if not timestamp_text.isascii() or not timestamp_text.isdecimal():
        raise InvalidWebhookSignature("malformed webhook signature")
    if len(supplied_signature) != 64 or any(
        character not in "0123456789abcdef" for character in supplied_signature
    ):
        raise InvalidWebhookSignature("malformed webhook signature")

    timestamp = int(timestamp_text)
    current_time = int(time.time()) if now is None else now
    if abs(current_time - timestamp) > tolerance_seconds:
        raise StaleWebhookSignature("webhook signature timestamp is outside tolerance")

    signed_payload = timestamp_text.encode("ascii") + b"." + body
    expected_signature = hmac.new(
        secret.encode("utf-8"),
        signed_payload,
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(supplied_signature, expected_signature):
        raise InvalidWebhookSignature("webhook signature does not match")


def sign_outbound_webhook(secret: str, body: bytes, *, timestamp: int | None = None) -> str:
    """Create a timestamped signature header for an outbound merchant event."""
    issued_at = int(time.time()) if timestamp is None else timestamp
    signed_payload = str(issued_at).encode("ascii") + b"." + body
    digest = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    return f"t={issued_at},v1={digest}"


async def validate_webhook_url(url: str) -> None:
    """Require HTTPS and reject local/private destinations before delivery.

    Deployments should additionally enforce outbound network egress policy. DNS is
    checked on every delivery, but application-level DNS checks alone cannot fully
    eliminate DNS-rebinding races between resolution and socket connection.
    """
    import asyncio
    import ipaddress
    import socket
    from urllib.parse import urlsplit

    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or parsed.port not in (None, 443)
    ):
        raise ValueError(
            "webhook URL must use HTTPS on the default port without credentials or fragment"
        )
    hostname = parsed.hostname.rstrip(".").lower()
    if hostname == "localhost" or hostname.endswith(
        (".localhost", ".local", ".internal", ".test")
    ):
        raise ValueError("webhook URL cannot target a local or reserved hostname")
    try:
        literal = ipaddress.ip_address(hostname)
    except ValueError:
        literal = None
    if literal is not None:
        if not literal.is_global:
            raise ValueError("webhook URL cannot target a non-public IP address")
        raise ValueError("webhook URL must use a public DNS hostname, not an IP literal")

    try:
        records = await asyncio.to_thread(
            socket.getaddrinfo, hostname, 443, type=socket.SOCK_STREAM
        )
    except OSError as exc:
        raise ValueError("webhook hostname could not be resolved") from exc
    addresses = {record[4][0] for record in records}
    if not addresses:
        raise ValueError("webhook hostname has no address records")
    for address in addresses:
        if not ipaddress.ip_address(address).is_global:
            raise ValueError("webhook hostname resolves to a non-public IP address")
