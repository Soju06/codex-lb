"""FastAPI routers for the Multi-Dot MCP Events Bridge, OAuth2 PKCE, Dashboard API, and OpenAI-compatible API."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import secrets
import time
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field

from app.core.auth.dashboard_access import DashboardPrincipal, Permission
from app.core.auth.dependencies import (
    require_dashboard_permission,
    set_dashboard_error_format,
    validate_dashboard_session,
)
from app.dependencies import DashboardContext, get_dashboard_context
from app.modules.dots.service import PROTOCOL_VERSION, get_dots_service
from app.modules.dots.store import SCOPES
from app.modules.dots.tunnel import get_tunnel_manager
from app.modules.read_snapshots.service import SnapshotReader

# 1. Public MCP + OAuth router (mounted at root; protected by OAuth2 PKCE + owner_key)
mcp_router = APIRouter(tags=["dots-mcp"])

# 2. Dashboard API router (protected by standard codex-lb dashboard session)
dashboard_router = APIRouter(
    prefix="/api/dots",
    tags=["dots"],
    dependencies=[Depends(validate_dashboard_session), Depends(set_dashboard_error_format)],
)

# 3. OpenAI-compatible Chat Completions router for external clients
openai_router = APIRouter(prefix="/dots/v1", tags=["dots-openai"])


def _pkce_s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _base_url_for_request(request: Request) -> str:
    svc = get_dots_service()
    configured = (svc.store.get_config().get("public_base_url") or "").rstrip("/")
    if configured:
        return configured
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{proto}://{host}".rstrip("/")


def _extract_bearer(request: Request) -> str | None:
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return None


# ─── OAuth Discovery (RFC 9728 & RFC 8414) ────────────────────────────────────


@mcp_router.get("/.well-known/oauth-protected-resource/dots/a/{slot_key}/mcp")
async def oauth_protected_resource(slot_key: str, request: Request) -> JSONResponse:
    svc = get_dots_service()
    if svc.store.get_slot(slot_key) is None:
        raise HTTPException(status_code=404, detail="Dot slot not found")
    base = _base_url_for_request(request)
    return JSONResponse(
        {
            "resource": f"{base}/dots/a/{slot_key}/mcp",
            "authorization_servers": [f"{base}/dots/a/{slot_key}"],
            "scopes_supported": list(SCOPES),
            "bearer_methods_supported": ["header"],
        }
    )


@mcp_router.get("/.well-known/oauth-authorization-server/dots/a/{slot_key}")
@mcp_router.get("/dots/a/{slot_key}/.well-known/oauth-authorization-server")
async def oauth_authorization_server(slot_key: str, request: Request) -> JSONResponse:
    svc = get_dots_service()
    if svc.store.get_slot(slot_key) is None:
        raise HTTPException(status_code=404, detail="Dot slot not found")
    base = _base_url_for_request(request)
    return JSONResponse(
        {
            "issuer": f"{base}/dots/a/{slot_key}",
            "authorization_endpoint": f"{base}/dots/a/{slot_key}/authorize",
            "token_endpoint": f"{base}/dots/a/{slot_key}/token",
            "registration_endpoint": f"{base}/dots/a/{slot_key}/register",
            "revocation_endpoint": f"{base}/dots/a/{slot_key}/revoke",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_methods_supported": ["none"],
            "code_challenge_methods_supported": ["S256"],
            "scopes_supported": list(SCOPES),
        }
    )


@mcp_router.post("/dots/a/{slot_key}/register")
async def oauth_dynamic_register(slot_key: str, request: Request) -> JSONResponse:
    """RFC 7591 Dynamic Client Registration so ChatGPT connects with just 1 MCP URL."""
    svc = get_dots_service()
    if svc.store.get_slot(slot_key) is None:
        raise HTTPException(status_code=404, detail="Dot slot not found")
    try:
        body = await request.json()
    except Exception:
        body = {}
    redirect_uris = body.get("redirect_uris") or []
    if not isinstance(redirect_uris, list) or not redirect_uris:
        return JSONResponse(
            {"error": "invalid_client_metadata", "error_description": "redirect_uris required"}, status_code=400
        )
    clean_uris = [
        str(u).strip()
        for u in redirect_uris
        if isinstance(u, str) and (u.startswith("https://") or u.startswith("http://127.0.0.1"))
    ]
    if not clean_uris:
        return JSONResponse({"error": "invalid_redirect_uri"}, status_code=400)
    client_name = str(body.get("client_name") or f"ChatGPT Dot #{slot_key}")
    reg = svc.store.register_dynamic_client(slot_key, clean_uris, client_name)
    return JSONResponse(reg, status_code=201)


# ─── OAuth Authorize / Consent / Token / Revoke ───────────────────────────────


@mcp_router.get("/dots/a/{slot_key}/authorize")
async def oauth_authorize_get(slot_key: str, request: Request) -> HTMLResponse:
    svc = get_dots_service()
    slot = svc.store.get_slot(slot_key)
    if slot is None:
        raise HTTPException(status_code=404, detail="Dot slot not found")

    qp = request.query_params
    client_id = qp.get("client_id", "")
    redirect_uri = qp.get("redirect_uri", "")
    code_challenge = qp.get("code_challenge", "")
    code_challenge_method = qp.get("code_challenge_method", "S256")
    state = qp.get("state", "")
    scope = qp.get("scope", " ".join(SCOPES))
    resource = qp.get("resource", f"{_base_url_for_request(request)}/dots/a/{slot_key}/mcp")

    if not svc.store.is_valid_client(slot_key, client_id, redirect_uri):
        return HTMLResponse("<h3>Invalid client_id or redirect_uri</h3>", status_code=400)
    if not redirect_uri.startswith("https://") and not redirect_uri.startswith("http://127.0.0.1"):
        return HTMLResponse("<h3>Invalid redirect_uri</h3>", status_code=400)
    if code_challenge_method != "S256" or not code_challenge:
        return HTMLResponse("<h3>PKCE S256 code_challenge is required</h3>", status_code=400)

    req_id = svc.store.create_pending_auth(
        slot_key,
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": code_challenge,
            "state": state,
            "scope": scope,
            "resource": resource,
        },
    )
    label_esc = html.escape(slot["label"])
    page = f"""<!doctype html>
