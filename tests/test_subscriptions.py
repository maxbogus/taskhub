"""Tests for global flat monthly subscriptions (M11).

A subscription is a fixed monthly cost, not a per-token price: it is keyed by
provider, applied globally and soft-archived instead of deleted.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from taskhub.services.subscriptions import (
    delete_subscription,
    global_subscriptions,
    list_subscriptions,
    subscription_to_dict,
    upsert_subscription,
)


async def test_upsert_creates_then_updates(session: AsyncSession) -> None:
    """Re-saving a provider updates the plan instead of duplicating it."""
    row = await upsert_subscription(session, provider="minimax", usd_per_month=20.0)
    await session.commit()
    assert row.provider == "minimax"
    assert row.usd_per_month_micro == 20_000_000

    again = await upsert_subscription(session, provider="minimax", usd_per_month=25.0)
    await session.commit()
    assert again.usd_per_month_micro == 25_000_000
    assert len(await list_subscriptions(session)) == 1


async def test_global_subscriptions_returns_active_amounts(session: AsyncSession) -> None:
    """The global view returns provider/amount pairs summing to the monthly total."""
    await upsert_subscription(session, provider="minimax", usd_per_month=20.0)
    await upsert_subscription(session, provider="clinepass", usd_per_month=10.0)
    await session.commit()

    subs = await global_subscriptions(session)
    assert len(subs) == 2
    assert ("minimax", Decimal("20")) in subs
    total = sum((amount for _provider, amount in subs), Decimal("0"))
    assert total == Decimal("30")


async def test_delete_soft_archives_and_upsert_restores(session: AsyncSession) -> None:
    """Deleting archives the plan; re-saving brings it back."""
    await upsert_subscription(session, provider="minimax", usd_per_month=20.0)
    await session.commit()

    assert await delete_subscription(session, "minimax") is True
    await session.commit()
    assert await list_subscriptions(session) == []
    assert len(await list_subscriptions(session, include_archived=True)) == 1

    await upsert_subscription(session, provider="minimax", usd_per_month=20.0)
    await session.commit()
    assert len(await list_subscriptions(session)) == 1


async def test_delete_unknown_provider_returns_false(session: AsyncSession) -> None:
    """Deleting a provider that was never added is a no-op, not an error."""
    assert await delete_subscription(session, "absent") is False


async def test_upsert_rejects_negative_amount(session: AsyncSession) -> None:
    """A negative amount would invert the cost."""
    with pytest.raises(ValueError):
        await upsert_subscription(session, provider="minimax", usd_per_month=-1.0)


async def test_upsert_rejects_blank_provider(session: AsyncSession) -> None:
    """A blank provider cannot be keyed."""
    with pytest.raises(ValueError):
        await upsert_subscription(session, provider="  ", usd_per_month=20.0)


async def test_subscription_to_dict(session: AsyncSession) -> None:
    """The dictionary view carries provider, amount and note."""
    row = await upsert_subscription(session, provider="minimax", usd_per_month=20.0, note="sub")
    payload = subscription_to_dict(row)
    assert payload["provider"] == "minimax"
    assert payload["usd_per_month"] == 20.0
    assert payload["note"] == "sub"
