from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import column, func, insert, select, table, text

from app.core.crypto import TokenEncryptor
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus, StickySessionKind
from app.db.session import SessionLocal
from app.modules.accounts.repository import AccountsRepository
from app.modules.proxy.durable_bridge_coordinator import DurableBridgeSessionCoordinator
from app.modules.proxy.durable_bridge_repository import (
    DurableBridgeAliasRegistration,
    DurableBridgeRepository,
)
from app.modules.settings.repository import SettingsRepository
from app.modules.sticky_sessions.cleanup_scheduler import StickySessionCleanupScheduler

pytestmark = pytest.mark.integration

# ``key`` is a reserved word on MySQL, so the seeding inserts go through Core:
# each dialect's identifier preparer quotes the column where it must be quoted.
_STICKY_SESSIONS = table(
    "sticky_sessions",
    column("key"),
    column("account_id"),
    column("kind"),
    column("created_at"),
    column("updated_at"),
)


async def _create_accounts() -> list[Account]:
    encryptor = TokenEncryptor()
    accounts = [
        Account(
            id="sticky-api-a",
            chatgpt_account_id="sticky-api-a",
            email="sticky-a@example.com",
            plan_type="plus",
            access_token_encrypted=encryptor.encrypt("access-a"),
            refresh_token_encrypted=encryptor.encrypt("refresh-a"),
            id_token_encrypted=encryptor.encrypt("id-a"),
            last_refresh=utcnow(),
            status=AccountStatus.ACTIVE,
            deactivation_reason=None,
        ),
        Account(
            id="sticky-api-b",
            chatgpt_account_id="sticky-api-b",
            email="sticky-b@example.com",
            plan_type="plus",
            access_token_encrypted=encryptor.encrypt("access-b"),
            refresh_token_encrypted=encryptor.encrypt("refresh-b"),
            id_token_encrypted=encryptor.encrypt("id-b"),
            last_refresh=utcnow(),
            status=AccountStatus.ACTIVE,
            deactivation_reason=None,
        ),
    ]
    async with SessionLocal() as session:
        repo = AccountsRepository(session)
        for account in accounts:
            await repo.upsert(account)
    return accounts


async def _set_affinity_ttl(seconds: int) -> None:
    async with SessionLocal() as session:
        settings = await SettingsRepository(session).get_or_create()
        settings.openai_cache_affinity_max_age_seconds = seconds
        await session.commit()


@pytest.mark.asyncio
async def test_reassign_soft_affinity_preserves_hard_owner_and_rejects_stale_writer(async_client):
    accounts = await _create_accounts()
    for kind in (StickySessionKind.PROMPT_CACHE, StickySessionKind.CODEX_SESSION):
        await _insert_sticky_session(
            key="operator-switch", account_id=accounts[0].id, kind=kind, updated_at_offset_seconds=10
        )
    payload = {
        "key": "operator-switch",
        "kind": "prompt_cache",
        "expectedAccountId": accounts[0].id,
        "accountId": accounts[1].id,
    }
    response = await async_client.post("/api/sticky-sessions/reassign", json=payload)
    assert response.status_code == 200, response.text
    assert response.json() == {"status": "reassigned", "accountId": accounts[1].id}
    stale = await async_client.post("/api/sticky-sessions/reassign", json=payload)
    assert stale.status_code == 409
    entries = (await async_client.get("/api/sticky-sessions")).json()["entries"]
    assert {entry["kind"]: entry["accountId"] for entry in entries} == {
        "prompt_cache": accounts[1].id,
        "codex_session": accounts[0].id,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "key", "status", "policy", "expected_status"),
    [
        ("codex_session", "hard", "active", "normal", 400),
        ("sticky_thread", "thread", "active", "normal", 400),
        ("prompt_cache", "\ncodex_live_call:reserved", "active", "normal", 400),
        ("prompt_cache", "soft", "paused", "normal", 409),
        ("prompt_cache", "soft", "rate_limited", "normal", 409),
        ("prompt_cache", "soft", "quota_exceeded", "normal", 409),
        ("prompt_cache", "soft", "deactivated", "normal", 409),
        ("prompt_cache", "soft", "active", "preserve", 409),
    ],
)
async def test_reassign_rejects_hard_keys_and_unavailable_target(
    async_client, kind: str, key: str, status: str, policy: str, expected_status: int
):
    accounts = await _create_accounts()
    await _insert_sticky_session(
        key=key, account_id=accounts[0].id, kind=StickySessionKind(kind), updated_at_offset_seconds=10
    )
    async with SessionLocal() as session:
        target = await AccountsRepository(session).get_by_id(accounts[1].id)
        assert target is not None
        target.status = AccountStatus(status)
        target.routing_policy = policy
        await session.commit()
    response = await async_client.post(
        "/api/sticky-sessions/reassign",
        json={"key": key, "kind": kind, "expectedAccountId": accounts[0].id, "accountId": accounts[1].id},
    )
    assert response.status_code == expected_status, response.text
    async with SessionLocal() as session:
        owner = await session.scalar(text("SELECT account_id FROM sticky_sessions WHERE key=:key"), {"key": key})
        assert owner == accounts[0].id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    [
        "Authentication token invalidated - re-login required",
        "Authentication token revoked - re-login required",
        "Authentication failed after token refresh - re-login required",
    ],
)
async def test_reassign_rejects_invalidated_reauth_target(async_client, reason: str):
    accounts = await _create_accounts()
    await _insert_sticky_session(
        key="soft-reauth",
        account_id=accounts[0].id,
        kind=StickySessionKind.PROMPT_CACHE,
        updated_at_offset_seconds=10,
    )
    async with SessionLocal() as session:
        target = await AccountsRepository(session).get_by_id(accounts[1].id)
        assert target is not None
        target.status = AccountStatus.REAUTH_REQUIRED
        target.deactivation_reason = reason
        await session.commit()
    response = await async_client.post(
        "/api/sticky-sessions/reassign",
        json={
            "key": "soft-reauth",
            "kind": "prompt_cache",
            "expectedAccountId": accounts[0].id,
            "accountId": accounts[1].id,
        },
    )
    assert response.status_code == 409, response.text


