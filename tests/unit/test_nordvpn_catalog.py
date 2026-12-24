from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

import app.modules.settings.nordvpn as nordvpn_module
from app.modules.settings.nordvpn import (
    NORDVPN_CATALOG_URL,
    NORDVPN_PROXY_HOST_SUFFIX,
    NordVpnCatalogUnavailableError,
    NordVpnProxyAuthError,
    NordVpnProxyUnreachableError,
    fetch_nordvpn_catalog,
    lowest_load_server,
    normalize_proxy_host,
    parse_catalog,
    probe_nordvpn_proxy,
    proxy_display_name,
    short_proxy_server,
    unique_proxy_name,
)

pytestmark = pytest.mark.unit

_FIXTURE_USER = "fixture-user"
_FIXTURE_SECRET = "-".join(("fixture", "pass"))


def _catalog_payload() -> dict[str, Any]:
    return {
        "locations": [
            {"id": 1, "country": {"name": "United States", "code": "US"}, "city": {"name": "New York"}},
            {"id": 2, "country": {"name": "Netherlands", "code": "NL"}, "city": {"name": "Amsterdam"}},
            {"id": 3, "country": {"name": "Japan", "code": "JP"}, "city": {"name": "Tokyo"}},
        ],
        "servers": [
            {
                "id": 101,
                "name": "US 101",
                "hostname": "us101.nordvpn.com",
                "status": "online",
                "load": 72,
                "location_ids": [999, 1],
                "technologies": [
                    {
                        "id": 21,
                        "status": "online",
                        "metadata": [{"name": "proxy_hostname", "value": "US101.Proxy.NordVPN.com"}],
                    }
                ],
            },
            {
                "id": "102",
                "name": "US 102",
                "hostname": "us102.nordvpn.com",
                "status": "online",
                "load": "12.6",
                "location_ids": [1],
                "technologies": [
                    {
                        "id": 21,
                        "status": "online",
                        "metadata": [{"name": "proxy_hostname", "value": "us102.proxy.nordvpn.com"}],
                    }
                ],
            },
            {
                "id": 201,
                "name": "NL 201",
                "hostname": "nl201.nordvpn.com",
                "status": "online",
                "load": 5,
                "location_ids": [2],
                "technologies": [
                    {
                        "id": 21,
                        "status": "online",
                        "metadata": [{"name": "proxy_hostname", "value": "nl201.proxy.nordvpn.com"}],
                    }
                ],
            },
            {
                # Offline servers and non-proxy or malformed hosts are skipped.
                "id": 301,
                "hostname": "us301.nordvpn.com",
                "status": "offline",
                "location_ids": [1],
                "technologies": [
                    {
                        "id": 21,
                        "status": "online",
                        "metadata": [{"name": "proxy_hostname", "value": "us301.proxy.nordvpn.com"}],
                    }
                ],
            },
            {
                "id": 302,
                "hostname": "nl302.nordvpn.com",
                "status": "online",
                "location_ids": [2],
                "technologies": [
                    {
                        "id": 21,
                        "status": "offline",
                        "metadata": [{"name": "proxy_hostname", "value": "nl302.proxy.nordvpn.com"}],
                    }
                ],
            },
            {
                "id": 303,
                "hostname": "jp303.nordvpn.com",
                "status": "online",
                "location_ids": [3],
                "technologies": [
                    {
                        "id": 1,
                        "status": "online",
                        "metadata": [{"name": "proxy_hostname", "value": "jp303.proxy.nordvpn.com"}],
                    }
                ],
            },
            {
                "id": 304,
                "hostname": "evil.example.com",
                "status": "online",
                "location_ids": [3],
                "technologies": [
                    {
                        "id": 21,
                        "status": "online",
                        "metadata": [{"name": "proxy_hostname", "value": "evil.example.com"}],
                    }
                ],
            },
            {
                # Duplicate proxy host and malformed hostname are skipped.
                "id": 305,
                "hostname": "us101.nordvpn.com",
                "status": "online",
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
                "id": 306,
                "hostname": "jp306.nordvpn.com",
                "status": "online",
                "location_ids": [3],
                "technologies": [
                    {
                        "id": 21,
                        "status": "online",
                        "metadata": [{"name": "proxy_hostname", "value": "jp_306.proxy.nordvpn.com"}],
                    }
                ],
            },
        ],
    }


