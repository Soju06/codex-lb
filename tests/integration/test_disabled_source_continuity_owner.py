from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from app.modules.request_logs.repository import RequestLogsRepository
from tests.integration.test_model_source_routing import _create_model_source, _set_source_enabled

pytestmark = pytest.mark.integration

_RESPONSE_PATHS = [
    "/backend-api/codex/responses",
    "/backend-api/codex/responses/",
    "/v1/responses",
    "/v1/responses/",
]
_MODEL = "source-continuity-regression-model"


async def _create_disabled_source(client: AsyncClient) -> None:
    source_id = await _create_model_source(
        client,
        name="continuity-regression-source",
        model=_MODEL,
        base_url="http://127.0.0.1:1/v1",
        supports_responses=True,
    )
    await _set_source_enabled(client, source_id, False)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", _RESPONSE_PATHS)
async def test_disabled_source_owner_lookup_failure_preserves_sanitized_http_error(
    async_client, app_instance, monkeypatch, path
):
    await _create_disabled_source(async_client)
    lookups: list[str] = []

    async def fail_owner_lookup(self, *, response_id, api_key_id, session_id=None):
        lookups.append(response_id)
        raise RuntimeError("private database connection detail")

    monkeypatch.setattr(RequestLogsRepository, "find_latest_owner_record_for_response_id", fail_owner_lookup)
    # Disable transport exception propagation to check the envelope a client sees.
    async with AsyncClient(
        transport=ASGITransport(app=app_instance, raise_app_exceptions=False),
        base_url="http://testserver",
        follow_redirects=True,
    ) as client:
        response = await client.post(
            path,
            json={
                "model": _MODEL,
                "input": "continue",
                "previous_response_id": "resp_disabled_source_owner",
                "stream": True,
            },
        )

    assert lookups == ["resp_disabled_source_owner"]
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_unavailable"
    assert response.json()["error"]["type"] == "server_error"
    assert response.json()["error"]["message"] == "Previous response owner lookup failed; retry later."
    assert "private database connection detail" not in response.text