async def _insert_sticky_session(
    *,
    key: str,
    account_id: str,
    kind: StickySessionKind,
    updated_at_offset_seconds: int,
) -> None:
    timestamp = utcnow() - timedelta(seconds=updated_at_offset_seconds)
    async with SessionLocal() as session:
        await session.execute(
            insert(_STICKY_SESSIONS).values(
                key=key,
                account_id=account_id,
                kind=kind.value,
                created_at=timestamp,
                updated_at=timestamp,
            )
        )
        await session.commit()


async def _insert_http_bridge_session(
    *,
    session_id: str,
    state: str,
    last_seen_offset_seconds: int,
    lease_seconds_remaining: int | None = None,
) -> None:
    timestamp = utcnow() - timedelta(seconds=last_seen_offset_seconds)
    lease_expires_at = (
        None if lease_seconds_remaining is None else utcnow() + timedelta(seconds=lease_seconds_remaining)
    )
    async with SessionLocal() as session:
        await session.execute(
            text(
                """
                INSERT INTO http_bridge_sessions (
                    id, session_key_kind, session_key_value, session_key_hash, api_key_scope,
                    owner_epoch, state, last_seen_at, lease_expires_at, created_at, updated_at
                )
                VALUES (
                    :id, 'session_header', :key_value, :key_hash, '__anonymous__',
                    1, :state, :timestamp, :lease_expires_at, :timestamp, :timestamp
                )
                """
            ),
            {
                "id": session_id,
                "key_value": f"{session_id}-key",
                "key_hash": f"{session_id}-hash",
                "state": state,
                "timestamp": timestamp,
                "lease_expires_at": lease_expires_at,
            },
        )
        await session.execute(
            text(
                """
                INSERT INTO http_bridge_session_aliases (
                    id, session_id, alias_kind, alias_value, alias_hash, api_key_scope, created_at, updated_at
                )
                VALUES (
                    :alias_id, :session_id, 'previous_response_id', :alias_value, :alias_hash,
                    '__anonymous__', :timestamp, :timestamp
                )
                """
            ),
            {
                "alias_id": f"{session_id}-alias",
                "session_id": session_id,
                "alias_value": f"{session_id}-response",
                "alias_hash": f"{session_id}-alias-hash",
                "timestamp": timestamp,
            },
        )
        await session.commit()


