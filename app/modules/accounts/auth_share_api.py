"""Hand the operator's own Codex installs a pool account's current access token.

A Codex install that signs in with the same ChatGPT account as the pool gets its
own refresh token, and every sign-in elsewhere risks the account's sessions being
revoked together. Instead the install fetches the pool account's auth.json from
here, minus the refresh token, and re-fetches before the access token lapses.
The pool remains the only party that refreshes.
"""

from __future__ import annotations

import hmac

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response

from app.core.audit.service import AuditActor, AuditService, AuditTarget
from app.core.audit.types import AuditAuthMethod
from app.core.config.settings import get_settings
from app.dependencies import AccountsContext, get_accounts_context
from app.modules.accounts.schemas import CodexAuthJson

router = APIRouter(prefix="/api/codex", tags=["accounts"])

_ACTOR = AuditActor(user_id=None, username=None, role_slug=None, auth_method=AuditAuthMethod.API_KEY.value)


def _shared_emails(raw: str) -> frozenset[str]:
    return frozenset(email.strip().lower() for email in raw.split(",") if email.strip())


def _require_share_key(authorization: str | None) -> None:
    key = get_settings().codex_auth_share_key
    # An unset key hides the route rather than answering 401 for it.
    if not key:
        raise HTTPException(status_code=404, detail="Not Found")
    scheme, _, presented = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(presented.strip().encode(), key.encode()):
        raise HTTPException(status_code=401, detail="Invalid auth share key")


@router.get("/auth-share", response_model=CodexAuthJson, response_model_by_alias=True)
async def codex_auth_share(
    request: Request,
    response: Response,
    email: str = Query(min_length=1),
    authorization: str | None = Header(default=None),
    context: AccountsContext = Depends(get_accounts_context),
) -> CodexAuthJson:
    _require_share_key(authorization)
    # Accounts outside the list answer exactly like missing ones.
    if email.strip().lower() not in _shared_emails(get_settings().codex_auth_share_emails):
        raise HTTPException(status_code=404, detail="Account not found")
    shared = await context.service.share_codex_auth(email)
    if shared is None:
        raise HTTPException(status_code=404, detail="Account not found")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    response.headers["Pragma"] = "no-cache"
    AuditService.log_async(
        "account_auth_shared",
        actor_ip=request.client.host if request.client else None,
        actor=_ACTOR,
        target=AuditTarget("account", email.strip().lower()),
        details={"email": email.strip().lower()},
    )
    return shared
