"""Pure formatting and pagination logic for `/history` and `/economy audit`.

Everything here is free of Discord and SQLAlchemy imports so every category,
departed-member edge case, partial fine, and pagination boundary can be tested
directly.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from shadow_bot.domain.amounts import CurrencyStyle, format_money
from shadow_bot.domain.durations import relative_timestamp

PAGE_SIZE = 10

CATEGORY_FILTERS: dict[str, tuple[str, ...]] = {
    "banking": ("deposit", "withdraw", "pay_sent", "pay_received"),
    "income": ("role_income", "interest"),
    "activities": (
        "work_success",
        "work_fine",
        "crime_success",
        "crime_fine",
        "slut_success",
        "slut_fine",
        "steal_success",
        "steal_loss",
        "steal_fine",
    ),
    "games": ("game_entry", "game_refund", "game_prize", "roulette_win", "roulette_loss"),
    "store": ("store_purchase", "store_use", "store_use_refund"),
    "admin": ("admin_grant", "admin_remove", "admin_reset"),
}

AUDIT_EVENT_TYPES: tuple[str, ...] = (
    "currency_created",
    "currency_removed",
    "account_reset",
    "permission_granted",
    "permission_revoked",
    "interest_paid",
    "game_complete",
    "game_cancelled",
)


@dataclass(frozen=True, slots=True)
class LedgerRow:
    """One ledger entry projected for display, with resolved user IDs."""

    category: str
    cash_delta: int
    bank_delta: int
    attempted_amount: int | None
    applied_amount: int | None
    details: dict[str, Any]
    created_at: datetime
    counterparty_user_id: int | None = None
    actor_user_id: int | None = None


@dataclass(frozen=True, slots=True)
class AuditRow:
    """One audit event projected for display, with resolved user IDs."""

    event_type: str
    succeeded: bool
    details: dict[str, Any]
    created_at: datetime
    actor_user_id: int | None = None
    subject_user_id: int | None = None


@dataclass(frozen=True, slots=True)
class PageWindow:
    """Validated pagination bounds for a query result."""

    page: int
    total_pages: int
    total_items: int
    offset: int
    limit: int

    @property
    def has_prev(self) -> bool:
        return self.page > 1

    @property
    def has_next(self) -> bool:
        return self.page < self.total_pages


def categories_for_filter(filter_name: str | None) -> tuple[str, ...] | None:
    """Resolve a user-facing filter group into ledger category names.

    ``None`` and ``"all"`` mean no filter.
    """
    if filter_name is None or filter_name == "all":
        return None
    if filter_name not in CATEGORY_FILTERS:
        raise ValueError(f"Unknown history filter: {filter_name!r}")
    return CATEGORY_FILTERS[filter_name]


def compute_page(page: int, total_items: int, *, page_size: int = PAGE_SIZE) -> PageWindow:
    """Clamp a 1-based page number to the valid range for ``total_items``."""
    if page_size <= 0:
        raise ValueError("page_size must be positive")
    total_items = max(0, total_items)
    total_pages = max(1, math.ceil(total_items / page_size)) if total_items else 1
    clamped = max(1, min(page, total_pages))
    return PageWindow(
        page=clamped,
        total_pages=total_pages,
        total_items=total_items,
        offset=(clamped - 1) * page_size,
        limit=page_size,
    )


def format_signed_money(delta: int, style: CurrencyStyle) -> str:
    """Format a balance change with an explicit ``+`` or ``-`` sign."""
    if delta > 0:
        return f"+{format_money(delta, style)}"
    if delta < 0:
        return f"-{format_money(abs(delta), style)}"
    return format_money(0, style)


def _mention_or_departed(user_id: int | None) -> str:
    return f"<@{user_id}>" if user_id is not None else "departed member"


def _int_detail(details: dict[str, Any], key: str) -> int | None:
    raw = details.get(key)
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _wallet_label(cash_delta: int, bank_delta: int) -> str:
    if cash_delta and bank_delta:
        return "cash & bank"
    if bank_delta:
        return "bank"
    return "cash"


def _format_fine_breakdown(row: LedgerRow, style: CurrencyStyle) -> str:
    net = row.cash_delta + row.bank_delta
    parts = [format_signed_money(net, style)]
    if row.cash_delta and row.bank_delta:
        parts.append(f"(cash {row.cash_delta:+,}, bank {row.bank_delta:+,})")
    uncollected = _int_detail(row.details, "uncollected")
    if uncollected and uncollected > 0:
        parts.append(f"({format_money(uncollected, style)} uncollected)")
    return " ".join(parts)


def format_ledger_line(row: LedgerRow, style: CurrencyStyle) -> str:
    """Render one ledger entry as a concise Markdown line for an embed."""
    when = relative_timestamp(row.created_at)
    cat = row.category

    if cat == "deposit":
        amount = row.applied_amount if row.applied_amount is not None else abs(row.cash_delta)
        body = f"**Deposit** · moved {format_money(amount, style)} to bank"
    elif cat == "withdraw":
        amount = row.applied_amount if row.applied_amount is not None else abs(row.bank_delta)
        body = f"**Withdraw** · moved {format_money(amount, style)} to cash"
    elif cat == "pay_sent":
        who = _mention_or_departed(row.counterparty_user_id)
        body = f"**Paid** {who} · {format_signed_money(row.cash_delta, style)}"
    elif cat == "pay_received":
        who = _mention_or_departed(row.counterparty_user_id)
        body = f"**Received** from {who} · {format_signed_money(row.cash_delta, style)}"
    elif cat == "admin_grant":
        wallet = _wallet_label(row.cash_delta, row.bank_delta)
        net = row.cash_delta + row.bank_delta
        body = f"**Admin grant** ({wallet}) · {format_signed_money(net, style)}"
    elif cat == "admin_remove":
        wallet = _wallet_label(row.cash_delta, row.bank_delta)
        net = row.cash_delta + row.bank_delta
        body = f"**Admin removal** ({wallet}) · {format_signed_money(net, style)}"
    elif cat == "admin_reset":
        body = f"**Account reset** · cash {row.cash_delta:+,}, bank {row.bank_delta:+,}"
    elif cat == "role_income":
        role_id = row.details.get("role_id")
        role_text = f" (<@&{role_id}>)" if role_id else ""
        body = f"**Role income**{role_text} · {format_signed_money(row.cash_delta, style)}"
    elif cat == "steal_success":
        who = _mention_or_departed(row.counterparty_user_id)
        body = f"**Stole** from {who} · {format_signed_money(row.cash_delta, style)}"
    elif cat == "steal_loss":
        who = _mention_or_departed(row.counterparty_user_id)
        body = f"**Stolen** by {who} · {format_signed_money(row.cash_delta, style)}"
    elif cat.endswith("_success"):
        activity = cat.removesuffix("_success").replace("_", " ").title()
        body = f"**{activity}** · {format_signed_money(row.cash_delta, style)}"
    elif cat.endswith("_fine"):
        activity = cat.removesuffix("_fine").replace("_", " ").title()
        body = f"**{activity} fine** · {_format_fine_breakdown(row, style)}"
    elif cat == "game_entry":
        body = f"**Game entry** · {format_signed_money(row.cash_delta, style)}"
    elif cat == "game_refund":
        body = f"**Game refund** · {format_signed_money(row.cash_delta, style)}"
    elif cat == "game_prize":
        place = row.details.get("place")
        place_text = f" (#{place})" if place else ""
        body = f"**Game prize**{place_text} · {format_signed_money(row.cash_delta, style)}"
    elif cat == "roulette_win":
        bet_label = str(row.details.get("bet") or "bet")
        pocket = row.details.get("pocket")
        pocket_text = f" → {pocket}" if pocket is not None else ""
        body = (
            f"**Roulette win** ({bet_label}{pocket_text}) · "
            f"{format_signed_money(row.cash_delta, style)}"
        )
    elif cat == "roulette_loss":
        bet_label = str(row.details.get("bet") or "bet")
        pocket = row.details.get("pocket")
        pocket_text = f" → {pocket}" if pocket is not None else ""
        body = (
            f"**Roulette loss** ({bet_label}{pocket_text}) · "
            f"{format_signed_money(row.cash_delta, style)}"
        )
    elif cat == "store_purchase":
        item_name = str(row.details.get("item_name") or "item")
        qty = _int_detail(row.details, "quantity") or 1
        item_desc = f"{qty}× {item_name}" if qty > 1 else item_name
        body = f"**Store** · {item_desc} · {format_signed_money(row.cash_delta, style)}"
    elif cat == "store_use":
        item_name = str(row.details.get("item_name") or "item")
        body = f"**Used item** · {item_name}"
    elif cat == "store_use_refund":
        item_name = str(row.details.get("item_name") or "item")
        body = f"**Item use refunded** · {item_name}"
    elif cat == "interest":
        net = row.bank_delta or row.cash_delta
        body = f"**Bank interest** · {format_signed_money(net, style)}"
    else:
        label = cat.replace("_", " ").title()
        net = row.cash_delta + row.bank_delta
        body = f"**{label}** · {format_signed_money(net, style)}"

    return f"{when} — {body}"


def _audit_actor(row: AuditRow) -> str:
    if row.actor_user_id is not None:
        return f"<@{row.actor_user_id}>"
    fallback = _int_detail(row.details, "actor_user_id")
    if fallback is not None:
        return f"<@{fallback}>"
    return "System"


def format_audit_line(row: AuditRow, style: CurrencyStyle) -> str:
    """Render one audit event as a concise Markdown line for an embed."""
    when = relative_timestamp(row.created_at)
    actor = _audit_actor(row)
    authority = row.details.get("authority")
    auth_note = f", {authority}" if authority else ""

    if row.event_type == "currency_created":
        amount = _int_detail(row.details, "amount") or 0
        if not row.succeeded:
            reason = str(row.details.get("reason") or "denied")
            body = (
                f"**Currency create denied** · {actor} · {format_money(amount, style)} ({reason})"
            )
        elif row.details.get("reason") == "hungrygames_seed":
            body = (
                f"**Game seed** · {actor} seeded "
                f"{format_money(amount, style)}{f' ({authority})' if authority else ''}"
            )
        else:
            subject = _mention_or_departed(row.subject_user_id)
            dest = str(row.details.get("destination") or "cash")
            body = (
                f"**Currency created** · {actor} → {subject} · "
                f"+{format_money(amount, style)} ({dest}{auth_note})"
            )
    elif row.event_type == "currency_removed":
        if not row.succeeded:
            amount = _int_detail(row.details, "amount") or 0
            reason = str(row.details.get("reason") or "denied")
            body = (
                f"**Currency remove denied** · {actor} · {format_money(amount, style)} ({reason})"
            )
        else:
            subject = _mention_or_departed(row.subject_user_id)
            removed = _int_detail(row.details, "removed") or 0
            uncollected = _int_detail(row.details, "uncollected") or 0
            source = str(row.details.get("source") or "cash")
            shortfall = (
                f" ({format_money(uncollected, style)} uncollected)" if uncollected > 0 else ""
            )
            body = (
                f"**Currency removed** · {actor} → {subject} · "
                f"-{format_money(removed, style)} ({source}{auth_note}){shortfall}"
            )
    elif row.event_type == "account_reset":
        subject = _mention_or_departed(row.subject_user_id)
        prev_cash = _int_detail(row.details, "previous_cash") or 0
        prev_bank = _int_detail(row.details, "previous_bank") or 0
        body = (
            f"**Account reset** · {actor} → {subject} · "
            f"was cash {prev_cash:,}, bank {prev_bank:,}{auth_note}"
        )
    elif row.event_type == "permission_granted":
        role_id = row.details.get("role_id")
        cap = str(row.details.get("capability") or "")
        role_text = f"<@&{role_id}>" if role_id else "role"
        denied = " (denied)" if not row.succeeded else ""
        body = f"**Permission granted**{denied} · {actor} → {role_text} · `{cap}`"
    elif row.event_type == "permission_revoked":
        role_id = row.details.get("role_id")
        cap = str(row.details.get("capability") or "")
        role_text = f"<@&{role_id}>" if role_id else "role"
        denied = " (denied)" if not row.succeeded else ""
        body = f"**Permission revoked**{denied} · {actor} → {role_text} · `{cap}`"
    elif row.event_type == "interest_paid":
        accounts = _int_detail(row.details, "accounts_paid") or 0
        total = _int_detail(row.details, "total_paid") or 0
        body = f"**Bank interest paid** · {accounts:,} account(s) · +{format_money(total, style)}"
    elif row.event_type == "game_complete":
        num = row.details.get("game_number")
        pot = _int_detail(row.details, "pot")
        title = f"**Game #{num} complete**" if num is not None else "**Game complete**"
        pot_text = f" · pot {format_money(pot, style)}" if pot is not None else ""
        body = f"{title}{pot_text}"
    elif row.event_type == "game_cancelled":
        reason = str(row.details.get("reason") or "cancelled")
        refunded = _int_detail(row.details, "refunded")
        ref_text = f", {refunded} refunded" if refunded is not None else ""
        body = f"**Game cancelled** ({reason}{ref_text})"
    elif row.event_type == "logging_config_changed":
        setting = str(row.details.get("setting") or "config")
        old_val = row.details.get("old")
        new_val = row.details.get("new")
        change = f" · `{setting}`: `{old_val}` → `{new_val}`"
        body = f"**Logging config changed** · {actor}{change}"
    elif row.event_type == "media_requested":
        media_type = str(row.details.get("media_type") or "media")
        title = str(row.details.get("title") or "unknown title")
        year = row.details.get("year")
        year_note = f" ({year})" if year else ""
        body = f"**Media requested** ({media_type}) · {actor} · **{title}**{year_note}"
    elif row.event_type == "media_issue_reported":
        title = str(row.details.get("title") or "unknown title")
        issue = str(row.details.get("issue") or "")
        issue_note = f" · {issue[:120]}" if issue else ""
        body = f"**Media issue reported** · {actor} · **{title}**{issue_note}"
    elif row.event_type == "store_purchase":
        item_name = str(row.details.get("item_name") or "item")
        qty = _int_detail(row.details, "quantity") or 1
        cost = _int_detail(row.details, "total_cost")
        item_desc = f"{qty}× {item_name}" if qty > 1 else item_name
        cost_text = f" · {format_money(cost, style)}" if cost is not None else ""
        body = f"**Store purchase** · {actor} · {item_desc}{cost_text}"
    elif row.event_type == "store_use":
        item_name = str(row.details.get("item_name") or "item")
        qty = _int_detail(row.details, "quantity") or 1
        item_desc = f"{qty}× {item_name}" if qty > 1 else item_name
        body = f"**Store item used** · {actor} · {item_desc}"
    elif row.event_type == "store_use_refunded":
        item_name = str(row.details.get("item_name") or "item")
        qty = _int_detail(row.details, "quantity") or 1
        item_desc = f"{qty}× {item_name}" if qty > 1 else item_name
        reason = str(row.details.get("reason") or "")
        reason_note = f" ({reason[:120]})" if reason else ""
        body = f"**Store item refunded** · {actor} · {item_desc}{reason_note}"
    elif row.event_type == "ticket_opened":
        ticket_name = str(row.details.get("ticket_name") or "ticket")
        channel_id = row.details.get("channel_id")
        ch_note = f" (<#{channel_id}>)" if channel_id else ""
        body = f"**Ticket opened** · {actor} · `{ticket_name}`{ch_note}"
    elif row.event_type in {"ticket_closed", "ticket_auto_closed"}:
        label = "Ticket auto-closed" if row.event_type == "ticket_auto_closed" else "Ticket closed"
        ticket_name = str(row.details.get("ticket_name") or "ticket")
        reason = str(row.details.get("reason") or "")
        reason_note = f" · {reason[:120]}" if reason else ""
        transcript_url = row.details.get("transcript_url")
        if transcript_url:
            tr_note = f" · [transcript]({transcript_url})"
        elif row.details.get("no_transcript"):
            tr_note = " · no transcript"
        else:
            tr_note = ""
        body = f"**{label}** · {actor} · `{ticket_name}`{reason_note}{tr_note}"
    elif row.event_type == "ticket_member_added":
        ticket_name = str(row.details.get("ticket_name") or "ticket")
        subject = _mention_or_departed(row.subject_user_id)
        body = f"**Ticket member added** · {actor} added {subject} to `{ticket_name}`"
    elif row.event_type == "ticket_member_removed":
        ticket_name = str(row.details.get("ticket_name") or "ticket")
        subject = _mention_or_departed(row.subject_user_id)
        body = f"**Ticket member removed** · {actor} removed {subject} from `{ticket_name}`"
    elif row.event_type == "ticket_config_changed":
        setting = str(row.details.get("setting") or "config")
        old_val = row.details.get("old")
        new_val = row.details.get("new")
        change = f" · `{setting}`: `{old_val}` → `{new_val}`"
        body = f"**Ticket config changed** · {actor}{change}"
    else:
        label = row.event_type.replace("_", " ").title()
        status = "ok" if row.succeeded else "denied"
        subject_text = f" → <@{row.subject_user_id}>" if row.subject_user_id is not None else ""
        body = f"**{label}** ({status}) · {actor}{subject_text}"

    return f"{when} — {body}"