@pytest.mark.asyncio
async def test_durable_bridge_owned_alias_registration_is_epoch_fenced(db_setup):
    del db_setup
    coordinator = DurableBridgeSessionCoordinator(SessionLocal)
    claimed = await coordinator.claim_live_session(
        session_key_kind="session_header",
        session_key_value="sid-owned-alias-fence",
        api_key_id=None,
        instance_id="instance-a",
        owner_process_epoch="test-process",
        lease_ttl_seconds=60.0,
        account_id=None,
        model="gpt-5.6-sol",
        service_tier=None,
        latest_turn_state=None,
        latest_response_id=None,
        allow_takeover=True,
    )
    replaced = await coordinator.claim_live_session(
        session_key_kind="session_header",
        session_key_value="sid-owned-alias-fence",
        api_key_id=None,
        instance_id="instance-a",
        owner_process_epoch="test-process",
        lease_ttl_seconds=60.0,
        account_id=None,
        model="gpt-5.6-sol",
        service_tier=None,
        latest_turn_state=None,
        latest_response_id=None,
        allow_takeover=True,
        force_owner_epoch_advance=True,
    )

    stale_turn_registered = await coordinator.register_turn_state(
        session_id=claimed.session_id,
        api_key_id=None,
        instance_id="instance-a",
        owner_epoch=claimed.owner_epoch,
        turn_state="http_turn_stale_epoch",
        lease_ttl_seconds=60.0,
    )
    stale_response_registered = await coordinator.register_previous_response_id(
        session_id=claimed.session_id,
        api_key_id=None,
        instance_id="instance-a",
        owner_epoch=claimed.owner_epoch,
        response_id="resp_stale_epoch",
        lease_ttl_seconds=60.0,
    )
    current_turn_registered = await coordinator.register_turn_state(
        session_id=replaced.session_id,
        api_key_id=None,
        instance_id="instance-a",
        owner_epoch=replaced.owner_epoch,
        turn_state="http_turn_current_epoch",
        lease_ttl_seconds=60.0,
    )
    current_response_registered = await coordinator.register_previous_response_id(
        session_id=replaced.session_id,
        api_key_id=None,
        instance_id="instance-a",
        owner_epoch=replaced.owner_epoch,
        response_id="resp_current_epoch",
        lease_ttl_seconds=60.0,
    )

    assert stale_turn_registered == DurableBridgeAliasRegistration.OWNER_FENCED
    assert stale_response_registered == DurableBridgeAliasRegistration.OWNER_FENCED
    assert current_turn_registered == DurableBridgeAliasRegistration.REGISTERED
    assert current_response_registered == DurableBridgeAliasRegistration.REGISTERED
    assert (
        await coordinator.lookup_turn_state_target(
            turn_state="http_turn_stale_epoch",
            api_key_id=None,
        )
        is None
    )
    assert (
        await coordinator.lookup_request_targets(
            session_key_kind="request",
            session_key_value="req-stale-epoch",
            api_key_id=None,
            turn_state=None,
            session_header=None,
            previous_response_id="resp_stale_epoch",
        )
        is None
    )
    by_current_turn = await coordinator.lookup_turn_state_target(
        turn_state="http_turn_current_epoch",
        api_key_id=None,
    )
    by_current_response = await coordinator.lookup_request_targets(
        session_key_kind="request",
        session_key_value="req-current-epoch",
        api_key_id=None,
        turn_state=None,
        session_header=None,
        previous_response_id="resp_current_epoch",
    )
    assert by_current_turn is not None
    assert by_current_turn.owner_epoch == replaced.owner_epoch
    assert by_current_response is not None
    assert by_current_response.owner_epoch == replaced.owner_epoch


@pytest.mark.asyncio
async def test_sticky_sessions_api_lists_metadata_and_purges_stale(async_client):
    accounts = await _create_accounts()
    await _set_affinity_ttl(60)
    await _insert_sticky_session(
        key="prompt-cache-stale",
        account_id=accounts[0].id,
        kind=StickySessionKind.PROMPT_CACHE,
        updated_at_offset_seconds=600,
    )
    await _insert_sticky_session(
        key="prompt-cache-fresh",
        account_id=accounts[0].id,
        kind=StickySessionKind.PROMPT_CACHE,
        updated_at_offset_seconds=10,
    )
    await _insert_sticky_session(
        key="codex-session-old",
        account_id=accounts[1].id,
        kind=StickySessionKind.CODEX_SESSION,
        updated_at_offset_seconds=600,
    )

    response = await async_client.get("/api/sticky-sessions")
    assert response.status_code == 200
    payload = response.json()
    entries = {entry["key"]: entry for entry in payload["entries"]}
    assert payload["total"] == 3
    assert payload["hasMore"] is False

    assert entries["prompt-cache-stale"]["kind"] == "prompt_cache"
    assert entries["prompt-cache-stale"]["displayName"] == "sticky-a@example.com"
    assert entries["prompt-cache-stale"]["isStale"] is True
    assert entries["prompt-cache-stale"]["expiresAt"] is not None
    assert entries["prompt-cache-fresh"]["displayName"] == "sticky-a@example.com"
    assert entries["prompt-cache-fresh"]["isStale"] is False
    assert entries["codex-session-old"]["kind"] == "codex_session"
    assert entries["codex-session-old"]["displayName"] == "sticky-b@example.com"
    assert entries["codex-session-old"]["isStale"] is False
    assert entries["codex-session-old"]["expiresAt"] is None

    response = await async_client.get("/api/sticky-sessions", params={"staleOnly": "true"})
    assert response.status_code == 200
    stale_payload = response.json()
    assert [entry["key"] for entry in stale_payload["entries"]] == ["prompt-cache-stale"]
    assert stale_payload["total"] == 1
    assert stale_payload["hasMore"] is False

    response = await async_client.post("/api/sticky-sessions/purge", json={"staleOnly": True})
    assert response.status_code == 200
    assert response.json()["deletedCount"] == 1

    response = await async_client.get("/api/sticky-sessions")
    assert response.status_code == 200
    remaining_keys = {entry["key"] for entry in response.json()["entries"]}
    assert remaining_keys == {"prompt-cache-fresh", "codex-session-old"}


