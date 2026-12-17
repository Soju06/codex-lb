from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.modules.dots import api as dots_api
from app.modules.dots.service import DotsService
from app.modules.dots.store import DotsStore


def _make_client(tmp_path: Path) -> tuple[TestClient, DotsService]:
    store = DotsStore(tmp_path / "dots_test.db")
    svc = DotsService(store)
    svc.store.sync_accounts([{"accountId": "acc-1", "email": "dot1@example.test"}])
    app = FastAPI()
    app.include_router(dots_api.mcp_router)
    return TestClient(app), svc


def test_dots_oauth_authorize_requires_owner_key_even_when_approved(tmp_path: Path) -> None:
    client, svc = _make_client(tmp_path)
    with patch.object(dots_api, "get_dots_service", return_value=svc):
        reg_resp = client.post(
            "/dots/a/1/register",
            json={"redirect_uris": ["https://chatgpt.com/aip/callback"], "client_name": "test"},
        )
        assert reg_resp.status_code == 201
        client_id = reg_resp.json()["client_id"]

        get_resp = client.get(
            "/dots/a/1/authorize",
            params={
                "client_id": client_id,
                "redirect_uri": "https://chatgpt.com/aip/callback",
                "code_challenge": "abc123",
                "code_challenge_method": "S256",
                "state": "st-1",
            },
        )
        assert get_resp.status_code == 200
        assert 'name="owner_key"' in get_resp.text

        match = re.search(r'name="request_id" value="([^"]+)"', get_resp.text)
        assert match is not None
        req_id = match.group(1)

        forged_resp = client.post(
            "/dots/a/1/authorize",
            data={"request_id": req_id, "approve": "1", "owner_key": "wrong-key"},
            follow_redirects=False,
        )
        assert forged_resp.status_code == 403

        valid_key = svc.store.get_config()["owner_key"]
        ok_resp = client.post(
            "/dots/a/1/authorize",
            data={"request_id": req_id, "approve": "1", "owner_key": valid_key},
            follow_redirects=False,
        )
        assert ok_resp.status_code == 302
        location = ok_resp.headers["location"]
        assert location.startswith("https://chatgpt.com/aip/callback?")
        assert "code=" in location
        assert "state=st-1" in location
