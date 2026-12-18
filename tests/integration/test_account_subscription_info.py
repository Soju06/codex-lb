from datetime import date, datetime

import pytest

from app.core.crypto import TokenEncryptor
from app.db.models import Account, AccountStatus
from app.db.session import SessionLocal

pytestmark = pytest.mark.integration


async def seed_account(account_id: str = "subscription-test") -> str:
    encryptor = TokenEncryptor()
    async with SessionLocal() as session:
        session.add(
            Account(
                id=account_id,
                email=f"{account_id}@example.com",
                plan_type="plus",
                access_token_encrypted=encryptor.encrypt("access"),
                refresh_token_encrypted=encryptor.encrypt("refresh"),
                id_token_encrypted=encryptor.encrypt("id"),
                last_refresh=datetime(2026, 11, 26),
                status=AccountStatus.ACTIVE,
            )
        )
        await session.commit()
    return account_id


@pytest.mark.asyncio
async def test_subscription_save_read_clear_and_isolation(async_client):
    account_id = await seed_account()
    other_id = await seed_account("subscription-other")
    path = f"/api/accounts/{account_id}/subscription"
    payload = {"subscriptionExpiresOn": "2026-12-15", "sellerUrl": " https://example.com/cabinet?order=1 "}
    result = await async_client.put(path, json=payload)
    assert result.status_code == 200, result.text
    assert result.json() == {"accountId": account_id, **payload, "sellerUrl": payload["sellerUrl"].strip()}
    accounts = {a["accountId"]: a for a in (await async_client.get("/api/accounts")).json()["accounts"]}
    assert accounts[account_id]["subscriptionExpiresOn"] == "2026-12-15"
    assert accounts[other_id]["sellerUrl"] is None
    assert accounts[account_id]["status"] == "active"
    for expires, url in [(None, "https://example.com/cabinet"), ("2026-12-15", " "), (None, None)]:
        response = await async_client.put(path, json={"subscriptionExpiresOn": expires, "sellerUrl": url})
        assert response.status_code == 200
        assert response.json()["subscriptionExpiresOn"] == expires
        assert response.json()["sellerUrl"] == (url.strip() or None if url else None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "expires,url",
    [
        ("2026-02-30", "https://example.com"),
        ("2026-12-15T00:00:00Z", None),
        (1797292800, None),
        ("2026-12-15", "javascript:alert(1)"),
        (None, "/relative"),
        (None, "https://"),
        (None, "https://user:pass@example.com"),
        (None, "https://example.com/" + "界" * 600),
    ],
)
async def test_subscription_rejects_invalid_input_atomically(async_client, expires, url):
    account_id = await seed_account()
    response = await async_client.put(
        f"/api/accounts/{account_id}/subscription",
        json={
            "subscriptionExpiresOn": expires,
            "sellerUrl": url,
        },
    )
    assert response.status_code == 422, response.text
    async with SessionLocal() as session:
        account = await session.get(Account, account_id)
        assert account is not None
        assert account.subscription_expires_on is None
        assert account.seller_url is None


@pytest.mark.asyncio
async def test_subscription_pending_delete_and_missing(async_client):
    account_id = await seed_account()
    async with SessionLocal() as session:
        account = await session.get(Account, account_id)
        assert account is not None
        account.delete_requested_at = datetime(2026, 11, 26)
        await session.commit()
    for target in [account_id, "missing"]:
        response = await async_client.put(
            f"/api/accounts/{target}/subscription",
            json={
                "subscriptionExpiresOn": "2026-12-15",
                "sellerUrl": None,
            },
        )
        assert response.status_code == 404


@pytest.mark.asyncio
async def test_subscription_metadata_survives_credential_replacement(async_client):
    from app.modules.accounts.repository import AccountsRepository

    account_id = await seed_account()
    async with SessionLocal() as session:
        account = await session.get(Account, account_id)
        assert account is not None
        account.subscription_expires_on = date(2026, 12, 15)
        account.seller_url = "https://example.com/cabinet"
        await session.commit()
        replacement = Account(
            id=account_id,
            email=account.email,
            plan_type="plus",
            access_token_encrypted=account.access_token_encrypted,
            refresh_token_encrypted=account.refresh_token_encrypted,
            id_token_encrypted=account.id_token_encrypted,
            last_refresh=datetime(2026, 11, 27),
            status=AccountStatus.ACTIVE,
        )
        await AccountsRepository(session).upsert_account_slot(replacement)
        await session.refresh(account)
        assert account.subscription_expires_on == date(2026, 12, 15)
        assert account.seller_url == "https://example.com/cabinet"
        assert await AccountsRepository(session).rotate_tokens(
            account_id,
            account.access_token_encrypted,
            account.refresh_token_encrypted,
            account.id_token_encrypted,
            datetime(2026, 11, 28),
            expected_refresh_token_encrypted=account.refresh_token_encrypted,
        )
        await session.refresh(account)
        assert account.subscription_expires_on == date(2026, 12, 15)
        assert account.seller_url == "https://example.com/cabinet"


