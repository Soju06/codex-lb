from __future__ import annotations

import json
from typing import Any

import pytest
from sqlalchemy import select

import app.modules.settings.api as settings_api_module
from app.core.crypto import TokenEncryptor
from app.db.models import ProxyEndpoint, ProxyPool, ProxyPoolMember
from app.db.session import SessionLocal
from app.modules.settings.nordvpn import (
    NordVpnCatalogUnavailableError,
    NordVpnProxyAuthError,
    NordVpnProxyUnreachableError,
    parse_catalog,
)
from app.modules.settings.schemas import NordVpnTestResponse

pytestmark = pytest.mark.integration

FIXTURE_USERNAME = "fixture-user"
FIXTURE_SECRET = "-".join(("fixture", "pass"))
SAVED_USERNAME = "saved-user"
SAVED_SECRET = "-".join(("saved", "pass"))
EXISTING_USERNAME = "existing-user"
EXISTING_SECRET = "-".join(("existing", "pass"))


def _sample_catalog_json() -> str:
    return json.dumps(
        {
            "locations": [
                {"id": 1, "country": {"name": "United States", "code": "US"}, "city": {"name": "New York"}},
                {"id": 2, "country": {"name": "Netherlands", "code": "NL"}, "city": {"name": "Amsterdam"}},
            ],
            "servers": [
                {
                    "id": 101,
                    "name": "US 101",
                    "hostname": "us101.nordvpn.com",
                    "status": "online",
                    "load": 40,
                    "location_ids": [1],
                    "technologies": [
                        {
                            "id": 21,
                            "status": "online",
                            "metadata": [{"name": "proxy_hostname", "value": "us101.proxy.nordvpn.com"}],
                        }
                    ],
                },
                {
                    "id": 201,
                    "name": "NL 201",
                    "hostname": "nl201.nordvpn.com",
                    "status": "online",
                    "load": 7,
                    "location_ids": [2],
                    "technologies": [
                        {
                            "id": 21,
                            "status": "online",
                            "metadata": [{"name": "proxy_hostname", "value": "nl201.proxy.nordvpn.com"}],
                        }
                    ],
                },
            ],
        }
    )


def _sample_catalog():
    return parse_catalog(_sample_catalog_json())