<html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Conectar Dot #{html.escape(slot_key)} — codex-lb</title>
<style>
body{{font-family:system-ui,-apple-system,sans-serif;background:#0b0f17;color:#e6edf3;
display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;padding:16px}}
.card{{background:#131a26;border:1px solid #263248;border-radius:16px;padding:28px;
max-width:400px;width:100%;box-shadow:0 16px 48px rgba(0,0,0,.45);text-align:center}}
.orb{{width:52px;height:52px;border-radius:999px;background:linear-gradient(135deg,#10b981,#3b82f6);
margin:0 auto 14px;display:flex;align-items:center;justify-content:center;font-weight:700;
font-size:20px;color:#fff}}
h1{{font-size:18px;margin:0 0 8px}}p{{color:#9aa7bd;font-size:13px;line-height:1.5;margin:0 0 20px}}
button{{width:100%;padding:12px 16px;border:0;border-radius:10px;
background:#2563eb;color:#fff;font-weight:600;cursor:pointer;font-size:14px}}
button:hover{{background:#1d4ed8}}
input{{width:100%;box-sizing:border-box;padding:10px 12px;margin:0 0 12px;border-radius:10px;
border:1px solid #263248;background:#0b0f17;color:#e6edf3;font-size:13px}}
</style></head><body><div class="card">
<div class="orb">#{html.escape(slot_key)}</div>
<h1>Conectar Dot #{html.escape(slot_key)}</h1>
<p>Autoriza el conector MCP de <b>{label_esc}</b> para usarlo desde tu pestaña <b>Dots</b> en <code>codex-lb</code>.</p>
<form method="post" action="/dots/a/{html.escape(slot_key)}/authorize">
<input type="hidden" name="request_id" value="{html.escape(req_id)}">
<input type="hidden" name="approve" value="1">
<input type="password" name="owner_key" required autocomplete="current-password"
 placeholder="Owner Key (desde codex-lb)">
<button type="submit">Aprobar y Conectar Dot</button>
</form></div></body></html>"""
    return HTMLResponse(page, headers={"Cache-Control": "no-store"})


@mcp_router.post("/dots/a/{slot_key}/authorize")
async def oauth_authorize_post(slot_key: str, request: Request) -> Response:
    svc = get_dots_service()
    slot = svc.store.get_slot(slot_key)
    if slot is None:
        raise HTTPException(status_code=404, detail="Dot slot not found")
    form = await request.form()
    req_id = str(form.get("request_id") or "")
    approved = str(form.get("approve") or "") == "1"
    owner_key = str(form.get("owner_key") or "")
    if not approved or not svc.store.verify_owner_key(owner_key):
        return HTMLResponse("<h3>Autorización denegada.</h3>", status_code=403)
    params = svc.store.consume_pending_auth(req_id, slot_key)
    if params is None:
        return HTMLResponse("<h3>La solicitud expiró. Vuelve a intentar desde ChatGPT.</h3>", status_code=400)
    if not slot["redirect_uri"] and params.get("redirect_uri"):
        svc.store.update_slot(slot_key, redirect_uri=params["redirect_uri"])
    code = svc.store.issue_auth_code(slot_key, params)
    query = {"code": code}
    if params.get("state"):
        query["state"] = params["state"]
    sep = "&" if "?" in params["redirect_uri"] else "?"
    return RedirectResponse(url=f"{params['redirect_uri']}{sep}{urlencode(query)}", status_code=302)


@mcp_router.post("/dots/a/{slot_key}/token")
async def oauth_token(slot_key: str, request: Request) -> JSONResponse:
    svc = get_dots_service()
    slot = svc.store.get_slot(slot_key)
    if slot is None:
        return JSONResponse({"error": "invalid_client"}, status_code=400)
    form = await request.form()
    grant_type = str(form.get("grant_type") or "")
    client_id = str(form.get("client_id") or slot["client_id"])
    if not svc.store.is_valid_client(slot_key, client_id):
        return JSONResponse({"error": "invalid_client"}, status_code=400)

    if grant_type == "authorization_code":
        code = str(form.get("code") or "")
        verifier = str(form.get("code_verifier") or "")
        redirect_uri = str(form.get("redirect_uri") or "")
        params = svc.store.consume_auth_code(code, slot_key)
        if params is None:
            return JSONResponse(
                {"error": "invalid_grant", "error_description": "Invalid or expired code"}, status_code=400
            )
        if redirect_uri and redirect_uri != params["redirect_uri"]:
            return JSONResponse(
                {"error": "invalid_grant", "error_description": "redirect_uri mismatch"}, status_code=400
            )
        if not verifier or _pkce_s256(verifier) != params["code_challenge"]:
            return JSONResponse(
                {"error": "invalid_grant", "error_description": "PKCE verification failed"}, status_code=400
            )
        requested_scopes = [s for s in str(params.get("scope") or "").split() if s in SCOPES] or list(SCOPES)
        tokens = svc.store.issue_tokens(slot_key, client_id, requested_scopes, params["resource"])
        svc._broadcast("slot_updated", {"slot_key": slot_key, "oauth_connected": True})
        return JSONResponse(tokens, headers={"Cache-Control": "no-store"})

    if grant_type == "refresh_token":
        refresh_token = str(form.get("refresh_token") or "")
        tokens = svc.store.refresh_tokens(slot_key, refresh_token, client_id)
        if tokens is None:
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        return JSONResponse(tokens, headers={"Cache-Control": "no-store"})

    return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)


@mcp_router.post("/dots/a/{slot_key}/revoke")
async def oauth_revoke(slot_key: str, request: Request) -> Response:
    svc = get_dots_service()
    form = await request.form()
    token = str(form.get("token") or "")
    if token:
        svc.store.revoke_token(slot_key, token)
    return Response(status_code=200)


# ─── MCP Streamable HTTP JSON-RPC 2.0 + Draft Events Endpoint ─────────────────


_MCP_TOOLS = [
    {
        "name": "get_current_user",
        "description": "Return the connected application owner's ID and Dot slot info.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "securitySchemes": [{"type": "oauth2", "scopes": ["events:read"]}],
        "_meta": {"securitySchemes": [{"type": "oauth2", "scopes": ["events:read"]}]},
    },
    {
        "name": "get_message",
        "description": "Read a bridge request by request_id, including its text and metadata.",
        "inputSchema": {
            "type": "object",
            "properties": {"request_id": {"type": "string", "minLength": 1}},
            "required": ["request_id"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "securitySchemes": [{"type": "oauth2", "scopes": ["events:read"]}],
        "_meta": {"securitySchemes": [{"type": "oauth2", "scopes": ["events:read"]}]},
    },
    {
        "name": "report_progress",
        "description": "Send an intermediate plain-text progress update for an active request_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "request_id": {"type": "string", "minLength": 1},
                "text": {"type": "string", "minLength": 1},
                "idempotency_key": {"type": "string", "minLength": 1},
            },
            "required": ["request_id", "text", "idempotency_key"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "securitySchemes": [{"type": "oauth2", "scopes": ["messages:reply"]}],
        "_meta": {"securitySchemes": [{"type": "oauth2", "scopes": ["messages:reply"]}]},
    },
    {
        "name": "reply_to_app",
        "description": "Send the final text reply for the application request identified by request_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "request_id": {"type": "string", "minLength": 1},
                "text": {"type": "string", "minLength": 1},
            },
            "required": ["request_id", "text"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "securitySchemes": [{"type": "oauth2", "scopes": ["messages:reply"]}],
        "_meta": {"securitySchemes": [{"type": "oauth2", "scopes": ["messages:reply"]}]},
    },
    {
        "name": "cancel_request",
        "description": "Mark an unfinished obsolete request as cancelled when superseded by a newer request.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "request_id": {"type": "string", "minLength": 1},
                "superseded_by": {"type": "string"},
            },
            "required": ["request_id"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "securitySchemes": [{"type": "oauth2", "scopes": ["messages:reply"]}],
        "_meta": {"securitySchemes": [{"type": "oauth2", "scopes": ["messages:reply"]}]},
    },
    {
        "name": "send_to_app",
        "description": "Send a proactive push message to the application without a prior request.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "minLength": 1},
                "channel": {"type": "string", "default": "default"},
                "idempotency_key": {"type": "string", "minLength": 1},
            },
            "required": ["text", "idempotency_key"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "securitySchemes": [{"type": "oauth2", "scopes": ["messages:reply"]}],
        "_meta": {"securitySchemes": [{"type": "oauth2", "scopes": ["messages:reply"]}]},
    },
]

_MCP_INSTRUCTIONS = (
    "This bridge connects its owner's codex-lb Multi-Dot workspace to this dot. "
    "Subscribe to app.message.created with channel='default' when asked. "
    "Each event contains data.request_id and data.text. "
    "Use report_progress for intermediate updates (unique idempotency_key per update) "
    "and always call reply_to_app with data.request_id for the final answer."
)


def _rpc_ok(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_err(req_id: Any, code: int, message: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


@mcp_router.post("/dots/a/{slot_key}/mcp")
async def mcp_endpoint(slot_key: str, request: Request) -> Response:
    svc = get_dots_service()
    slot = svc.store.get_slot(slot_key)
    if slot is None:
        raise HTTPException(status_code=404, detail="Dot slot not found")

    base = _base_url_for_request(request)
    token_str = _extract_bearer(request)
    grant = svc.store.verify_access_token(slot_key, token_str) if token_str else None
    if grant is None:
        return Response(
            status_code=401,
            headers={
                "WWW-Authenticate": (
                    f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource/dots/a/{slot_key}/mcp"'
                )
            },
        )

    try:
        body = await request.json()
    except Exception:
        return JSONResponse(_rpc_err(None, -32700, "Parse error"), status_code=400)

    method = body.get("method")
    req_id = body.get("id")
    params = body.get("params") or {}

    # Notifications have no id
    if req_id is None and method == "notifications/initialized":
        return Response(status_code=202)

    if method == "ping":
        return JSONResponse(_rpc_ok(req_id, {}))

    if method in ("initialize", "server/discover"):
        return JSONResponse(
            _rpc_ok(
                req_id,
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}, "events": {}},
                    "serverInfo": {"name": f"codex-lb-dot-{slot_key}", "version": "1.0.0"},
                    "instructions": _MCP_INSTRUCTIONS,
                },
            )
        )

    if method == "tools/list":
        return JSONResponse(_rpc_ok(req_id, {"tools": _MCP_TOOLS}))

    scopes = set(grant.get("scope_list") or [])

    if method == "events/list":
        if "events:read" not in scopes:
            return JSONResponse(
                _rpc_ok(req_id, {}) if False else _rpc_err(req_id, -32003, "events:read scope required")
            )
        return JSONResponse(_rpc_ok(req_id, {"events": svc.mcp_list_events()}))

    if method == "events/subscribe":
        if "events:read" not in scopes:
            return JSONResponse(_rpc_err(req_id, -32003, "events:read scope required"))
        try:
            res = svc.mcp_subscribe(slot_key, params)
            return JSONResponse(_rpc_ok(req_id, res))
        except Exception as exc:
            return JSONResponse(_rpc_err(req_id, -32602, str(exc)))

    if method == "events/unsubscribe":
        if "events:read" not in scopes:
            return JSONResponse(_rpc_err(req_id, -32003, "events:read scope required"))
        try:
            res = svc.mcp_unsubscribe(slot_key, params)
            return JSONResponse(_rpc_ok(req_id, res))
        except Exception as exc:
            return JSONResponse(_rpc_err(req_id, -32602, str(exc)))

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        tool_args = params.get("arguments") or {}
        need_scope = "events:read" if tool_name in ("get_current_user", "get_message") else "messages:reply"
        if need_scope not in scopes:
            return JSONResponse(_rpc_err(req_id, -32003, f"{need_scope} scope required"))
        try:
            out = svc.mcp_tool_call(slot_key, tool_name, tool_args)
            return JSONResponse(
                _rpc_ok(
                    req_id,
                    {
                        "content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}],
                        "structuredContent": out,
                        "isError": False,
                    },
                )
            )
        except Exception as exc:
            return JSONResponse(
                _rpc_ok(
                    req_id,
                    {
                        "content": [{"type": "text", "text": str(exc)}],
                        "isError": True,
                    },
                )
            )

    return JSONResponse(_rpc_err(req_id, -32601, f"Method not found: {method}"))


# ─── Dashboard API (/api/dots/*) ──────────────────────────────────────────────


class UpdateDotsConfigBody(BaseModel):
    publicBaseUrl: str | None = None
    regenerateOwnerKey: bool = False
    regenerateApiKey: bool = False


class UpdateDotSlotBody(BaseModel):
    redirectUri: str | None = None
    label: str | None = None


class DispatchDotMessageBody(BaseModel):
    text: str = Field(..., min_length=1, max_length=64000)
    target: str = Field("auto", description="'auto', 'all', or slotKey like '1'")
    channel: str = Field("default", min_length=1, max_length=64)


async def _load_dashboard_accounts(
    context: DashboardContext,
    principal: DashboardPrincipal | None = None,
) -> list[dict[str, Any]]:
    redact = principal is not None and not principal.has(Permission.ACCOUNTS_WRITE)
    payload = await SnapshotReader(context.session).dashboard(
        timeframe="7d",
        redact_identity=redact,
    )
    accounts = payload.get("accounts")
    if not isinstance(accounts, list):
        return []
    return [dict(item) for item in accounts if isinstance(item, dict)]


@dashboard_router.get(
    "/overview",
    dependencies=[Depends(require_dashboard_permission(Permission.ACCOUNTS_READ))],
)
async def dots_overview(
    principal: DashboardPrincipal = Depends(validate_dashboard_session),
    context: DashboardContext = Depends(get_dashboard_context),
) -> dict[str, Any]:
    accounts = await _load_dashboard_accounts(context, principal)
    return get_dots_service().build_overview(accounts)


@dashboard_router.post(
    "/tunnel/start",
    dependencies=[Depends(require_dashboard_permission(Permission.ACCOUNTS_WRITE))],
)
async def dots_start_tunnel(
    principal: DashboardPrincipal = Depends(validate_dashboard_session),
    context: DashboardContext = Depends(get_dashboard_context),
) -> dict[str, Any]:
    svc = get_dots_service()
    try:
        public_url = await get_tunnel_manager().start("http://127.0.0.1:2455")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None
    svc.store.update_config(public_base_url=public_url)
    svc._broadcast("slot_updated", {"tunnel_url": public_url})
    accounts = await _load_dashboard_accounts(context, principal)
    return svc.build_overview(accounts)


@dashboard_router.post(
    "/tunnel/stop",
    dependencies=[Depends(require_dashboard_permission(Permission.ACCOUNTS_WRITE))],
)
async def dots_stop_tunnel(
    principal: DashboardPrincipal = Depends(validate_dashboard_session),
    context: DashboardContext = Depends(get_dashboard_context),
) -> dict[str, Any]:
    await get_tunnel_manager().stop()
    svc = get_dots_service()
    svc._broadcast("slot_updated", {"tunnel_url": None})
    accounts = await _load_dashboard_accounts(context, principal)
    return svc.build_overview(accounts)


@dashboard_router.put(
    "/config",
    dependencies=[Depends(require_dashboard_permission(Permission.ACCOUNTS_WRITE))],
)
async def dots_update_config(
    body: UpdateDotsConfigBody,
    principal: DashboardPrincipal = Depends(validate_dashboard_session),
    context: DashboardContext = Depends(get_dashboard_context),
) -> dict[str, Any]:
    svc = get_dots_service()
    svc.store.update_config(
        public_base_url=body.publicBaseUrl,
        regenerate_owner_key=body.regenerateOwnerKey,
        regenerate_api_key=body.regenerateApiKey,
    )
    accounts = await _load_dashboard_accounts(context, principal)
    return svc.build_overview(accounts)


@dashboard_router.put(
    "/slots/{slot_key}",
    dependencies=[Depends(require_dashboard_permission(Permission.ACCOUNTS_WRITE))],
)
async def dots_update_slot(
    slot_key: str,
    body: UpdateDotSlotBody,
    principal: DashboardPrincipal = Depends(validate_dashboard_session),
    context: DashboardContext = Depends(get_dashboard_context),
) -> dict[str, Any]:
    svc = get_dots_service()
    updated = svc.store.update_slot(slot_key, redirect_uri=body.redirectUri, label=body.label)
    if updated is None:
        raise HTTPException(status_code=404, detail="Dot slot not found")
    accounts = await _load_dashboard_accounts(context, principal)
    return svc.build_overview(accounts)


@dashboard_router.post(
    "/slots/{slot_key}/disconnect",
    dependencies=[Depends(require_dashboard_permission(Permission.ACCOUNTS_WRITE))],
)
async def dots_disconnect_slot(
    slot_key: str,
    principal: DashboardPrincipal = Depends(validate_dashboard_session),
    context: DashboardContext = Depends(get_dashboard_context),
) -> dict[str, Any]:
    svc = get_dots_service()
    svc.store.disconnect_slot(slot_key)
    svc._broadcast("slot_updated", {"slot_key": slot_key, "subscribed": False, "oauth_connected": False})
    accounts = await _load_dashboard_accounts(context, principal)
    return svc.build_overview(accounts)


@dashboard_router.get(
    "/messages",
    dependencies=[Depends(require_dashboard_permission(Permission.ACCOUNTS_READ))],
)
async def dots_list_messages(limit: int = 100) -> dict[str, Any]:
    return {"messages": get_dots_service().store.list_messages(limit=min(max(limit, 1), 300))}


@dashboard_router.post(
    "/messages",
    dependencies=[Depends(require_dashboard_permission(Permission.ACCOUNTS_WRITE))],
)
async def dots_dispatch_message(
    body: DispatchDotMessageBody,
    principal: DashboardPrincipal = Depends(validate_dashboard_session),
    context: DashboardContext = Depends(get_dashboard_context),
) -> dict[str, Any]:
    accounts = await _load_dashboard_accounts(context, principal)
    try:
        messages = await get_dots_service().dispatch_message(
            text=body.text,
            target=body.target,
            dashboard_accounts=accounts,
            channel=body.channel,
        )
        return {"messages": messages}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@dashboard_router.post(
    "/messages/{request_id}/cancel",
    dependencies=[Depends(require_dashboard_permission(Permission.ACCOUNTS_WRITE))],
)
async def dots_cancel_message(request_id: str) -> dict[str, Any]:
    svc = get_dots_service()
    msg = svc.store.cancel_message(request_id)
    if msg is None:
        raise HTTPException(status_code=404, detail="Message not found")
    svc._broadcast("message_updated", msg)
    svc._notify_request(request_id)
    return {"message": msg}


@dashboard_router.delete(
    "/messages",
    dependencies=[Depends(require_dashboard_permission(Permission.ACCOUNTS_WRITE))],
)
async def dots_clear_messages() -> dict[str, Any]:
    svc = get_dots_service()
    svc.store.clear_messages()
    svc._broadcast("messages_cleared", {})
    return {"ok": True}


@dashboard_router.get(
    "/stream",
    dependencies=[Depends(require_dashboard_permission(Permission.ACCOUNTS_READ))],
)
async def dots_sse_stream(request: Request) -> StreamingResponse:
    svc = get_dots_service()
    q = svc.subscribe_stream()

    async def event_gen():
        try:
            yield "event: ready\ndata: {}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    item = await asyncio.wait_for(q.get(), timeout=20.0)
                    yield f"event: {item['type']}\ndata: {json.dumps(item['data'], ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            svc.unsubscribe_stream(q)

    return StreamingResponse(event_gen(), media_type="text/event-stream")


# ─── OpenAI-Compatible Endpoint (/dots/v1/chat/completions) ───────────────────


@openai_router.post("/chat/completions")
async def dots_openai_chat_completions(
    request: Request,
    context: DashboardContext = Depends(get_dashboard_context),
) -> Response:
    svc = get_dots_service()
    bearer = _extract_bearer(request)
    if not bearer or not svc.store.verify_api_key(bearer):
        raise HTTPException(status_code=401, detail="Invalid Dots Bridge API key")

    body = await request.json()
    model = str(body.get("model") or "dots-auto")
    stream = bool(body.get("stream", False))
    messages = body.get("messages") or []
    user_parts = [
        m.get("content", "")
        for m in messages
        if isinstance(m, dict) and m.get("role") == "user" and isinstance(m.get("content"), str)
    ]
    prompt = user_parts[-1] if user_parts else ""
    target = "auto" if model in ("dots", "dots-auto", "auto") else model.replace("dots-", "")

    accounts = await _load_dashboard_accounts(context, None)
    try:
        dispatched = await svc.dispatch_message(text=prompt, target=target, dashboard_accounts=accounts)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

    msg = dispatched[0]
    completion_id = f"chatcmpl-{secrets.token_hex(12)}"
    created = int(time.time())

    if not stream:
        final = await svc.wait_for_completion(msg["request_id"], timeout_seconds=300.0)
        reply = final.get("reply_text") or final.get("error_message") or "(sin respuesta)"
        return JSONResponse(
            {
                "id": completion_id,
                "object": "chat.completion",
                "created": created,
                "model": f"dots-{final['slot_key']}",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": reply},
                        "finish_reason": "stop",
                    }
                ],
            }
        )

    async def sse_gen():
        final = await svc.wait_for_completion(msg["request_id"], timeout_seconds=300.0)
        reply = final.get("reply_text") or final.get("error_message") or "(sin respuesta)"
        chunk = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": f"dots-{final['slot_key']}",
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": reply}, "finish_reason": "stop"}],
        }
        yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(sse_gen(), media_type="text/event-stream")