@pytest.mark.asyncio
async def test_sticky_sessions_api_hides_and_protects_reserved_live_bindings(async_client):
    accounts = await _create_accounts()
    await _set_affinity_ttl(60)
    reserved_keys = {
        name: f"\ncodex_live_call:{name}" for name in ("listed", "single-delete", "bulk-delete", "filtered-delete")
    }
    for key in reserved_keys.values():
        await _insert_sticky_session(
            key=key,
            account_id=accounts[0].id,
            kind=StickySessionKind.CODEX_SESSION,
            updated_at_offset_seconds=5,
        )
    await _insert_sticky_session(
        key="visible-codex-session",
        account_id=accounts[1].id,
        kind=StickySessionKind.CODEX_SESSION,
        updated_at_offset_seconds=5,
    )
    # An LF-prefixed key outside the Live-call namespace (the pre-existing
    # selection-affinity shape) is NOT reserved: it stays operator-visible
    # and operator-deletable.
    affinity_key = "\ncodex-lb-affinity-v1:regression"
    await _insert_sticky_session(
        key=affinity_key,
        account_id=accounts[1].id,
        kind=StickySessionKind.CODEX_SESSION,
        updated_at_offset_seconds=5,
    )

    listed = await async_client.get("/api/sticky-sessions", params={"kind": "codex_session"})
    assert listed.status_code == 200
    assert listed.json()["total"] == 2
    assert {entry["key"] for entry in listed.json()["entries"]} == {"visible-codex-session", affinity_key}

    affinity_delete = await async_client.post(
        "/api/sticky-sessions/delete",
        json={"sessions": [{"key": affinity_key, "kind": "codex_session"}]},
    )
    assert affinity_delete.status_code == 200
    assert affinity_delete.json()["deletedCount"] == 1
    assert affinity_delete.json()["failed"] == []

    single_delete = await async_client.post(
        "/api/sticky-sessions/delete",
        json={"sessions": [{"key": reserved_keys["single-delete"], "kind": "codex_session"}]},
    )
    assert single_delete.status_code == 200
    assert single_delete.json() == {
        "deletedCount": 0,
        "deleted": [],
        "failed": [{"key": reserved_keys["single-delete"], "kind": "codex_session", "reason": "not_found"}],
    }

    bulk_delete = await async_client.post(
        "/api/sticky-sessions/delete",
        json={"sessions": [{"key": reserved_keys["bulk-delete"], "kind": "codex_session"}]},
    )
    assert bulk_delete.status_code == 200
    assert bulk_delete.json() == {
        "deletedCount": 0,
        "deleted": [],
        "failed": [{"key": reserved_keys["bulk-delete"], "kind": "codex_session", "reason": "not_found"}],
    }

    filtered_delete = await async_client.post("/api/sticky-sessions/delete-filtered", json={})
    assert filtered_delete.status_code == 200
    assert filtered_delete.json() == {"deletedCount": 1}

    async with SessionLocal() as session:
        remaining_reserved = set(
            (
                await session.execute(
                    select(_STICKY_SESSIONS.c.key).where(_STICKY_SESSIONS.c.key.like("\ncodex_live_call:%")),
                )
            ).scalars()
        )
    assert remaining_reserved == set(reserved_keys.values())