def test_parse_catalog_filters_online_proxy_ssl_servers_and_groups_countries() -> None:
    catalog = parse_catalog(json.dumps(_catalog_payload()))

    assert [country.code for country in catalog.countries] == ["NL", "US"]
    assert catalog.total_servers == 3
    netherlands = catalog.countries[0]
    assert netherlands.name == "Netherlands"
    assert netherlands.server_count == 1
    assert netherlands.servers[0].proxy_host == "nl201.proxy.nordvpn.com"
    assert netherlands.servers[0].server == "nl201"
    assert netherlands.servers[0].city == "Amsterdam"

    united_states = catalog.countries[1]
    assert [server.server for server in united_states.servers] == ["us102", "us101"]
    assert united_states.servers[0].load == 13
    assert united_states.servers[1].proxy_host == "us101.proxy.nordvpn.com"
    assert united_states.servers[1].id == "101"
    lowest = lowest_load_server(catalog)
    assert lowest is not None
    assert lowest.proxy_host == "nl201.proxy.nordvpn.com"


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "not json",
        "[]",
        json.dumps({"locations": [], "servers": []}),
        json.dumps({"locations": "invalid", "servers": []}),
        json.dumps({"locations": [{"id": 1, "country": {"name": "X", "code": "XX"}}], "servers": [{}]}),
    ],
)
def test_parse_catalog_rejects_malformed_or_empty_catalogs(raw: str) -> None:
    with pytest.raises(NordVpnCatalogUnavailableError):
        parse_catalog(raw)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (" US101.Proxy.NordVPN.com ", "us101.proxy.nordvpn.com"),
        ("a-b.proxy.nordvpn.com", "a-b.proxy.nordvpn.com"),
        ("", None),
        ("proxy.nordvpn.com", None),
        (".proxy.nordvpn.com", None),
        ("us..proxy.nordvpn.com", None),
        ("us_101.proxy.nordvpn.com", None),
        ("evil.example.com", None),
        ("-us101.proxy.nordvpn.com", None),
        ("us101-.proxy.nordvpn.com", None),
        (f"{'a' * 64}.proxy.nordvpn.com", None),
        (f"{'a' * 65}.proxy.nordvpn.com", None),
    ],
)
def test_normalize_proxy_host_only_accepts_nordvpn_proxy_hostnames(raw: str, expected: str | None) -> None:
    assert normalize_proxy_host(raw) == expected


def test_display_names_are_clean_unique_and_bounded() -> None:
    assert short_proxy_server("us101.proxy.nordvpn.com") == "us101"
    assert proxy_display_name("nl", "Amsterdam\n", "nl201.proxy.nordvpn.com") == "🇳🇱 · NL · Amsterdam · NordVPN nl201"
    assert proxy_display_name("not-a-code", "Tokyo", "jp303.proxy.nordvpn.com") == "Tokyo · NordVPN jp303"
    assert len(proxy_display_name("US", "x" * 200, "us1.proxy.nordvpn.com")) <= 128

    taken: set[str] = {"nordvpn us101"}
    assert unique_proxy_name("NordVPN us101", taken) == "NordVPN us101 2"
    assert unique_proxy_name("NordVPN US101", taken) == "NordVPN US101 3"


class _FakeResponse:
    def __init__(self, status_code: int, payload: Any = None, text: str | None = None) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text if text is not None else json.dumps(payload)

    @property
    def is_success(self) -> bool:
        return 200 <= self.status_code < 300

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class _FakeAsyncClient:
    response: _FakeResponse | None = None
    error: Exception | None = None
    requests: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    async def __aenter__(self) -> "_FakeAsyncClient":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    async def get(self, url: str, headers: dict[str, str] | None = None) -> _FakeResponse:
        type(self).requests.append((url, self.kwargs, headers or {}))
        error = type(self).error
        if error is not None:
            raise error
        response = type(self).response
        assert response is not None
        return response


@pytest.mark.asyncio
async def test_probe_nordvpn_proxy_uses_https_proxy_and_returns_exit_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    _FakeAsyncClient.requests = []
    _FakeAsyncClient.error = None
    _FakeAsyncClient.response = _FakeResponse(200, {"ip": "203.0.113.10"})
    monkeypatch.setattr(nordvpn_module.httpx, "AsyncClient", _FakeAsyncClient)

    result = await probe_nordvpn_proxy("us101.proxy.nordvpn.com", _FIXTURE_USER, _FIXTURE_SECRET)

    assert result.server == "us101"
    assert result.ip == "203.0.113.10"
    assert result.elapsed_ms >= 0
    assert _FIXTURE_SECRET not in repr(result)
    url, kwargs, headers = _FakeAsyncClient.requests[0]
    assert url == nordvpn_module.NORDVPN_TEST_URL
    proxy_url = httpx.URL(kwargs["proxy"])
    assert proxy_url.scheme == "https"
    assert proxy_url.host == "us101.proxy.nordvpn.com"
    assert proxy_url.port == 89
    assert proxy_url.username == _FIXTURE_USER
    assert proxy_url.password == _FIXTURE_SECRET
    assert kwargs["trust_env"] is False
    assert headers == {"Accept": "application/json"}


