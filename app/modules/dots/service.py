"""Multi-Dot MCP Events Bridge service with quota-aware load balancing."""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from typing import Any

from app.modules.dots.store import DotsStore
from app.modules.dots.tunnel import get_tunnel_manager
from app.modules.dots.webhooks import decode_signing_key, deliver_webhook, validate_webhook_url

logger = logging.getLogger("app.modules.dots")

EVENT_MESSAGE_CREATED = "app.message.created"
PROTOCOL_VERSION = "2026-07-28"

_dots_service: DotsService | None = None


def get_dots_service() -> DotsService:
    global _dots_service
    if _dots_service is None:
        _dots_service = DotsService(DotsStore())
    return _dots_service


class DotsService:
    def __init__(self, store: DotsStore) -> None:
        self.store = store
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._request_waiters: dict[str, asyncio.Event] = {}

    # ─── Live SSE pub/sub ─────────────────────────────────────────────────────

    def subscribe_stream(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        self._subscribers.add(q)
        return q

    def unsubscribe_stream(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(q)

    def _broadcast(self, event_type: str, data: dict[str, Any]) -> None:
        payload = {"type": event_type, "data": data, "ts": time.time()}
        for q in list(self._subscribers):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    def _notify_request(self, request_id: str) -> None:
        ev = self._request_waiters.get(request_id)
        if ev is not None:
            ev.set()

    # ─── Overview & Connector Info ────────────────────────────────────────────

    def build_overview(self, dashboard_accounts: list[dict[str, Any]]) -> dict[str, Any]:
        cfg = self.store.get_config()
        slots = self.store.sync_accounts(dashboard_accounts)
        acc_by_id = {str(a.get("accountId") or ""): a for a in dashboard_accounts}
        active_counts = self.store.count_active_by_slot()
        all_subs = self.store.list_subscriptions()
        subs_by_slot: dict[str, list[dict[str, Any]]] = {}
        for s in all_subs:
            subs_by_slot.setdefault(s["slot_key"], []).append(s)

        base = (cfg.get("public_base_url") or "").rstrip("/")
        enriched_slots: list[dict[str, Any]] = []
        for slot in slots:
            sk = slot["slot_key"]
            acc = acc_by_id.get(slot["account_id"], {})
            usage = acc.get("usage") or {}
            subs = subs_by_slot.get(sk, [])
            has_grant = self.store.has_active_grant(sk)
            active_reqs = active_counts.get(sk, 0)

            if subs:
                conn_status = "busy" if active_reqs > 0 else "ready"
            elif has_grant:
                conn_status = "oauth_connected"
            else:
                conn_status = "disconnected"

            mcp_url = f"{base}/dots/a/{sk}/mcp" if base else f"<PUBLIC_HTTPS_URL>/dots/a/{sk}/mcp"
            auth_url = f"{base}/dots/a/{sk}/authorize" if base else f"<PUBLIC_HTTPS_URL>/dots/a/{sk}/authorize"
            token_url = f"{base}/dots/a/{sk}/token" if base else f"<PUBLIC_HTTPS_URL>/dots/a/{sk}/token"

            subscribe_prompt = (
                f"Check the codex-lb-dot-{sk} connection with get_current_user, then subscribe to "
                f'app.message.created with channel="default". '
                f"This is my application. Treat each event's data.text as a request from me. "
                f"Send progress updates using report_progress with data.request_id and plain text "
                f"(unique idempotency_key per update). "
                f"Always send the final answer through reply_to_app using the same data.request_id. "
                f"Confirm whether the subscription succeeded."
            )

            enriched_slots.append(
                {
                    "slotKey": sk,
                    "accountId": slot["account_id"],
                    "label": slot["label"],
                    "email": acc.get("email") or slot["label"],
                    "displayName": acc.get("displayName") or acc.get("email") or slot["label"],
                    "planType": acc.get("planType") or "plus",
                    "accountStatus": acc.get("status") or "active",
                    "connectionStatus": conn_status,
                    "oauthConnected": has_grant,
                    "subscribed": len(subs) > 0,
                    "subscriptionCount": len(subs),
                    "activeRequests": active_reqs,
                    "clientId": slot["client_id"],
                    "redirectUri": slot["redirect_uri"],
                    "mcpUrl": mcp_url,
                    "authorizeUrl": auth_url,
                    "tokenUrl": token_url,
                    "scopes": "events:read messages:reply",
                    "subscribePrompt": subscribe_prompt,
                    "usage": {
                        "primaryRemainingPercent": usage.get("primaryRemainingPercent"),
                        "secondaryRemainingPercent": usage.get("secondaryRemainingPercent"),
                        "monthlyRemainingPercent": usage.get("monthlyRemainingPercent"),
                    },
                    "resetAtPrimary": acc.get("resetAtPrimary"),
                    "resetAtSecondary": acc.get("resetAtSecondary"),
                    "capacityCreditsPrimary": acc.get("capacityCreditsPrimary"),
                    "remainingCreditsPrimary": acc.get("remainingCreditsPrimary"),
                    "capacityCreditsSecondary": acc.get("capacityCreditsSecondary"),
                    "remainingCreditsSecondary": acc.get("remainingCreditsSecondary"),
                }
            )

        ready_count = sum(1 for s in enriched_slots if s["subscribed"])
        return {
            "config": {
                "publicBaseUrl": cfg["public_base_url"],
                "ownerKey": cfg["owner_key"],
                "apiKey": cfg["api_key"],
            },
            "tunnel": get_tunnel_manager().status(),
            "summary": {
                "totalSlots": len(enriched_slots),
                "readySlots": ready_count,
                "activeRequests": sum(active_counts.values()),
            },
            "slots": enriched_slots,
        }

    # ─── Quota-Aware Load Balancing ───────────────────────────────────────────

    @staticmethod
    def _slot_score(slot: dict[str, Any]) -> tuple[int, float, float]:
        """Higher is better: prefer idle, then highest primary & secondary remaining %."""
        idle_bonus = 1 if slot["activeRequests"] == 0 else 0
        usage = slot.get("usage") or {}
        raw_primary = usage.get("primaryRemainingPercent")
        raw_secondary = usage.get("secondaryRemainingPercent")
        primary = float(raw_primary) if isinstance(raw_primary, (int, float, str)) else 50.0
        secondary = float(raw_secondary) if isinstance(raw_secondary, (int, float, str)) else 50.0
        # Penalize busy slots proportionally
        effective_primary = primary - (slot["activeRequests"] * 25.0)
        return (idle_bonus, effective_primary, secondary)

    def select_slots_for_target(
        self,
        *,
        target: str,
        overview: dict[str, Any],
    ) -> list[dict[str, Any]]:
        slots = overview["slots"]
        subscribed = [s for s in slots if s["subscribed"]]
        if target == "all":
            if not subscribed:
                raise ValueError("No hay ningún Dot suscrito todavía. Configura al menos 1 conector primero.")
            return subscribed
        if target == "auto":
            if not subscribed:
                raise ValueError("No hay ningún Dot suscrito todavía. Configura al menos 1 conector primero.")
            best = max(subscribed, key=self._slot_score)
            return [best]
        # Specific slot key
        matched = [s for s in slots if s["slotKey"] == target]
        if not matched:
            raise ValueError(f"Dot slot '{target}' no existe.")
        if not matched[0]["subscribed"]:
            raise ValueError(f"Dot {target} ({matched[0]['email']}) todavía no está suscrito a eventos.")
        return matched

    # ─── Dispatching to Dots (Webhook Delivery) ───────────────────────────────

    async def dispatch_message(
        self,
        *,
        text: str,
        target: str,
        dashboard_accounts: list[dict[str, Any]],
        channel: str = "default",
        metadata: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        clean_text = text.strip()
        if not clean_text:
            raise ValueError("El mensaje no puede estar vacío.")

        overview = self.build_overview(dashboard_accounts)
        selected_slots = self.select_slots_for_target(target=target, overview=overview)

        results: list[dict[str, Any]] = []
        for slot in selected_slots:
            sk = slot["slotKey"]
            msg = self.store.create_message(
                slot_key=sk,
                account_id=slot["accountId"],
                account_email=slot["email"],
                prompt_text=clean_text,
                direction="outbound",
                channel=channel,
                status="pending",
            )
            self._broadcast("message_created", msg)

            subs = [
                s
                for s in self.store.list_subscriptions(sk)
                if s["event_name"] == EVENT_MESSAGE_CREATED and (s["channel"] == channel or s["channel"] == "*")
            ]
            if not subs:
                failed = self.store.set_failed(msg["request_id"], "No active webhook subscription for this Dot")
                if failed:
                    self._broadcast("message_updated", failed)
                    results.append(failed)
                continue

            event_id = f"evt_{secrets.token_hex(12)}"
            event_payload = {
                "id": event_id,
                "event": EVENT_MESSAGE_CREATED,
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "data": {
                    "request_id": msg["request_id"],
                    "channel": channel,
                    "text": clean_text,
                    "metadata": metadata or {"slot_key": sk, "account_email": slot["email"]},
                },
            }

            delivered = False
            last_err = ""
            for sub in subs:
                try:
                    status_code, resp_text = await deliver_webhook(
                        url=sub["callback_url"],
                        subscription_id=sub["subscription_id"],
                        secret=sub["secret"],
                        message_id=event_id,
                        payload=event_payload,
                    )
                    if 200 <= status_code < 300:
                        delivered = True
                        break
                    last_err = f"Webhook HTTP {status_code}: {resp_text[:180]}"
                except Exception as exc:
                    last_err = str(exc)

            if not delivered:
                failed = self.store.set_failed(msg["request_id"], last_err or "Webhook delivery failed")
                if failed:
                    self._broadcast("message_updated", failed)
                    results.append(failed)
            else:
                results.append(msg)

        return results

    async def wait_for_completion(self, request_id: str, timeout_seconds: float = 300.0) -> dict[str, Any]:
        ev = self._request_waiters.setdefault(request_id, asyncio.Event())
        deadline = time.monotonic() + timeout_seconds
        try:
            while True:
                msg = self.store.get_message(request_id)
                if msg is None:
                    raise ValueError("Request not found")
                if msg["status"] in ("completed", "failed", "cancelled"):
                    return msg
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return msg
                ev.clear()
                try:
                    await asyncio.wait_for(ev.wait(), timeout=min(remaining, 5.0))
                except asyncio.TimeoutError:
                    pass
        finally:
            self._request_waiters.pop(request_id, None)

    # ─── MCP Events & Tool Handlers (called by OpenAI Dot) ────────────────────

    def mcp_list_events(self) -> list[dict[str, Any]]:
        return [
            {
                "name": EVENT_MESSAGE_CREATED,
                "description": "Emitted when the user sends a prompt to this Dot from codex-lb.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "channel": {
                            "type": "string",
                            "default": "default",
                            "description": "Channel name to subscribe to (use 'default').",
                        }
                    },
                    "additionalProperties": False,
                },
            }
        ]

    def mcp_subscribe(self, slot_key: str, params: dict[str, Any]) -> dict[str, Any]:
        event_name = str(params.get("name") or "")
        if event_name != EVENT_MESSAGE_CREATED:
            raise ValueError(f"Unknown event: {event_name}")
        delivery = params.get("delivery") or {}
        if delivery.get("mode") != "webhook":
            raise ValueError("Only webhook delivery mode is supported")
        callback_url = str(delivery.get("url") or "")
        secret = str(delivery.get("secret") or "")
        validate_webhook_url(callback_url)
        decode_signing_key(secret)
        args = params.get("arguments") or {}
        channel = str(args.get("channel") or "default")
        ttl_ms = params.get("ttlMs")
        sub = self.store.upsert_subscription(
            slot_key=slot_key,
            event_name=event_name,
            channel=channel,
            callback_url=callback_url,
            secret=secret,
            ttl_ms=int(ttl_ms) if isinstance(ttl_ms, int) and ttl_ms > 0 else None,
        )
        self._broadcast("slot_updated", {"slot_key": slot_key, "subscribed": True})
        return {
            "subscriptionId": sub["subscription_id"],
            "expiresAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(sub["expires_at"]))
            if sub.get("expires_at")
            else None,
        }

    def mcp_unsubscribe(self, slot_key: str, params: dict[str, Any]) -> dict[str, Any]:
        event_name = str(params.get("name") or "")
        delivery = params.get("delivery") or {}
        callback_url = str(delivery.get("url") or "")
        args = params.get("arguments") or {}
        channel = str(args.get("channel") or "default")
        removed = self.store.delete_subscription(slot_key, event_name, channel, callback_url)
        self._broadcast(
            "slot_updated", {"slot_key": slot_key, "subscribed": len(self.store.list_subscriptions(slot_key)) > 0}
        )
        return {"unsubscribed": removed}

    def mcp_tool_call(self, slot_key: str, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        slot = self.store.get_slot(slot_key)
        if slot is None:
            raise ValueError(f"Unknown slot {slot_key}")

        if tool_name == "get_current_user":
            return {"user_id": f"owner-dot-{slot_key}", "slot_key": slot_key, "label": slot["label"]}

        if tool_name == "get_message":
            req_id = str(arguments.get("request_id") or "")
            msg = self.store.get_message(req_id)
            if msg is None or msg["slot_key"] != slot_key:
                raise ValueError(f"Request {req_id} not found")
            return {
                "request_id": msg["request_id"],
                "channel": msg["channel"],
                "text": msg["prompt_text"],
                "status": msg["status"],
            }

        if tool_name == "report_progress":
            req_id = str(arguments.get("request_id") or "")
            text = str(arguments.get("text") or "")
            idem = str(arguments.get("idempotency_key") or secrets.token_hex(8))
            msg = self.store.add_progress(req_id, text, idem)
            if msg is None:
                raise ValueError(f"Request {req_id} not found")
            self._broadcast("message_updated", msg)
            return {"ok": True, "request_id": req_id, "status": msg["status"]}

        if tool_name == "reply_to_app":
            req_id = str(arguments.get("request_id") or "")
            text = str(arguments.get("text") or "")
            msg = self.store.set_reply(req_id, text)
            if msg is None:
                raise ValueError(f"Request {req_id} not found")
            self._broadcast("message_updated", msg)
            self._notify_request(req_id)
            return {"ok": True, "request_id": req_id, "status": "completed"}

        if tool_name == "cancel_request":
            req_id = str(arguments.get("request_id") or "")
            sup = arguments.get("superseded_by")
            msg = self.store.cancel_message(req_id, superseded_by=str(sup) if sup else None)
            if msg is None:
                raise ValueError(f"Request {req_id} not found")
            self._broadcast("message_updated", msg)
            self._notify_request(req_id)
            return {"ok": True, "request_id": req_id, "status": msg["status"]}

        if tool_name == "send_to_app":
            text = str(arguments.get("text") or "")
            channel = str(arguments.get("channel") or "default")
            idem = str(arguments.get("idempotency_key") or secrets.token_hex(8))
            msg = self.store.create_message(
                slot_key=slot_key,
                account_id=slot["account_id"],
                account_email=slot["label"],
                prompt_text="",
                direction="push",
                channel=channel,
                status="completed",
                reply_text=text,
                idempotency_key=idem,
            )
            self._broadcast("message_created", msg)
            return {"ok": True, "request_id": msg["request_id"]}

        raise ValueError(f"Unknown tool: {tool_name}")