@pytest.mark.asyncio
async def test_sticky_sessions_api_filters_by_account_and_key(async_client):
    accounts = await _create_accounts()
    await _set_affinity_ttl(60)
    await _insert_sticky_session(
        key="alpha-thread-1",
        account_id=accounts[0].id,
        kind=StickySessionKind.STICKY_THREAD,
        updated_at_offset_seconds=5,
    )
    await _insert_sticky_session(
        key="alpha-thread-2",
        account_id=accounts[1].id,
        kind=StickySessionKind.STICKY_THREAD,
        updated_at_offset_seconds=10,
    )
    await _insert_sticky_session(
        key="beta-cache",
        account_id=accounts[0].id,
        kind=StickySessionKind.PROMPT_CACHE,
        updated_at_offset_seconds=15,
    )

    response = await async_client.get("/api/sticky-sessions", params={"accountQuery": "sticky-a"})
    assert response.status_code == 200
    assert {(entry["key"], entry["displayName"]) for entry in response.json()["entries"]} == {
        ("alpha-thread-1", "sticky-a@example.com"),
        ("beta-cache", "sticky-a@example.com"),
    }
    assert response.json()["total"] == 2

    response = await async_client.get("/api/sticky-sessions", params={"keyQuery": "alpha-thread"})
    assert response.status_code == 200
    assert {(entry["key"], entry["displayName"]) for entry in response.json()["entries"]} == {
        ("alpha-thread-1", "sticky-a@example.com"),
        ("alpha-thread-2", "sticky-b@example.com"),
    }
    assert response.json()["total"] == 2

    response = await async_client.get(
        "/api/sticky-sessions",
        params={"accountQuery": "sticky-a", "keyQuery": "beta"},
    )
    assert response.status_code == 200
    assert [(entry["key"], entry["displayName"]) for entry in response.json()["entries"]] == [
        ("beta-cache", "sticky-a@example.com")
    ]
    assert response.json()["total"] == 1


@pytest.mark.asyncio
async def test_sticky_sessions_api_sorts_by_supported_fields(async_client):
    accounts = await _create_accounts()
    await _set_affinity_ttl(60)
    await _insert_sticky_session(
        key="sort-z",
        account_id=accounts[1].id,
        kind=StickySessionKind.STICKY_THREAD,
        updated_at_offset_seconds=20,
    )
    await _insert_sticky_session(
        key="sort-a",
        account_id=accounts[0].id,
        kind=StickySessionKind.STICKY_THREAD,
        updated_at_offset_seconds=10,
    )
    await _insert_sticky_session(
        key="sort-m",
        account_id=accounts[0].id,
        kind=StickySessionKind.STICKY_THREAD,
        updated_at_offset_seconds=30,
    )

    response = await async_client.get("/api/sticky-sessions", params={"sortBy": "key", "sortDir": "asc"})
    assert response.status_code == 200
    assert [entry["key"] for entry in response.json()["entries"]] == ["sort-a", "sort-m", "sort-z"]

    response = await async_client.get("/api/sticky-sessions", params={"sortBy": "account", "sortDir": "asc"})
    assert response.status_code == 200
    assert [entry["displayName"] for entry in response.json()["entries"]] == [
        "sticky-a@example.com",
        "sticky-a@example.com",
        "sticky-b@example.com",
    ]

    response = await async_client.get("/api/sticky-sessions", params={"sortBy": "updated_at", "sortDir": "asc"})
    assert response.status_code == 200
    assert [entry["key"] for entry in response.json()["entries"]] == ["sort-m", "sort-z", "sort-a"]


@pytest.mark.asyncio
async def test_sticky_sessions_api_deletes_filtered_rows(async_client):
    accounts = await _create_accounts()
    await _set_affinity_ttl(60)
    await _insert_sticky_session(
        key="cleanup-alpha-1",
        account_id=accounts[0].id,
        kind=StickySessionKind.STICKY_THREAD,
        updated_at_offset_seconds=5,
    )
    await _insert_sticky_session(
        key="cleanup-alpha-2",
        account_id=accounts[0].id,
        kind=StickySessionKind.PROMPT_CACHE,
        updated_at_offset_seconds=10,
    )
    await _insert_sticky_session(
        key="cleanup-beta",
        account_id=accounts[1].id,
        kind=StickySessionKind.STICKY_THREAD,
        updated_at_offset_seconds=15,
    )

    response = await async_client.post(
        "/api/sticky-sessions/delete-filtered",
        json={"accountQuery": "sticky-a", "keyQuery": "cleanup-alpha"},
    )
    assert response.status_code == 200
    assert response.json() == {"deletedCount": 2}

    response = await async_client.get("/api/sticky-sessions")
    assert response.status_code == 200
    assert {(entry["key"], entry["displayName"]) for entry in response.json()["entries"]} == {
        ("cleanup-beta", "sticky-b@example.com")
    }


@pytest.mark.asyncio
async def test_sticky_sessions_api_rejects_non_stale_purge_requests(async_client):
    accounts = await _create_accounts()
    await _set_affinity_ttl(60)
    await _insert_sticky_session(
        key="prompt-cache-stale",
        account_id=accounts[0].id,
        kind=StickySessionKind.PROMPT_CACHE,
        updated_at_offset_seconds=600,
    )
    await _insert_sticky_session(
        key="codex-session-old",
        account_id=accounts[1].id,
        kind=StickySessionKind.CODEX_SESSION,
        updated_at_offset_seconds=600,
    )

    response = await async_client.post("/api/sticky-sessions/purge", json={"staleOnly": False})
    assert response.status_code == 422

    response = await async_client.get("/api/sticky-sessions")
    assert response.status_code == 200
    payload = response.json()
    assert payload["stalePromptCacheCount"] == 1
    assert {entry["key"] for entry in payload["entries"]} == {"prompt-cache-stale", "codex-session-old"}


