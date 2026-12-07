"""Pure store/inventory arithmetic and item effect rules — no database or Discord.

Mirrors domain.banking's split: the rules that decide whether a purchase or
item effect is valid live here and are unit tested directly; db/store.py does
the actual row locking and writes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from shadow_bot.domain.amounts import MAX_AMOUNT

MAX_ANNOUNCE_LENGTH = 400
MAX_RENDERED_ANNOUNCE_LENGTH = 1500
ANNOUNCE_PLACEHOLDERS: frozenset[str] = frozenset({"user", "name", "item"})
_PLACEHOLDER_RE = re.compile(r"\{([^{}]+)\}")


class StoreError(ValueError):
    """Raised when a store operation would break a rule. Safe to show a member."""


class EffectType(StrEnum):
    NONE = "none"
    GRANT_ROLE = "grant_role"
    REMOVE_ROLE = "remove_role"
    ANNOUNCE = "announce"


EFFECT_LABELS: dict[EffectType, str] = {
    EffectType.NONE: "Cosmetic (no effect)",
    EffectType.GRANT_ROLE: "Grant role",
    EffectType.REMOVE_ROLE: "Remove role",
    EffectType.ANNOUNCE: "Channel announcement",
}


@dataclass(frozen=True, slots=True)
class Purchase:
    total_cost: int
    remaining_cash: int
    remaining_stock: int | None


def require_valid_price(price: int) -> None:
    if price < 0:
        raise StoreError("Price cannot be negative.")


def require_valid_stock(stock: int | None) -> None:
    if stock is not None and stock < 0:
        raise StoreError("Stock cannot be negative.")


def parse_effect_type(raw: str | EffectType) -> EffectType:
    if isinstance(raw, EffectType):
        return raw
    try:
        return EffectType(raw)
    except ValueError as exc:
        raise StoreError(f"Unknown item effect type: {raw!r}.") from exc


def validate_effect(
    effect_type: str | EffectType,
    *,
    role_id: int | None = None,
    message: str | None = None,
    auto_use: bool = False,
    authorized_by_owner: bool = False,
) -> tuple[EffectType, dict[str, Any]]:
    """Validate and normalize an item's effect configuration."""
    kind = parse_effect_type(effect_type)

    if kind is EffectType.NONE:
        if role_id is not None or (message is not None and message.strip()):
            raise StoreError("Cosmetic (`none`) items cannot carry a role or announcement message.")
        if auto_use:
            raise StoreError("`auto_use` only applies to items with an effect.")
        return kind, {}

    if kind in {EffectType.GRANT_ROLE, EffectType.REMOVE_ROLE}:
        if role_id is None or role_id <= 0:
            raise StoreError(f"`{EFFECT_LABELS[kind]}` items require a target role.")
        if message is not None and message.strip():
            raise StoreError(f"`{EFFECT_LABELS[kind]}` items do not use an announcement message.")
        data: dict[str, Any] = {"role_id": str(role_id), "auto_use": bool(auto_use)}
        if authorized_by_owner:
            data["authorized_by_owner"] = True
        return kind, data

    # EffectType.ANNOUNCE
    if role_id is not None:
        raise StoreError("Announcement items do not use a target role.")
    cleaned = (message or "").strip()
    if not cleaned:
        raise StoreError("Announcement items require a non-empty message.")
    if len(cleaned) > MAX_ANNOUNCE_LENGTH:
        raise StoreError(f"Announcement message must be {MAX_ANNOUNCE_LENGTH} characters or fewer.")
    stripped = _PLACEHOLDER_RE.sub("", cleaned)
    if "{" in stripped or "}" in stripped:
        raise StoreError("Announcement message has unbalanced `{` or `}` braces.")
    unknown = sorted(
        {m.group(1) for m in _PLACEHOLDER_RE.finditer(cleaned)} - ANNOUNCE_PLACEHOLDERS
    )
    if unknown:
        allowed = ", ".join(f"`{{{p}}}`" for p in sorted(ANNOUNCE_PLACEHOLDERS))
        bad = ", ".join(f"`{{{u}}}`" for u in unknown)
        raise StoreError(f"Unknown placeholder(s): {bad}. Allowed: {allowed}.")
    worst_case = _substitute_placeholders(
        cleaned,
        user_mention="<@12345678901234567890>",
        display_name="X" * 32,
        item_name="Y" * 100,
    )
    if len(worst_case) > MAX_RENDERED_ANNOUNCE_LENGTH:
        raise StoreError(
            "Announcement message repeats placeholders too many times and could exceed "
            f"{MAX_RENDERED_ANNOUNCE_LENGTH:,} characters when rendered."
        )
    return kind, {"message": cleaned, "auto_use": bool(auto_use)}


def effect_role_id(effect_data: dict[str, Any] | None) -> int | None:
    if not effect_data:
        return None
    raw = effect_data.get("role_id")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        parsed = int(raw)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def is_auto_use(effect_data: dict[str, Any] | None) -> bool:
    return bool(effect_data and effect_data.get("auto_use"))


def describe_effect(effect_type: str, effect_data: dict[str, Any] | None) -> str | None:
    """Return a concise Markdown description of an item's effect, or ``None`` if cosmetic."""
    try:
        kind = EffectType(effect_type)
    except ValueError:
        return None
    if kind is EffectType.NONE:
        return None

    data = effect_data or {}
    trigger = "auto-applies on buy" if is_auto_use(data) else "use with `/store use`"
    if kind is EffectType.GRANT_ROLE:
        rid = effect_role_id(data)
        role_text = f"<@&{rid}>" if rid else "a role"
        return f"Effect: Grants {role_text} ({trigger})"
    if kind is EffectType.REMOVE_ROLE:
        rid = effect_role_id(data)
        role_text = f"<@&{rid}>" if rid else "a role"
        return f"Effect: Removes {role_text} ({trigger})"
    if kind is EffectType.ANNOUNCE:
        return f"Effect: Channel announcement ({trigger})"
    return None


def _substitute_placeholders(
    template: str, *, user_mention: str, display_name: str, item_name: str
) -> str:
    values = {"user": user_mention, "name": display_name, "item": item_name}
    return _PLACEHOLDER_RE.sub(lambda m: values.get(m.group(1), m.group(0)), template)


def render_announce_message(
    template: str, *, user_mention: str, display_name: str, item_name: str
) -> str:
    """Render an announcement template safely without ``str.format`` attribute access."""
    rendered = _substitute_placeholders(
        template, user_mention=user_mention, display_name=display_name, item_name=item_name
    )
    if len(rendered) > MAX_RENDERED_ANNOUNCE_LENGTH:
        return rendered[: MAX_RENDERED_ANNOUNCE_LENGTH - 3] + "..."
    return rendered


def apply_purchase(
    *, cash: int, price: int, quantity: int, stock: int | None, owned: int
) -> Purchase:
    """Check and price one purchase."""
    if quantity <= 0:
        raise StoreError("Enter a quantity greater than zero.")
    if price > 0 and quantity > MAX_AMOUNT // price:
        raise StoreError("That quantity would overflow — try a smaller amount.")

    total_cost = price * quantity
    available = max(0, cash)
    if total_cost > available:
        raise StoreError(f"That costs {total_cost:,} but you only have {available:,}.")

    if stock is not None:
        if stock <= 0:
            raise StoreError("That item is out of stock.")
        if quantity > stock:
            raise StoreError(f"Only {stock:,} left in stock — you asked for {quantity:,}.")

    remaining_stock = None if stock is None else stock - quantity
    return Purchase(
        total_cost=total_cost, remaining_cash=cash - total_cost, remaining_stock=remaining_stock
    )
