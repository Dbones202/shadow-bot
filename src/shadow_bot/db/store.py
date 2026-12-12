"""Database operations for the store, member inventories, and item effects.

Purchases lock the buyer's account, then the item row, then the inventory row.
Consumptions take the exact same lock order (account, item FOR SHARE, inventory)
so concurrent purchases, uses, and admin edits serialize without deadlocking or
consuming an effect different from the one validated.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from shadow_bot.db.economy import get_or_create_account
from shadow_bot.db.logging import record_bot_audit_event
from shadow_bot.db.models import EconomyAccount, InventoryItem, LedgerEntry, StoreItem
from shadow_bot.domain.store import (
    EffectType,
    StoreError,
    apply_purchase,
    effect_role_id,
    is_auto_use,
    require_valid_price,
    require_valid_stock,
    validate_effect,
)


async def get_item(
    session: AsyncSession, guild_id: int, name: str, *, lock: bool = False
) -> StoreItem | None:
    """Exact, case-insensitive lookup by name (no SQL LIKE wildcards)."""
    stmt = select(StoreItem).where(
        StoreItem.guild_id == guild_id, func.lower(StoreItem.name) == name.lower()
    )
    if lock:
        stmt = stmt.with_for_update()
    return (await session.execute(stmt)).scalar_one_or_none()


async def list_items(
    session: AsyncSession, guild_id: int, *, enabled_only: bool = True
) -> Sequence[StoreItem]:
    stmt = select(StoreItem).where(StoreItem.guild_id == guild_id).order_by(StoreItem.name)
    if enabled_only:
        stmt = stmt.where(StoreItem.enabled.is_(True))
    return (await session.execute(stmt)).scalars().all()


async def create_item(
    session: AsyncSession,
    guild_id: int,
    *,
    name: str,
    description: str,
    price: int,
    stock: int | None,
    created_by: int,
    effect_type: str | EffectType = EffectType.NONE,
    effect_data: dict[str, Any] | None = None,
) -> StoreItem:
    require_valid_price(price)
    require_valid_stock(stock)
    data = effect_data or {}
    kind, normalized_data = validate_effect(
        effect_type,
        role_id=effect_role_id(data),
        message=data.get("message") if isinstance(data.get("message"), str) else None,
        auto_use=is_auto_use(data),
        authorized_by_owner=bool(data.get("authorized_by_owner")),
    )
    item = StoreItem(
        guild_id=guild_id,
        name=name,
        description=description,
        price=price,
        stock=stock,
        created_by=created_by,
        effect_type=kind.value,
        effect_data=normalized_data,
    )
    session.add(item)
    return item


async def set_item_fields(
    item: StoreItem,
    *,
    price: int | None = None,
    stock_unlimited: bool | None = None,
    stock: int | None = None,
    description: str | None = None,
    enabled: bool | None = None,
    effect_type: str | EffectType | None = None,
    effect_data: dict[str, Any] | None = None,
) -> None:
    """Apply whichever fields were provided."""
    if price is not None:
        require_valid_price(price)
        item.price = price
    if description is not None:
        item.description = description
    if enabled is not None:
        item.enabled = enabled
    if stock_unlimited:
        item.stock = None
    elif stock is not None:
        require_valid_stock(stock)
        item.stock = stock
    if effect_type is not None or effect_data is not None:
        target_type = effect_type if effect_type is not None else item.effect_type
        target_data = effect_data if effect_data is not None else (item.effect_data or {})
        kind, normalized = validate_effect(
            target_type,
            role_id=effect_role_id(target_data),
            message=(
                target_data.get("message") if isinstance(target_data.get("message"), str) else None
            ),
            auto_use=is_auto_use(target_data),
            authorized_by_owner=bool(target_data.get("authorized_by_owner")),
        )
        item.effect_type = kind.value
        item.effect_data = normalized


async def get_inventory(session: AsyncSession, account_id: uuid.UUID) -> Sequence[InventoryItem]:
    return (
        (
            await session.execute(
                select(InventoryItem)
                .join(StoreItem, StoreItem.id == InventoryItem.item_id)
                .where(InventoryItem.account_id == account_id)
                .order_by(StoreItem.name)
            )
        )
        .scalars()
        .all()
    )


async def list_usable_inventory(
    session: AsyncSession, guild_id: int, user_id: int
) -> list[tuple[StoreItem, int]]:
    """Return ``(StoreItem, quantity)`` pairs the member owns that have an active effect."""
    rows = (
        await session.execute(
            select(StoreItem, InventoryItem.quantity)
            .join(InventoryItem, InventoryItem.item_id == StoreItem.id)
            .join(EconomyAccount, EconomyAccount.id == InventoryItem.account_id)
            .where(
                EconomyAccount.guild_id == guild_id,
                EconomyAccount.user_id == user_id,
                InventoryItem.quantity > 0,
                StoreItem.effect_type != EffectType.NONE.value,
            )
            .order_by(StoreItem.name)
        )
    ).all()
    return [(item, qty) for item, qty in rows]


async def purchase(
    session: AsyncSession, guild_id: int, user_id: int, item_id: uuid.UUID, quantity: int
) -> tuple[EconomyAccount, StoreItem, InventoryItem]:
    """Buy ``quantity`` of an item with strict account → item → inventory locking."""
    account = await get_or_create_account(session, guild_id, user_id, lock=True)
    item = (
        await session.execute(select(StoreItem).where(StoreItem.id == item_id).with_for_update())
    ).scalar_one_or_none()
    if item is None or item.guild_id != guild_id or not item.enabled:
        raise StoreError("That item is not available.")

    existing = (
        await session.execute(
            select(InventoryItem)
            .where(InventoryItem.account_id == account.id, InventoryItem.item_id == item.id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    owned = existing.quantity if existing else 0

    result = apply_purchase(
        cash=account.cash, price=item.price, quantity=quantity, stock=item.stock, owned=owned
    )

    account.cash = result.remaining_cash
    if item.stock is not None:
        item.stock = result.remaining_stock

    if existing is None:
        existing = InventoryItem(account_id=account.id, item_id=item.id, quantity=0)
        session.add(existing)
    existing.quantity += quantity

    session.add(
        LedgerEntry(
            correlation_id=uuid.uuid4(),
            guild_id=guild_id,
            subject_account_id=account.id,
            actor_account_id=account.id,
            category="store_purchase",
            cash_delta=-result.total_cost,
            attempted_amount=result.total_cost,
            applied_amount=result.total_cost,
            details={"item_id": str(item.id), "item_name": item.name, "quantity": quantity},
        )
    )
    await record_bot_audit_event(
        session,
        guild_id,
        event_type="store_purchase",
        actor_user_id=user_id,
        subject_user_id=user_id,
        details={
            "item_id": str(item.id),
            "item_name": item.name,
            "quantity": quantity,
            "total_cost": result.total_cost,
        },
    )
    return account, item, existing


async def consume_item(
    session: AsyncSession,
    guild_id: int,
    user_id: int,
    item_id: uuid.UUID,
    *,
    quantity: int = 1,
    expected_effect_type: str | None = None,
    expected_effect_data: dict[str, Any] | None = None,
) -> tuple[EconomyAccount, StoreItem, int, uuid.UUID]:
    """Atomically consume ``quantity`` of an owned usable item from inventory.

    Locks the account, item (FOR SHARE), and inventory row (in the same order
    as ``purchase``) so concurrent `/store use` calls cannot double-consume the
    last unit and concurrent `/store edititem` calls cannot swap the effect
    between precheck and consumption.
    """
    if quantity <= 0:
        raise StoreError("Quantity must be positive.")

    account = await get_or_create_account(session, guild_id, user_id, lock=True)
    item = (
        await session.execute(
            select(StoreItem).where(StoreItem.id == item_id).with_for_update(read=True)
        )
    ).scalar_one_or_none()
    if item is None or item.guild_id != guild_id:
        raise StoreError("That item does not exist.")
    if item.effect_type == EffectType.NONE.value:
        raise StoreError(f"**{item.name}** is a cosmetic item and has no effect to use.")
    if expected_effect_type is not None and (
        item.effect_type != expected_effect_type
        or (expected_effect_data is not None and (item.effect_data or {}) != expected_effect_data)
    ):
        raise StoreError(
            f"**{item.name}** was just updated by an administrator — please try again."
        )

    inv = (
        await session.execute(
            select(InventoryItem)
            .where(InventoryItem.account_id == account.id, InventoryItem.item_id == item.id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if inv is None or inv.quantity < quantity:
        raise StoreError(f"You don't own **{item.name}**.")

    remaining = inv.quantity - quantity
    if remaining == 0:
        await session.delete(inv)
    else:
        inv.quantity = remaining

    correlation_id = uuid.uuid4()
    session.add(
        LedgerEntry(
            correlation_id=correlation_id,
            guild_id=guild_id,
            subject_account_id=account.id,
            actor_account_id=account.id,
            category="store_use",
            cash_delta=0,
            bank_delta=0,
            attempted_amount=None,
            applied_amount=None,
            details={
                "item_id": str(item.id),
                "item_name": item.name,
                "effect_type": item.effect_type,
                "quantity": quantity,
            },
        )
    )
    await record_bot_audit_event(
        session,
        guild_id,
        event_type="store_use",
        actor_user_id=user_id,
        subject_user_id=user_id,
        details={
            "correlation_id": str(correlation_id),
            "item_id": str(item.id),
            "item_name": item.name,
            "effect_type": item.effect_type,
            "quantity": quantity,
        },
    )
    return account, item, remaining, correlation_id


async def refund_consumed_item(
    session: AsyncSession,
    guild_id: int,
    user_id: int,
    item_id: uuid.UUID,
    *,
    quantity: int = 1,
    item_name: str = "item",
    effect_type: str | None = None,
    reason: str | None = None,
    correlation_id: uuid.UUID | None = None,
) -> None:
    """Restore ``quantity`` to inventory and record a correlated refund ledger entry
    and ``store_use_refunded`` audit event when a Discord side-effect fails after consumption."""
    account = await get_or_create_account(session, guild_id, user_id, lock=True)
    stmt = (
        pg_insert(InventoryItem)
        .values(account_id=account.id, item_id=item_id, quantity=quantity)
        .on_conflict_do_update(
            index_elements=["account_id", "item_id"],
            set_={"quantity": InventoryItem.quantity + quantity},
        )
    )
    await session.execute(stmt)
    corr_id = correlation_id or uuid.uuid4()
    session.add(
        LedgerEntry(
            correlation_id=corr_id,
            guild_id=guild_id,
            subject_account_id=account.id,
            actor_account_id=account.id,
            category="store_use_refund",
            cash_delta=0,
            bank_delta=0,
            attempted_amount=None,
            applied_amount=None,
            details={"item_id": str(item_id), "item_name": item_name, "quantity": quantity},
        )
    )
    audit_details: dict[str, Any] = {
        "correlation_id": str(corr_id),
        "item_id": str(item_id),
        "item_name": item_name,
        "quantity": quantity,
    }
    if effect_type is not None:
        audit_details["effect_type"] = effect_type
    if reason is not None:
        audit_details["reason"] = reason
    await record_bot_audit_event(
        session,
        guild_id,
        event_type="store_use_refunded",
        actor_user_id=user_id,
        subject_user_id=user_id,
        succeeded=False,
        details=audit_details,
    )
