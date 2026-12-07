"""Database operations for delegated role capabilities and daily usage tracking."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from shadow_bot.db.economy import _audit, find_account, get_or_create_account
from shadow_bot.db.models import CapabilityUsage, EconomyRolePermission
from shadow_bot.domain.permissions import (
    DENIED_GRANT,
    Capability,
    CapabilityGrant,
    EffectiveGrant,
    LimitCheckResult,
    check_limit,
    combine_grants,
    validate_limits,
)


async def grant_capability(
    session: AsyncSession,
    guild_id: int,
    *,
    role_id: int,
    capability: Capability,
    per_action_limit: int | None = None,
    daily_limit: int | None = None,
    actor_id: int,
    authority: str,
) -> EconomyRolePermission:
    """Grant or update a role's capability and audit the change."""
    validate_limits(per_action_limit, daily_limit)
    now = datetime.now(UTC)

    stmt = (
        pg_insert(EconomyRolePermission)
        .values(
            guild_id=guild_id,
            role_id=role_id,
            capability=capability.value,
            per_action_limit=per_action_limit,
            daily_limit=daily_limit,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_update(
            index_elements=["guild_id", "role_id", "capability"],
            set_={
                "per_action_limit": per_action_limit,
                "daily_limit": daily_limit,
                "updated_at": now,
            },
        )
    )
    await session.execute(stmt)
    row = await session.get(
        EconomyRolePermission,
        (guild_id, role_id, capability.value),
        populate_existing=True,
    )
    assert row is not None

    actor = await find_account(session, guild_id, actor_id)
    session.add(
        _audit(
            guild_id=guild_id,
            event_type="permission_granted",
            succeeded=True,
            subject=None,
            actor=actor,
            details={
                "role_id": str(role_id),
                "capability": capability.value,
                "per_action_limit": per_action_limit,
                "daily_limit": daily_limit,
                "actor_user_id": str(actor_id),
                "authority": authority,
            },
        )
    )
    return row


async def revoke_capability(
    session: AsyncSession,
    guild_id: int,
    *,
    role_id: int,
    capability: Capability,
    actor_id: int,
    authority: str,
) -> bool:
    """Revoke one capability from a role, auditing the revocation if present."""
    result = await session.execute(
        delete(EconomyRolePermission).where(
            EconomyRolePermission.guild_id == guild_id,
            EconomyRolePermission.role_id == role_id,
            EconomyRolePermission.capability == capability.value,
        )
    )
    removed = bool(result.rowcount)
    if removed:
        actor = await find_account(session, guild_id, actor_id)
        session.add(
            _audit(
                guild_id=guild_id,
                event_type="permission_revoked",
                succeeded=True,
                subject=None,
                actor=actor,
                details={
                    "role_id": str(role_id),
                    "capability": capability.value,
                    "actor_user_id": str(actor_id),
                    "authority": authority,
                },
            )
        )
    return removed


async def list_grants(
    session: AsyncSession,
    guild_id: int,
    *,
    role_id: int | None = None,
    capability: Capability | None = None,
) -> list[EconomyRolePermission]:
    filters = [EconomyRolePermission.guild_id == guild_id]
    if role_id is not None:
        filters.append(EconomyRolePermission.role_id == role_id)
    if capability is not None:
        filters.append(EconomyRolePermission.capability == capability.value)
    stmt = (
        select(EconomyRolePermission)
        .where(*filters)
        .order_by(EconomyRolePermission.role_id, EconomyRolePermission.capability)
    )
    return list((await session.execute(stmt)).scalars().all())


async def effective_grant_for_roles(
    session: AsyncSession,
    guild_id: int,
    role_ids: Sequence[int],
    capability: Capability,
) -> EffectiveGrant:
    """Compute the combined effective grant for one capability across a member's roles."""
    ids = list(set(role_ids))
    if not ids:
        return DENIED_GRANT
    rows = (
        (
            await session.execute(
                select(EconomyRolePermission).where(
                    EconomyRolePermission.guild_id == guild_id,
                    EconomyRolePermission.role_id.in_(ids),
                    EconomyRolePermission.capability == capability.value,
                )
            )
        )
        .scalars()
        .all()
    )
    return combine_grants(
        [
            CapabilityGrant(
                per_action_limit=row.per_action_limit,
                daily_limit=row.daily_limit,
            )
            for row in rows
        ]
    )


async def effective_grants_for_roles(
    session: AsyncSession,
    guild_id: int,
    role_ids: Sequence[int],
) -> dict[Capability, EffectiveGrant]:
    """Compute effective grants for every capability held by ``role_ids``."""
    ids = list(set(role_ids))
    if not ids:
        return {}
    rows = (
        (
            await session.execute(
                select(EconomyRolePermission).where(
                    EconomyRolePermission.guild_id == guild_id,
                    EconomyRolePermission.role_id.in_(ids),
                )
            )
        )
        .scalars()
        .all()
    )
    grouped: dict[Capability, list[CapabilityGrant]] = {}
    for row in rows:
        try:
            cap = Capability(row.capability)
        except ValueError:
            continue
        grouped.setdefault(cap, []).append(
            CapabilityGrant(per_action_limit=row.per_action_limit, daily_limit=row.daily_limit)
        )
    return {cap: combine_grants(grants) for cap, grants in grouped.items()}


async def get_daily_usage(
    session: AsyncSession,
    account_id: uuid.UUID,
    capability: Capability,
    usage_date: date,
) -> int:
    row = await session.get(CapabilityUsage, (account_id, capability.value, usage_date))
    return row.amount_used if row is not None else 0


async def consume_capability_usage(
    session: AsyncSession,
    guild_id: int,
    *,
    user_id: int,
    capability: Capability,
    amount: int,
    grant: EffectiveGrant,
    usage_date: date,
) -> LimitCheckResult:
    """Atomically verify and record daily usage for a delegated capability.

    Locks the ``capability_usage`` row with ``FOR UPDATE`` so two concurrent
    commands from the same delegated staff member cannot both pass a daily cap
    and together exceed it.
    """
    if not grant.allowed:
        return check_limit(grant, amount=amount, used_today=0)

    # Fast-path per-action check before creating/locking a usage row.
    if grant.per_action_limit is not None and amount > grant.per_action_limit:
        account = await find_account(session, guild_id, user_id)
        used = (
            await get_daily_usage(session, account.id, capability, usage_date)
            if account is not None
            else 0
        )
        return check_limit(grant, amount=amount, used_today=used)

    # Unlimited on both axes — still track nothing needed, allowed immediately.
    if grant.daily_limit is None:
        return check_limit(grant, amount=amount, used_today=0)

    account = await get_or_create_account(session, guild_id, user_id)
    await session.execute(
        pg_insert(CapabilityUsage)
        .values(
            account_id=account.id,
            capability=capability.value,
            usage_date=usage_date,
            amount_used=0,
        )
        .on_conflict_do_nothing(index_elements=["account_id", "capability", "usage_date"])
    )
    usage = (
        await session.execute(
            select(CapabilityUsage)
            .where(
                CapabilityUsage.account_id == account.id,
                CapabilityUsage.capability == capability.value,
                CapabilityUsage.usage_date == usage_date,
            )
            .with_for_update()
        )
    ).scalar_one()

    result = check_limit(grant, amount=amount, used_today=usage.amount_used)
    if result.allowed:
        usage.amount_used += amount
    return result


async def record_denied_audit(
    session: AsyncSession,
    guild_id: int,
    *,
    event_type: str,
    actor_id: int,
    target_id: int | None,
    capability: Capability,
    amount: int,
    reason: str,
    authority: str,
    extra: dict[str, object] | None = None,
) -> None:
    """Write a failed AuditEvent for a rejected over-limit attempt (ECONOMY_SPEC.md)."""
    actor = await find_account(session, guild_id, actor_id)
    subject = await find_account(session, guild_id, target_id) if target_id is not None else None
    details: dict[str, object] = {
        "amount": amount,
        "capability": capability.value,
        "reason": reason,
        "actor_user_id": str(actor_id),
        "authority": authority,
    }
    if extra:
        details.update(extra)
    session.add(
        _audit(
            guild_id=guild_id,
            event_type=event_type,
            succeeded=False,
            subject=subject,
            actor=actor,
            details=details,
        )
    )