@pytest.mark.asyncio
async def test_sticky_sessions_api_counts_hidden_stale_rows_and_deletes_by_kind(async_client):
    accounts = await _create_accounts()
    await _set_affinity_ttl(60)

    for index in range(101):
        await _insert_sticky_session(
            key=f"fresh-session-{index:03d}",
            account_id=accounts[index % len(accounts)].id,
            kind=StickySessionKind.STICKY_THREAD,
            updated_at_offset_seconds=index + 1,
        )

    await _insert_sticky_session(
        key="shared-key",
        account_id=accounts[0].id,
        kind=StickySessionKind.PROMPT_CACHE,
        updated_at_offset_seconds=600,
    )
    await _insert_sticky_session(
        key="shared-key",
        account_id=accounts[1].id,
        kind=StickySessionKind.CODEX_SESSION,
        updated_at_offset_seconds=5,
    )

    response = await async_client.get("/api/sticky-sessions", params={"limit": "10", "offset": "0"})
    assert response.status_code == 200
    payload = response.json()

    assert payload["stalePromptCacheCount"] == 1
    assert payload["total"] == 103
    assert payload["hasMore"] is True
    assert len(payload["entries"]) == 10
    assert not any(entry["key"] == "shared-key" and entry["kind"] == "prompt_cache" for entry in payload["entries"])
    assert any(entry["key"] == "shared-key" and entry["kind"] == "codex_session" for entry in payload["entries"])

    response = await async_client.get(
        "/api/sticky-sessions", params={"staleOnly": "true", "limit": "10", "offset": "0"}
    )
    assert response.status_code == 200
    stale_payload = response.json()
    assert stale_payload["stalePromptCacheCount"] == 1
    assert stale_payload["total"] == 1
    assert stale_payload["hasMore"] is False
    assert [(entry["key"], entry["kind"]) for entry in stale_payload["entries"]] == [("shared-key", "prompt_cache")]

    response = await async_client.post(
        "/api/sticky-sessions/delete",
        json={"sessions": [{"key": "shared-key", "kind": "prompt_cache"}]},
    )
    assert response.status_code == 200
    assert response.json()["deletedCount"] == 1

    response = await async_client.get("/api/sticky-sessions")
    assert response.status_code == 200
    after_delete = response.json()
    assert after_delete["stalePromptCacheCount"] == 0
    assert after_delete["total"] == 102
    assert any(entry["key"] == "shared-key" and entry["kind"] == "codex_session" for entry in after_delete["entries"])


@pytest.mark.asyncio
async def test_sticky_sessions_api_applies_offset_before_returning_page(async_client):
    accounts = await _create_accounts()
    await _set_affinity_ttl(60)

    for index in range(15):
        await _insert_sticky_session(
            key=f"page-session-{index:02d}",
            account_id=accounts[index % len(accounts)].id,
            kind=StickySessionKind.STICKY_THREAD,
            updated_at_offset_seconds=index + 1,
        )

    response = await async_client.get("/api/sticky-sessions", params={"limit": "10", "offset": "10"})
    assert response.status_code == 200
    payload = response.json()

    assert payload["total"] == 15
    assert payload["hasMore"] is False
    assert len(payload["entries"]) == 5


@pytest.mark.asyncio
async def test_sticky_sessions_api_deletes_selected_identifiers(async_client):
    accounts = await _create_accounts()
    await _set_affinity_ttl(60)

    await _insert_sticky_session(
        key="shared-key",
        account_id=accounts[0].id,
        kind=StickySessionKind.PROMPT_CACHE,
        updated_at_offset_seconds=600,
    )
    await _insert_sticky_session(
        key="shared-key",
        account_id=accounts[1].id,
        kind=StickySessionKind.CODEX_SESSION,
        updated_at_offset_seconds=5,
    )
    await _insert_sticky_session(
        key="folder/session",
        account_id=accounts[0].id,
        kind=StickySessionKind.STICKY_THREAD,
        updated_at_offset_seconds=5,
    )

    response = await async_client.post(
        "/api/sticky-sessions/delete",
        json={
            "sessions": [
                {"key": "shared-key", "kind": "prompt_cache"},
                {"key": "folder/session", "kind": "sticky_thread"},
            ]
        },
    )
    assert response.status_code == 200
    assert response.json()["deletedCount"] == 2
    assert response.json()["deleted"] == [
        {"key": "shared-key", "kind": "prompt_cache"},
        {"key": "folder/session", "kind": "sticky_thread"},
    ]
    assert response.json()["failed"] == []

    response = await async_client.get("/api/sticky-sessions")
    assert response.status_code == 200
    remaining = {(entry["key"], entry["kind"]) for entry in response.json()["entries"]}
    assert remaining == {("shared-key", "codex_session")}