async def _create_endpoint(
    async_client,
    *,
    name: str,
    host: str,
    username: str | None = None,
    password: str | None = None,
    scheme: str = "https",
    port: int = 89,
) -> dict[str, Any]:
    response = await async_client.post(
        "/api/settings/upstream-proxy/endpoints",
        json={
            "name": name,
            "scheme": scheme,
            "host": host,
            "port": port,
            "username": username,
            "password": password,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.asyncio
async def test_nordvpn_detection_and_catalog(async_client, monkeypatch: pytest.MonkeyPatch) -> None:
    detection = await async_client.get("/api/settings/upstream-proxy/nordvpn/detection")
    assert detection.status_code == 200
    assert detection.json() == {
        "credentialsSource": "none",
        "proxyScheme": "https",
        "proxyPort": 89,
    }

    # Unrelated proxy endpoints never count as saved NordVPN credentials.
    await _create_endpoint(
        async_client,
        name="Other HTTPS proxy",
        host="proxy.internal.test",
        username="other-user",
        password="other-secret",
    )
    assert (await async_client.get("/api/settings/upstream-proxy/nordvpn/detection")).json()[
        "credentialsSource"
    ] == "none"

    await _create_endpoint(
        async_client,
        name="Saved NordVPN",
        host="US999.Proxy.NordVPN.com",
        username=SAVED_USERNAME,
        password=SAVED_SECRET,
    )
    detection = await async_client.get("/api/settings/upstream-proxy/nordvpn/detection")
    assert detection.status_code == 200
    assert detection.json()["credentialsSource"] == "saved"
    assert SAVED_SECRET not in detection.text

    async def fake_catalog():
        return _sample_catalog()

    monkeypatch.setattr(settings_api_module, "fetch_nordvpn_catalog", fake_catalog)
    catalog = await async_client.get("/api/settings/upstream-proxy/nordvpn/catalog")
    assert catalog.status_code == 200
    payload = catalog.json()
    assert payload["totalServers"] == 2
    assert [country["code"] for country in payload["countries"]] == ["NL", "US"]
    assert payload["countries"][0]["serverCount"] == 1
    assert payload["countries"][0]["servers"][0]["proxyHost"] == "nl201.proxy.nordvpn.com"
    assert payload["countries"][0]["servers"][0]["countryCode"] == "NL"
    assert SAVED_SECRET not in catalog.text


@pytest.mark.asyncio
async def test_nordvpn_catalog_failure_is_sanitized(async_client, monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing_catalog():
        raise NordVpnCatalogUnavailableError("upstream detail")

    monkeypatch.setattr(settings_api_module, "fetch_nordvpn_catalog", failing_catalog)
    response = await async_client.get("/api/settings/upstream-proxy/nordvpn/catalog")
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "nordvpn_catalog_unavailable"
    assert "upstream detail" not in response.text


@pytest.mark.asyncio
async def test_nordvpn_test_validates_credentials_and_server_host(
    async_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = await async_client.post("/api/settings/upstream-proxy/nordvpn/test", json={})
    assert missing.status_code == 400
    assert missing.json()["error"]["code"] == "nordvpn_credentials_required"

    partial = await async_client.post(
        "/api/settings/upstream-proxy/nordvpn/test",
        json={"username": "only-user"},
    )
    assert partial.status_code == 400
    assert partial.json()["error"]["code"] == "nordvpn_credentials_required"

    colon = await async_client.post(
        "/api/settings/upstream-proxy/nordvpn/test",
        json={"username": "user:name", "password": "secret"},
    )
    assert colon.status_code == 400
    assert colon.json()["error"]["code"] == "invalid_proxy_username"

    async def must_not_probe(*args: Any, **kwargs: Any) -> NordVpnTestResponse:
        raise AssertionError("probe must not run for an invalid host")

    monkeypatch.setattr(settings_api_module, "probe_nordvpn_proxy", must_not_probe)
    invalid_host = await async_client.post(
        "/api/settings/upstream-proxy/nordvpn/test",
        json={
            "username": FIXTURE_USERNAME,
            "password": FIXTURE_SECRET,
            "proxyHost": "evil.example.com",
        },
    )
    assert invalid_host.status_code == 400
    assert invalid_host.json()["error"]["code"] == "nordvpn_invalid_proxy_host"


@pytest.mark.asyncio
async def test_nordvpn_test_uses_saved_credentials_and_catalog_fallback(
    async_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _create_endpoint(
        async_client,
        name="Saved NordVPN",
        host="us999.proxy.nordvpn.com",
        username=SAVED_USERNAME,
        password=SAVED_SECRET,
    )
    calls: list[tuple[str, str, str]] = []

    async def fake_probe(host: str, username: str, password: str) -> NordVpnTestResponse:
        calls.append((host, username, password))
        return NordVpnTestResponse(server="nl201", ip="203.0.113.10", elapsed_ms=17)

    async def fake_catalog():
        return _sample_catalog()

    monkeypatch.setattr(settings_api_module, "probe_nordvpn_proxy", fake_probe)
    monkeypatch.setattr(settings_api_module, "fetch_nordvpn_catalog", fake_catalog)

    response = await async_client.post(
        "/api/settings/upstream-proxy/nordvpn/test",
        json={"proxyHost": "NL201.Proxy.NordVPN.com"},
    )
    assert response.status_code == 200
    assert response.json() == {"server": "nl201", "ip": "203.0.113.10", "elapsedMs": 17}
    assert calls == [("nl201.proxy.nordvpn.com", SAVED_USERNAME, SAVED_SECRET)]
    assert SAVED_SECRET not in response.text

    # Without a server selection the lowest-load catalog server is probed.
    response = await async_client.post("/api/settings/upstream-proxy/nordvpn/test", json={})
    assert response.status_code == 200
    assert calls[-1][0] == "nl201.proxy.nordvpn.com"


@pytest.mark.asyncio
async def test_nordvpn_test_maps_proxy_errors_without_echoing_credentials(
    async_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def auth_failure(*args: Any, **kwargs: Any) -> NordVpnTestResponse:
        raise NordVpnProxyAuthError("upstream says no")

    monkeypatch.setattr(settings_api_module, "probe_nordvpn_proxy", auth_failure)
    response = await async_client.post(
        "/api/settings/upstream-proxy/nordvpn/test",
        json={
            "username": FIXTURE_USERNAME,
            "password": "svc-secret",
            "proxyHost": "us101.proxy.nordvpn.com",
        },
    )
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "nordvpn_proxy_auth_failed"
    assert "svc-secret" not in response.text
    assert "upstream says no" not in response.text

    async def unreachable(*args: Any, **kwargs: Any) -> NordVpnTestResponse:
        raise NordVpnProxyUnreachableError("network detail")

    monkeypatch.setattr(settings_api_module, "probe_nordvpn_proxy", unreachable)
    response = await async_client.post(
        "/api/settings/upstream-proxy/nordvpn/test",
        json={
            "username": FIXTURE_USERNAME,
            "password": "svc-secret",
            "proxyHost": "us101.proxy.nordvpn.com",
        },
    )
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "nordvpn_unreachable"
    assert "network detail" not in response.text


@pytest.mark.asyncio
async def test_nordvpn_import_creates_encrypted_endpoints_and_optional_pool(async_client) -> None:
    existing = await _create_endpoint(
        async_client,
        name="Existing NL",
        host="nl201.proxy.nordvpn.com",
        username=EXISTING_USERNAME,
        password=EXISTING_SECRET,
    )

    response = await async_client.post(
        "/api/settings/upstream-proxy/nordvpn/import",
        json={
            "username": FIXTURE_USERNAME,
            "password": FIXTURE_SECRET,
            "poolName": "NordVPN Pool",
            "servers": [
                {"proxyHost": "nl201.proxy.nordvpn.com", "countryCode": "NL", "city": "Amsterdam"},
                {"proxyHost": "US101.Proxy.NordVPN.com", "countryCode": "US", "city": "New York"},
                {"proxyHost": "gb303.proxy.nordvpn.com", "countryCode": "GB", "city": "London"},
                {"proxyHost": "us101.proxy.nordvpn.com", "countryCode": "US", "city": "New York"},
            ],
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["skippedCount"] == 2
    assert payload["poolId"] is not None
    assert [endpoint["host"] for endpoint in payload["imported"]] == [
        "us101.proxy.nordvpn.com",
        "gb303.proxy.nordvpn.com",
    ]
    assert payload["imported"][0]["name"] == "🇺🇸 · US · New York · NordVPN us101"
    assert payload["imported"][0]["scheme"] == "https"
    assert payload["imported"][0]["port"] == 89
    assert payload["imported"][0]["plaintextCredentials"] is False
    assert "password" not in response.text
    assert FIXTURE_SECRET not in response.text

    async with SessionLocal() as session:
        rows = (await session.execute(select(ProxyEndpoint).order_by(ProxyEndpoint.name))).scalars().all()
        assert len(rows) == 3
        imported_rows = [row for row in rows if row.host in {"us101.proxy.nordvpn.com", "gb303.proxy.nordvpn.com"}]
        assert len(imported_rows) == 2
        encryptor = TokenEncryptor()
        assert {row.username for row in imported_rows} == {FIXTURE_USERNAME}
        assert all(bool(row.password_encrypted) for row in imported_rows)
        assert [encryptor.decrypt(row.password_encrypted) for row in imported_rows if row.password_encrypted] == [
            FIXTURE_SECRET
        ] * len(imported_rows)
        pool = await session.get(ProxyPool, payload["poolId"])
        assert pool is not None
        assert pool.name == "NordVPN Pool"
        members = (
            (
                await session.execute(
                    select(ProxyPoolMember)
                    .where(ProxyPoolMember.pool_id == pool.id)
                    .order_by(ProxyPoolMember.sort_order)
                )
            )
            .scalars()
            .all()
        )
        assert [member.endpoint_id for member in members] == [endpoint["id"] for endpoint in payload["imported"]]
        existing_row = await session.get(ProxyEndpoint, existing["id"])
        assert existing_row is not None
        assert existing_row.username == EXISTING_USERNAME

    repeat = await async_client.post(
        "/api/settings/upstream-proxy/nordvpn/import",
        json={
            "username": FIXTURE_USERNAME,
            "password": FIXTURE_SECRET,
            "poolName": "NordVPN Again",
            "servers": [
                {"proxyHost": "nl201.proxy.nordvpn.com"},
                {"proxyHost": "us101.proxy.nordvpn.com"},
                {"proxyHost": "gb303.proxy.nordvpn.com"},
            ],
        },
    )
    assert repeat.status_code == 200
    repeat_payload = repeat.json()
    assert repeat_payload["imported"] == []
    assert repeat_payload["skippedCount"] == 3
    assert repeat_payload["poolId"] is None
    async with SessionLocal() as session:
        pools = (await session.execute(select(ProxyPool))).scalars().all()
        assert [pool.name for pool in pools] == ["NordVPN Pool"]


@pytest.mark.asyncio
async def test_nordvpn_import_rejects_invalid_input_before_writing(async_client) -> None:
    no_credentials = await async_client.post(
        "/api/settings/upstream-proxy/nordvpn/import",
        json={"servers": [{"proxyHost": "us101.proxy.nordvpn.com"}]},
    )
    assert no_credentials.status_code == 400
    assert no_credentials.json()["error"]["code"] == "nordvpn_credentials_required"

    invalid_host = await async_client.post(
        "/api/settings/upstream-proxy/nordvpn/import",
        json={
            "username": FIXTURE_USERNAME,
            "password": FIXTURE_SECRET,
            "poolName": "Should Not Exist",
            "servers": [
                {"proxyHost": "us101.proxy.nordvpn.com"},
                {"proxyHost": "evil.example.com"},
            ],
        },
    )
    assert invalid_host.status_code == 400
    assert invalid_host.json()["error"]["code"] == "nordvpn_invalid_proxy_host"

    blank_pool = await async_client.post(
        "/api/settings/upstream-proxy/nordvpn/import",
        json={
            "username": FIXTURE_USERNAME,
            "password": FIXTURE_SECRET,
            "poolName": "   ",
            "servers": [{"proxyHost": "us101.proxy.nordvpn.com"}],
        },
    )
    assert blank_pool.status_code == 400
    assert blank_pool.json()["error"]["code"] == "invalid_proxy_pool_name"

    async with SessionLocal() as session:
        assert (await session.execute(select(ProxyEndpoint))).scalars().all() == []
        assert (await session.execute(select(ProxyPool))).scalars().all() == []


@pytest.mark.asyncio
async def test_nordvpn_import_does_not_create_pool_without_pool_name(async_client) -> None:
    response = await async_client.post(
        "/api/settings/upstream-proxy/nordvpn/import",
        json={
            "username": FIXTURE_USERNAME,
            "password": FIXTURE_SECRET,
            "servers": [{"proxyHost": "de404.proxy.nordvpn.com", "countryCode": "DE", "city": "Berlin"}],
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["poolId"] is None
    assert len(payload["imported"]) == 1
    assert payload["imported"][0]["name"] == "🇩🇪 · DE · Berlin · NordVPN de404"
    async with SessionLocal() as session:
        assert (await session.execute(select(ProxyPool))).scalars().all() == []
