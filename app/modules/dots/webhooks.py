"""Standard Webhooks signing & HTTPS delivery for OpenAI MCP Events."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import socket
import time
from urllib.parse import urlsplit

import aiohttp

MAX_BODY_BYTES = 256 * 1024
DELIVERY_TIMEOUT_SECONDS = 12


def decode_signing_key(secret: str) -> bytes:
    if not isinstance(secret, str) or not secret.startswith("whsec_"):
        raise ValueError("Expected a whsec_ signing secret")
    key = base64.b64decode(secret[6:], validate=True)
    if not 24 <= len(key) <= 64:
        raise ValueError("Signing key must contain 24-64 bytes")
    return key


def validate_webhook_url(url: str) -> None:
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in (None, 443)
    ):
        raise ValueError("Callback must be a public HTTPS URL on port 443")


def build_signed_webhook(
    *,
    subscription_id: str,
    secret: str,
    message_id: str,
    payload: dict,
) -> tuple[bytes, dict[str, str]]:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(body) > MAX_BODY_BYTES:
        raise ValueError("Event payload exceeds 256 KiB")
    timestamp = str(int(time.time()))
    signed_content = message_id.encode("utf-8") + b"." + timestamp.encode("ascii") + b"." + body
    digest = hmac.digest(decode_signing_key(secret), signed_content, hashlib.sha256)
    signature = "v1," + base64.b64encode(digest).decode("ascii")
    headers = {
        "Content-Type": "application/json",
        "webhook-id": message_id,
        "webhook-timestamp": timestamp,
        "webhook-signature": signature,
        "X-MCP-Subscription-Id": subscription_id,
    }
    return body, headers


async def deliver_webhook(
    *,
    url: str,
    subscription_id: str,
    secret: str,
    message_id: str,
    payload: dict,
) -> tuple[int, str]:
    validate_webhook_url(url)
    parsed = urlsplit(url)
    hostname = parsed.hostname or ""
    infos = socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
    ips = list(dict.fromkeys(info[4][0] for info in infos))
    if not ips or any(
        not ipaddress.ip_address(ip).is_global or ipaddress.ip_address(ip).is_multicast
        for ip in ips
    ):
        raise ValueError("Callback URL must resolve only to public addresses")

    body, headers = build_signed_webhook(
        subscription_id=subscription_id,
        secret=secret,
        message_id=message_id,
        payload=payload,
    )
    timeout = aiohttp.ClientTimeout(total=DELIVERY_TIMEOUT_SECONDS)
    async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as session:
        async with session.post(url, data=body, headers=headers, allow_redirects=False) as resp:
            text = await resp.text()
            return resp.status, text[:500]