@pytest.mark.asyncio
async def test_probe_nordvpn_proxy_classifies_auth_status(monkeypatch: pytest.MonkeyPatch) -> None:
    _FakeAsyncClient.error = None
    _FakeAsyncClient.response = _FakeResponse(407)
    monkeypatch.setattr(nordvpn_module.httpx, "AsyncClient", _FakeAsyncClient)

    with pytest.raises(NordVpnProxyAuthError):
        await probe_nordvpn_proxy("us101.proxy.nordvpn.com", _FIXTURE_USER, _FIXTURE_SECRET)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        "407 Proxy Authentication Required secret-detail",
        "401 Unauthorized secret-detail",
        "403 Forbidden secret-detail",
    ],
)
async def test_probe_nordvpn_proxy_classifies_connect_proxy_error_auth_failure(
    message: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _FakeAsyncClient.error = httpx.ProxyError(message)
    _FakeAsyncClient.response = None
    monkeypatch.setattr(nordvpn_module.httpx, "AsyncClient", _FakeAsyncClient)

    with pytest.raises(NordVpnProxyAuthError) as exc_info:
        await probe_nordvpn_proxy("us101.proxy.nordvpn.com", _FIXTURE_USER, _FIXTURE_SECRET)
    assert "secret-detail" not in str(exc_info.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        ("status", 500, None),
        ("error", 200, httpx.ProxyError("proxy rejected")),
        ("error", 200, httpx.ProxyError("502 Bad Gateway")),
        ("bad_json", 200, None),
        ("bad_ip", 200, {"ip": "not-an-ip"}),
    ],
)
async def test_probe_nordvpn_proxy_classifies_unreachable_failures(
    scenario: tuple[str, int, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kind, status, extra = scenario
    _FakeAsyncClient.error = None
    if kind == "error":
        _FakeAsyncClient.error = extra
        _FakeAsyncClient.response = None
    elif kind == "bad_json":
        _FakeAsyncClient.response = _FakeResponse(status, payload=None, text="not json")
    else:
        _FakeAsyncClient.response = _FakeResponse(status, payload=extra)
    monkeypatch.setattr(nordvpn_module.httpx, "AsyncClient", _FakeAsyncClient)

    with pytest.raises(NordVpnProxyUnreachableError):
        await probe_nordvpn_proxy("us101.proxy.nordvpn.com", _FIXTURE_USER, _FIXTURE_SECRET)


@pytest.mark.asyncio
async def test_fetch_nordvpn_catalog_uses_public_catalog_and_parses_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _FakeAsyncClient.requests = []
    _FakeAsyncClient.error = None
    _FakeAsyncClient.response = _FakeResponse(200, _catalog_payload())
    monkeypatch.setattr(nordvpn_module.httpx, "AsyncClient", _FakeAsyncClient)

    catalog = await fetch_nordvpn_catalog()

    assert catalog.total_servers == 3
    url, _, headers = _FakeAsyncClient.requests[0]
    assert url == NORDVPN_CATALOG_URL
    assert headers == {"Accept": "application/json"}


@pytest.mark.asyncio
async def test_fetch_nordvpn_catalog_maps_failures_to_catalog_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _FakeAsyncClient.error = httpx.ConnectError("offline")
    _FakeAsyncClient.response = None
    monkeypatch.setattr(nordvpn_module.httpx, "AsyncClient", _FakeAsyncClient)
    with pytest.raises(NordVpnCatalogUnavailableError):
        await fetch_nordvpn_catalog()

    _FakeAsyncClient.error = None
    _FakeAsyncClient.response = _FakeResponse(503)
    with pytest.raises(NordVpnCatalogUnavailableError):
        await fetch_nordvpn_catalog()


def test_proxy_host_suffix_constant_is_used_by_normalization() -> None:
    assert normalize_proxy_host(f"us101{NORDVPN_PROXY_HOST_SUFFIX}") == "us101.proxy.nordvpn.com"