@pytest.mark.asyncio
async def test_subscription_guest_can_read_url_but_cannot_write(app_instance, async_client, monkeypatch):
    from unittest.mock import AsyncMock

    import app.core.auth.dependencies as dependencies
    from app.core.auth.dashboard_access import guest_principal

    account_id = await seed_account()
    await async_client.put(
        f"/api/accounts/{account_id}/subscription",
        json={
            "subscriptionExpiresOn": "2026-12-15",
            "sellerUrl": "https://example.com/cabinet?id=1",
        },
    )
    original = dependencies.validate_dashboard_session
    principal = guest_principal()
    monkeypatch.setattr(dependencies, "validate_dashboard_session", AsyncMock(return_value=principal))
    monkeypatch.setitem(app_instance.dependency_overrides, original, lambda: principal)
    response = await async_client.get("/api/accounts")
    assert response.status_code == 200
    account = next(a for a in response.json()["accounts"] if a["accountId"] == account_id)
    assert account["sellerUrl"] == "https://example.com/cabinet?id=1"
    assert account["email"] != f"{account_id}@example.com"
    assert account["chatgptAccountId"] is None
    response = await async_client.put(
        f"/api/accounts/{account_id}/subscription",
        json={
            "subscriptionExpiresOn": None,
            "sellerUrl": None,
        },
    )
    assert response.status_code == 403


def test_subscription_migration_upgrade_downgrade_preserves_existing_data(tmp_path):
    from alembic import command
    from sqlalchemy import create_engine, text

    from app.db.migrate import _build_alembic_config, check_schema_drift, run_upgrade

    database_url = f"sqlite:///{(tmp_path / 'subscription.sqlite').as_posix()}"
    parent = "20260909_070000_expand_telemetry_v2"
    run_upgrade(database_url, parent, bootstrap_legacy=False)
    engine = create_engine(database_url)
    with engine.begin() as conn:
        conn.execute(
            text("""INSERT INTO accounts
            (id,email,plan_type,status,access_token_encrypted,refresh_token_encrypted,id_token_encrypted,last_refresh,codex_installation_id)
            VALUES ('existing','existing@example.com','plus','active',X'01',X'02',X'03','2026-11-26','installation')""")
        )
    run_upgrade(database_url, "head", bootstrap_legacy=False)
    assert not check_schema_drift(database_url)
    with engine.begin() as conn:
        row = conn.execute(text("SELECT subscription_expires_on,seller_url,access_token_encrypted FROM accounts")).one()
        assert row == (None, None, b"\x01")
        conn.execute(text("UPDATE accounts SET subscription_expires_on='2026-12-15',seller_url='https://example.com'"))
    run_upgrade(database_url, "head", bootstrap_legacy=False)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT seller_url FROM accounts")).scalar_one() == "https://example.com"
    command.downgrade(_build_alembic_config(database_url), parent)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT access_token_encrypted FROM accounts")).scalar_one() == b"\x01"
    run_upgrade(database_url, "head", bootstrap_legacy=False)
    assert not check_schema_drift(database_url)
    engine.dispose()


@pytest.mark.asyncio
async def test_subscription_accepts_http_url_up_to_declared_limit(async_client):
    account_id = await seed_account()
    url = "https://example.com/cabinet?order=" + "x" * 3000
    response = await async_client.put(
        f"/api/accounts/{account_id}/subscription",
        json={
            "subscriptionExpiresOn": None,
            "sellerUrl": url,
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["sellerUrl"] == url


@pytest.mark.asyncio
async def test_subscription_canonical_wins_and_separate_import_starts_empty(async_client):
    from sqlalchemy import select

    from app.modules.accounts.repository import AccountsRepository

    canonical_id = await seed_account("a-canonical")
    duplicate_id = await seed_account("z-duplicate")
    async with SessionLocal() as session:
        canonical = await session.get(Account, canonical_id)
        duplicate = await session.get(Account, duplicate_id)
        assert canonical is not None
        assert duplicate is not None
        for account in (canonical, duplicate):
            account.chatgpt_account_id = "shared-identity"
            account.email = "same@example.com"
        canonical.seller_url = "https://example.com/canonical"
        canonical.subscription_expires_on = date(2026, 12, 15)
        duplicate.seller_url = "https://example.com/duplicate"
        await session.commit()

        access_token_encrypted = canonical.access_token_encrypted
        refresh_token_encrypted = canonical.refresh_token_encrypted
        id_token_encrypted = canonical.id_token_encrypted

        def credential() -> Account:
            return Account(
                id=canonical_id,
                chatgpt_account_id="shared-identity",
                email="same@example.com",
                plan_type="plus",
                access_token_encrypted=access_token_encrypted,
                refresh_token_encrypted=refresh_token_encrypted,
                id_token_encrypted=id_token_encrypted,
                last_refresh=datetime(2026, 11, 27),
                status=AccountStatus.ACTIVE,
            )

        repo = AccountsRepository(session)
        stored = await repo.upsert(credential(), merge_by_email=False, merge_by_chatgpt_identity=True)
        assert stored.id == canonical_id
        assert stored.seller_url == "https://example.com/canonical"
        assert stored.subscription_expires_on == date(2026, 12, 15)
        assert (await session.scalars(select(Account.id))).all() == [canonical_id]
        separate = await repo.upsert(credential(), merge_by_email=False, merge_by_chatgpt_identity=False)
        assert separate.id != canonical_id
        assert separate.seller_url is None
        assert separate.subscription_expires_on is None
