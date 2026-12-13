"""Flat monthly AI subscriptions — global, not billed per token (M11).

A subscription (MiniMax, clinepass, …) costs the same per month no matter how
many tokens the agents burn. It is stored in the ``subscription`` table as
**micro-USD per month** (integers, matching the price convention) and read by
``economics_summary`` as a global flat cost on top of the per-token estimate.

Rules that mirror ``services/price_store.py``:

* one active plan per provider — re-saving updates it instead of duplicating;
* a cancelled plan is **soft-archived** (``archived_at``), never deleted;
* a zero or negative amount is rejected: a free plan adds nothing and would
  only add noise to the total.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from taskhub.models import Subscription
from taskhub.prices import MICRO_USD_PER_USD, to_micro_usd


def _utcnow() -> datetime:
    """Current time as a naive UTC timestamp (database convention)."""

    return datetime.now(UTC).replace(tzinfo=None)


def _to_decimal(micro: int) -> Decimal:
    """Convert a stored micro-USD amount to a ``Decimal`` of USD."""

    return (Decimal(micro) / Decimal(MICRO_USD_PER_USD)).quantize(Decimal("0.000001"))


async def list_subscriptions(
    session: AsyncSession, *, include_archived: bool = False
) -> list[Subscription]:
    """Return the subscriptions, active first, ordered by provider."""

    stmt = select(Subscription).order_by(Subscription.provider.asc())
    if not include_archived:
        stmt = stmt.where(Subscription.archived_at.is_(None))
    return list((await session.execute(stmt)).scalars().all())


async def upsert_subscription(
    session: AsyncSession,
    *,
    provider: str,
    usd_per_month: float,
    note: str | None = None,
) -> Subscription:
    """Create or update the monthly plan of one provider.

    Args:
        session: Database session.
        provider: Provider name (``minimax``, ``clinepass``, …).
        usd_per_month: Flat cost per month in USD.
        note: Optional free-form context.

    Returns:
        The stored row (restored if it was archived).

    Raises:
        ValueError: The provider is blank or the amount is negative.
    """

    name = provider.strip()
    if not name:
        raise ValueError("provider must not be empty")
    if float(usd_per_month) < 0:
        raise ValueError("usd_per_month must not be negative")
    micro = to_micro_usd(usd_per_month)

    row = (
        await session.execute(select(Subscription).where(Subscription.provider == name))
    ).scalar_one_or_none()
    if row is None:
        row = Subscription(provider=name, usd_per_month_micro=micro, note=note)
        session.add(row)
    else:
        row.usd_per_month_micro = micro
        row.archived_at = None
        if note is not None:
            row.note = note
    await session.flush()
    return row


async def delete_subscription(session: AsyncSession, provider: str) -> bool:
    """Soft-archive a provider's plan; returns ``False`` when it is unknown."""

    row = (
        await session.execute(select(Subscription).where(Subscription.provider == provider.strip()))
    ).scalar_one_or_none()
    if row is None:
        return False
    row.archived_at = _utcnow()
    await session.flush()
    return True


async def global_subscriptions(session: AsyncSession) -> tuple[tuple[str, Decimal], ...]:
    """Return the active monthly plans as ``(provider, usd_per_month)`` rows."""

    rows = await list_subscriptions(session)
    return tuple(
        (row.provider, _to_decimal(row.usd_per_month_micro))
        for row in rows
        if row.usd_per_month_micro > 0
    )


def subscription_to_dict(row: Subscription) -> dict[str, Any]:
    """Return a subscription as a JSON-friendly dictionary."""

    return {
        "provider": row.provider,
        "usd_per_month": round(float(_to_decimal(row.usd_per_month_micro)), 6),
        "note": row.note,
    }