@pytest.mark.asyncio
async def test_sticky_sessions_api_reports_partial_failures_for_bulk_delete(async_client):
    accounts = await _create_accounts()
    await _set_affinity_ttl(60)

    await _insert_sticky_session(
        key="shared-key",
        account_id=accounts[0].id,
        kind=StickySessionKind.PROMPT_CACHE,
        updated_at_offset_seconds=600,
    )

    response = await async_client.post(
        "/api/sticky-sessions/delete",
        json={
            "sessions": [
                {"key": "shared-key", "kind": "prompt_cache"},
                {"key": "missing-key", "kind": "sticky_thread"},
            ]
        },
    )
    assert response.status_code == 200
    assert response.json() == {
        "deletedCount": 1,
        "deleted": [
            {"key": "shared-key", "kind": "prompt_cache"},
        ],
        "failed": [
            {"key": "missing-key", "kind": "sticky_thread", "reason": "not_found"},
        ],
    }


@pytest.mark.asyncio
async def test_sticky_sessions_api_rejects_duplicate_bulk_delete_targets(async_client):
    response = await async_client.post(
        "/api/sticky-sessions/delete",
        json={
            "sessions": [
                {"key": "shared-key", "kind": "prompt_cache"},
                {"key": "shared-key", "kind": "prompt_cache"},
            ]
        },
    )

    assert response.status_code == 422
    assert response.json() == {
        "error": {
            "code": "validation_error",
            "message": "Invalid request payload",
        }
    }


@pytest.mark.asyncio
async def test_sticky_sessions_api_deletes_slash_containing_keys(async_client):
    accounts = await _create_accounts()
    await _set_affinity_ttl(60)
    sticky_key = "folder/session"

    await _insert_sticky_session(
        key=sticky_key,
        account_id=accounts[0].id,
        kind=StickySessionKind.PROMPT_CACHE,
        updated_at_offset_seconds=10,
    )

    response = await async_client.get("/api/sticky-sessions")
    assert response.status_code == 200
    assert any(entry["key"] == sticky_key for entry in response.json()["entries"])

    response = await async_client.post(
        "/api/sticky-sessions/delete",
        json={"sessions": [{"key": sticky_key, "kind": "prompt_cache"}]},
    )
    assert response.status_code == 200
    assert response.json()["deletedCount"] == 1

    response = await async_client.get("/api/sticky-sessions")
    assert response.status_code == 200
    assert all(entry["key"] != sticky_key for entry in response.json()["entries"])


@pytest.mark.asyncio
async def test_sticky_sessions_cleanup_scheduler_removes_stale_prompt_cache_and_closed_bridge_sessions(db_setup):
    accounts = await _create_accounts()
    await _set_affinity_ttl(60)
    await _insert_sticky_session(
        key="cleanup-stale",
        account_id=accounts[0].id,
        kind=StickySessionKind.PROMPT_CACHE,
        updated_at_offset_seconds=600,
    )
    await _insert_sticky_session(
        key="cleanup-durable",
        account_id=accounts[1].id,
        kind=StickySessionKind.STICKY_THREAD,
        updated_at_offset_seconds=600,
    )
    await _insert_http_bridge_session(
        session_id="closed-stale-session",
        state="closed",
        last_seen_offset_seconds=600,
    )
    await _insert_http_bridge_session(
        session_id="active-stale-session",
        state="active",
        # Beyond the full reuse window (max of affinity, prompt-cache/codex/base
        # idle TTLs; prompt-cache idle TTL default is 3600s) so the row is truly
        # unreusable and the abandoned-row purge removes it.
        last_seen_offset_seconds=7200,
    )
    await _insert_http_bridge_session(
        session_id="active-reuse-window-session",
        state="active",
        # Past the 60s affinity cutoff but within the 3600s prompt-cache reuse
        # window, so the still-reusable session must keep its ACTIVE durable row.
        last_seen_offset_seconds=1800,
    )
    await _insert_http_bridge_session(
        session_id="active-leased-session",
        state="active",
        last_seen_offset_seconds=600,
        lease_seconds_remaining=3600,
    )
    await _insert_http_bridge_session(
        session_id="closed-fresh-session",
        state="closed",
        last_seen_offset_seconds=10,
    )

    scheduler = StickySessionCleanupScheduler(interval_seconds=300, enabled=True)
    await scheduler._cleanup_once()

    async with SessionLocal() as session:
        remaining = {
            row[0]
            for row in (
                await session.execute(select(_STICKY_SESSIONS.c.key).order_by(_STICKY_SESSIONS.c.key))
            ).fetchall()
        }
        bridge_remaining = {
            row[0]
            for row in (await session.execute(text("SELECT id FROM http_bridge_sessions ORDER BY id"))).fetchall()
        }
        alias_remaining = {
            row[0]
            for row in (
                await session.execute(text("SELECT session_id FROM http_bridge_session_aliases ORDER BY session_id"))
            ).fetchall()
        }

    assert remaining == {"cleanup-durable"}
    # active-stale-session has no lease and is stale beyond the full reuse
    # window, so the abandoned-row purge removes it. active-reuse-window-session
    # is still within the prompt-cache reuse window and must be kept, alongside
    # the leased active row and the fresh closed row.
    assert bridge_remaining == {
        "active-reuse-window-session",
        "active-leased-session",
        "closed-fresh-session",
    }
    assert alias_remaining == {
        "active-reuse-window-session",
        "active-leased-session",
        "closed-fresh-session",
    }


