"""Database operations for `/roulette` — atomic row-locked wagers & ledger writes."""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from shadow_bot.db.economy import get_or_create_account
from shadow_bot.db.models import EconomyAccount, LedgerEntry
from shadow_bot.domain.amounts import parse_amount
from shadow_bot.domain.banking import spendable
from shadow_bot.domain.roulette import RouletteBet, SpinResult, resolve_spin


async def spin_roulette(
    session: AsyncSession,
    guild_id: int,
    user_id: int,
    *,
    raw_amount: str,
    bet: RouletteBet,
    roll: int,
) -> tuple[EconomyAccount, SpinResult]:
    """Lock the player's account, parse the wager against locked cash, resolve the spin,
    update cash, and append a ``roulette_win`` or ``roulette_loss`` ledger entry.

    Parsing ``raw_amount`` inside the lock ensures ``all`` and ``half`` always
    reflect the serialized balance when two spins run concurrently.
    """
    account = await get_or_create_account(session, guild_id, user_id, lock=True)
    wager = parse_amount(raw_amount, available=spendable(account.cash), what="bet")
    result = resolve_spin(cash=account.cash, wager=wager, bet=bet, roll=roll)
    account.cash = result.new_cash

    session.add(
        LedgerEntry(
            correlation_id=uuid.uuid4(),
            guild_id=guild_id,
            subject_account_id=account.id,
            actor_account_id=account.id,
            category="roulette_win" if result.won else "roulette_loss",
            cash_delta=result.net_delta,
            bank_delta=0,
            attempted_amount=result.wager,
            applied_amount=abs(result.net_delta),
            details={
                "bet": result.bet.label,
                "bet_kind": result.bet.kind.value,
                "wager": result.wager,
                "pocket": result.pocket,
                "color": result.color.value,
                "multiplier": result.bet.payout_multiplier,
            },
        )
    )
    return account, result
