from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AccountStatus
from app.modules.proxy.account_cache import RoutingAvailabilityCache


@pytest.mark.asyncio
@pytest.mark.parametrize("renew_mark", [False, True], ids=["old-mark-clears", "renewed-mark-survives"])
async def test_refresh_only_clears_the_unavailable_mark_it_observed(monkeypatch, renew_mark: bool) -> None:
    account_id = "account"
    session = Mock(spec=AsyncSession)
    session.in_transaction.return_value = False
    result = Mock()
    result.all.return_value = [(account_id, AccountStatus.ACTIVE)]
    session.execute = AsyncMock(return_value=result)
    cache = RoutingAvailabilityCache(lambda: session)
    monkeypatch.setattr("app.modules.proxy.account_cache.get_cache_invalidation_poller", lambda: None)

    await cache.refresh_from_db()
    cache.mark_unavailable(account_id)
    assert cache.is_unavailable(account_id)

    async def finish_read(_statement):
        if renew_mark:
            cache.mark_unavailable(account_id)
        return result

    session.execute = AsyncMock(side_effect=finish_read)
    await cache.refresh_from_db()
    assert cache.is_unavailable(account_id) is renew_mark

    session.execute = AsyncMock(return_value=result)
    await cache.refresh_from_db()
    assert not cache.is_unavailable(account_id)