@pytest.mark.asyncio
async def test_durable_bridge_closed_session_purge_drains_multiple_batches(db_setup):
    for index in range(3):
        await _insert_http_bridge_session(
            session_id=f"closed-batched-session-{index}",
            state="closed",
            last_seen_offset_seconds=600,
        )
    await _insert_http_bridge_session(
        session_id="active-batched-session",
        state="active",
        last_seen_offset_seconds=600,
    )

    async with SessionLocal() as session:
        repo = DurableBridgeRepository(session)
        deleted = await repo.purge_closed_before(utcnow() - timedelta(seconds=60), batch_size=2)

    async with SessionLocal() as session:
        bridge_remaining = {
            row[0]
            for row in (await session.execute(text("SELECT id FROM http_bridge_sessions ORDER BY id"))).fetchall()
        }
        alias_remaining = {
            row[0]
            for row in (
                await session.execute(text("SELECT session_id FROM http_bridge_session_aliases ORDER BY session_id"))
            ).fetchall()
        }

    assert deleted == 3
    assert bridge_remaining == {"active-batched-session"}
    assert alias_remaining == {"active-batched-session"}


@pytest.mark.asyncio
async def test_sticky_sessions_api_deletes_filtered_chunks_large_match_set(async_client):
    """Regression test for the codex-lb #787 (D) bug: POST
    /api/sticky-sessions/delete-filtered used to issue a single
    DELETE...OR (key=:k AND kind=:t)... statement whose bind-parameter
    count grew with the match-set size, and trip SQLite's
    SQLITE_LIMIT_VARIABLE_NUMBER (999 on older libsqlite, 32766 on
    newer) with a 500 internal_error.

    Insert significantly more rows than the
    ``_DELETE_ENTRIES_CHUNK_SIZE`` constant guards against (250 pairs ->
    500 bind parameters per chunk) and assert the endpoint returns 200
    with the full delete count, proving the chunk loop ran without
    overflow.
    """

    accounts = await _create_accounts()
    await _set_affinity_ttl(60)

    bulk_count = 600
    async with SessionLocal() as session:
        for i in range(bulk_count):
            timestamp = utcnow() - timedelta(seconds=i)
            await session.execute(
                insert(_STICKY_SESSIONS).values(
                    key=f"bulk-delete-{i:04d}",
                    account_id=accounts[0].id,
                    kind=StickySessionKind.STICKY_THREAD.value,
                    created_at=timestamp,
                    updated_at=timestamp,
                )
            )
        await session.commit()

    response = await async_client.post(
        "/api/sticky-sessions/delete-filtered",
        json={"accountQuery": "sticky-a", "keyQuery": "bulk-delete-"},
    )
    assert response.status_code == 200
    assert response.json() == {"deletedCount": bulk_count}

    async with SessionLocal() as session:
        remaining = (
            await session.execute(
                select(func.count()).select_from(_STICKY_SESSIONS).where(_STICKY_SESSIONS.c.key.like("bulk-delete-%"))
            )
        ).scalar_one()
    assert remaining == 0


@pytest.mark.asyncio
async def test_purge_sticky_sessions_accepts_null_and_empty_body(async_client):
    json_headers = {"content-type": "application/json"}
    for kwargs in ({"content": b"null", "headers": json_headers}, {"json": {}}, {}):
        response = await async_client.post("/api/sticky-sessions/purge", **kwargs)
        assert response.status_code == 200, kwargs
        assert response.json()["deletedCount"] == 0
