"""Unit tests for store arithmetic, item effect validation, and StoreCog guards."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from shadow_bot.cogs.store import StoreCog
from shadow_bot.domain.amounts import CurrencyStyle
from shadow_bot.domain.authority import Authority
from shadow_bot.domain.history import LedgerRow, format_ledger_line
from shadow_bot.domain.store import (
    EffectType,
    StoreError,
    apply_purchase,
    describe_effect,
    render_announce_message,
    require_valid_price,
    require_valid_stock,
    validate_effect,
)

# --- Pure purchase arithmetic ------------------------------------------------


def test_apply_purchase_deducts_cash_and_stock() -> None:
    result = apply_purchase(cash=1_000, price=100, quantity=3, stock=10, owned=0)
    assert result.total_cost == 300
    assert result.remaining_cash == 700
    assert result.remaining_stock == 7


def test_apply_purchase_unlimited_stock_stays_none() -> None:
    result = apply_purchase(cash=1_000, price=100, quantity=3, stock=None, owned=0)
    assert result.remaining_stock is None


def test_apply_purchase_free_item_costs_nothing() -> None:
    result = apply_purchase(cash=0, price=0, quantity=5, stock=None, owned=0)
    assert result.total_cost == 0
    assert result.remaining_cash == 0


def test_apply_purchase_rejects_zero_or_negative_quantity() -> None:
    with pytest.raises(StoreError):
        apply_purchase(cash=1_000, price=10, quantity=0, stock=None, owned=0)
    with pytest.raises(StoreError):
        apply_purchase(cash=1_000, price=10, quantity=-1, stock=None, owned=0)


def test_apply_purchase_rejects_insufficient_cash() -> None:
    with pytest.raises(StoreError):
        apply_purchase(cash=50, price=100, quantity=1, stock=None, owned=0)


def test_apply_purchase_negative_cash_treated_as_nothing_available() -> None:
    with pytest.raises(StoreError):
        apply_purchase(cash=-500, price=1, quantity=1, stock=None, owned=0)


def test_apply_purchase_rejects_more_than_stock() -> None:
    with pytest.raises(StoreError):
        apply_purchase(cash=1_000, price=10, quantity=5, stock=3, owned=0)


def test_apply_purchase_out_of_stock_has_its_own_message() -> None:
    with pytest.raises(StoreError, match="out of stock"):
        apply_purchase(cash=1_000, price=10, quantity=1, stock=0, owned=0)


def test_apply_purchase_rejects_overflow_quantity() -> None:
    with pytest.raises(StoreError, match="overflow"):
        apply_purchase(cash=10**18, price=10**18, quantity=10**18, stock=None, owned=0)


def test_require_valid_price_rejects_negative() -> None:
    with pytest.raises(StoreError):
        require_valid_price(-1)
    require_valid_price(0)


def test_require_valid_stock_rejects_negative_but_allows_none() -> None:
    with pytest.raises(StoreError):
        require_valid_stock(-1)
    require_valid_stock(None)
    require_valid_stock(0)


# --- Item effect validation & rendering --------------------------------------


def test_validate_effect_accepts_all_valid_modes() -> None:
    assert validate_effect("none") == (EffectType.NONE, {})
    assert validate_effect("grant_role", role_id=555, auto_use=True) == (
        EffectType.GRANT_ROLE,
        {"role_id": "555", "auto_use": True},
    )
    assert validate_effect("grant_role", role_id=555, authorized_by_owner=True) == (
        EffectType.GRANT_ROLE,
        {"role_id": "555", "auto_use": False, "authorized_by_owner": True},
    )
    assert validate_effect("remove_role", role_id=777, auto_use=False) == (
        EffectType.REMOVE_ROLE,
        {"role_id": "777", "auto_use": False},
    )
    assert validate_effect("announce", message="  {user} activated {item}!  ") == (
        EffectType.ANNOUNCE,
        {"message": "{user} activated {item}!", "auto_use": False},
    )


def test_validate_effect_rejects_invalid_and_expanding_templates() -> None:
    with pytest.raises(StoreError, match="Unknown item effect"):
        validate_effect("teleport")
    with pytest.raises(StoreError, match="Cosmetic"):
        validate_effect("none", role_id=123)
    with pytest.raises(StoreError, match="auto_use"):
        validate_effect("none", auto_use=True)
    with pytest.raises(StoreError, match="require a target role"):
        validate_effect("grant_role")
    with pytest.raises(StoreError, match="do not use an announcement"):
        validate_effect("remove_role", role_id=123, message="hi")
    with pytest.raises(StoreError, match="non-empty message"):
        validate_effect("announce", message="   ")
    with pytest.raises(StoreError, match="Unknown placeholder"):
        validate_effect("announce", message="{user} {evil}")
    with pytest.raises(StoreError, match="unbalanced"):
        validate_effect("announce", message="Hello {user")
    with pytest.raises(StoreError, match="400 characters"):
        validate_effect("announce", message="x" * 401)
    with pytest.raises(StoreError, match="repeats placeholders too many times"):
        validate_effect("announce", message="{item}" * 20)


def test_describe_and_render_effects() -> None:
    assert describe_effect("none", {}) is None
    assert "<@&555>" in (describe_effect("grant_role", {"role_id": "555", "auto_use": True}) or "")
    assert "auto-applies" in (
        describe_effect("grant_role", {"role_id": "555", "auto_use": True}) or ""
    )
    assert "use with `/store use`" in (describe_effect("announce", {"message": "hi"}) or "")

    rendered = render_announce_message(
        "{user} ({name}) popped **{item}**!",
        user_mention="<@42>",
        display_name="Alice",
        item_name="Confetti",
    )
    assert rendered == "<@42> (Alice) popped **Confetti**!"


def test_store_use_and_refund_ledger_formatting() -> None:
    style = CurrencyStyle(symbol="🪙", singular="coin", plural="coins")
    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    use_row = LedgerRow(
        category="store_use",
        cash_delta=0,
        bank_delta=0,
        attempted_amount=None,
        applied_amount=None,
        details={"item_name": "VIP Pass", "effect_type": "grant_role"},
        created_at=now,
    )
    refund_row = LedgerRow(
        category="store_use_refund",
        cash_delta=0,
        bank_delta=0,
        attempted_amount=None,
        applied_amount=None,
        details={"item_name": "VIP Pass"},
        created_at=now,
    )
    assert "**Used item** · VIP Pass" in format_ledger_line(use_row, style)
    assert "**Item use refunded** · VIP Pass" in format_ledger_line(refund_row, style)


# --- StoreCog command & effect execution tests -------------------------------


def _make_bot():
    class _SessionCM:
        async def __aenter__(self):
            return MagicMock()

        async def __aexit__(self, *exc):
            return False

    class _Sessions:
        def __call__(self):
            return _SessionCM()

        def begin(self):
            return _SessionCM()

    return SimpleNamespace(
        settings=SimpleNamespace(bot_owner_ids=frozenset({999})),
        database=SimpleNamespace(sessions=_Sessions()),
    )


def _settings():
    return SimpleNamespace(
        economy_enabled=True,
        currency_symbol="🪙",
        currency_name="coin",
        currency_name_plural="coins",
    )


class _Role:
    def __init__(
        self,
        role_id: int,
        position: int,
        *,
        default: bool = False,
        managed: bool = False,
        administrator: bool = False,
        manage_roles: bool = False,
        manage_guild: bool = False,
        ban_members: bool = False,
    ) -> None:
        self.id = role_id
        self.position = position
        self.mention = f"<@&{role_id}>"
        self.managed = managed
        self._default = default
        self.permissions = SimpleNamespace(
            administrator=administrator,
            manage_roles=manage_roles,
            manage_guild=manage_guild,
            ban_members=ban_members,
        )

    def is_default(self) -> bool:
        return self._default

    def __ge__(self, other: _Role) -> bool:
        return self.position >= other.position


def test_store_cog_registers_use_command() -> None:
    cog = StoreCog(_make_bot())  # type: ignore[arg-type]
    (group,) = cog.get_app_commands()
    assert group.name == "store"
    assert {"list", "buy", "use", "additem", "edititem", "removeitem"} == {
        c.name for c in group.commands
    }


@pytest.mark.asyncio
async def test_additem_blocks_privileged_and_capability_roles_for_delegated_staff() -> None:
    bot = _make_bot()
    cog = StoreCog(bot)  # type: ignore[arg-type]

    bot_top = _Role(1, position=50)
    staff_top = _Role(2, position=20)
    ban_role = _Role(10, position=10, ban_members=True)
    higher_role = _Role(11, position=25)
    cap_role = _Role(12, position=5)

    guild = SimpleNamespace(
        owner_id=1,
        me=SimpleNamespace(top_role=bot_top, guild_permissions=SimpleNamespace(manage_roles=True)),
    )
    staff = SimpleNamespace(id=50, top_role=staff_top, roles=[staff_top])
    ix = SimpleNamespace(
        user=staff,
        guild_id=100,
        guild=guild,
        response=SimpleNamespace(send_message=AsyncMock()),
    )

    with (
        patch(
            "shadow_bot.cogs.store.resolve_capability",
            AsyncMock(return_value=(Authority.DELEGATED, MagicMock())),
        ),
        patch("shadow_bot.cogs.store.economy.get_settings", AsyncMock(return_value=_settings())),
    ):
        await cog.additem.callback(
            cog,
            ix,
            name="BanHack",
            price=0,
            effect=discord.app_commands.Choice(name="Grant role", value="grant_role"),
            role=ban_role,
        )
        assert (
            "privileged moderation/admin permissions" in ix.response.send_message.await_args.args[0]
        )

        ix.response.send_message.reset_mock()
        await cog.additem.callback(
            cog,
            ix,
            name="HigherRole",
            price=0,
            effect=discord.app_commands.Choice(name="Grant role", value="grant_role"),
            role=higher_role,
        )
        assert "at or above your highest role" in ix.response.send_message.await_args.args[0]

        ix.response.send_message.reset_mock()
        with patch(
            "shadow_bot.cogs.store.permissions_db.list_grants",
            AsyncMock(return_value=[SimpleNamespace(capability="create_currency")]),
        ):
            await cog.additem.callback(
                cog,
                ix,
                name="CapRole",
                price=0,
                effect=discord.app_commands.Choice(name="Grant role", value="grant_role"),
                role=cap_role,
            )
        assert "delegated economy capabilities" in ix.response.send_message.await_args.args[0]


@pytest.mark.asyncio
async def test_runtime_precheck_blocks_role_that_gained_economy_capability() -> None:
    bot = _make_bot()
    cog = StoreCog(bot)  # type: ignore[arg-type]
    bot_top = _Role(1, position=50)
    target_role = _Role(12, position=5)
    member = MagicMock(spec=discord.Member)
    member.id = 50
    member.roles = []
    guild = SimpleNamespace(
        owner_id=1,
        me=SimpleNamespace(top_role=bot_top, guild_permissions=SimpleNamespace(manage_roles=True)),
        get_role=lambda rid: target_role if rid == 12 else None,
    )
    ix = SimpleNamespace(user=member, guild_id=100, guild=guild)
    item = SimpleNamespace(
        id=uuid.uuid4(),
        name="StaffRoleItem",
        effect_type="grant_role",
        effect_data={"role_id": "12", "auto_use": False},
    )

    with patch(
        "shadow_bot.cogs.store.permissions_db.list_grants",
        AsyncMock(return_value=[SimpleNamespace(capability="create_currency")]),
    ):
        problem, role = await cog._precheck_effect_execution(ix, item)  # type: ignore[arg-type]

    assert role is None
    assert "now holds delegated economy capabilities" in (problem or "")


@pytest.mark.asyncio
async def test_use_announce_restricts_mentions_to_invoking_user_only() -> None:
    bot = _make_bot()
    cog = StoreCog(bot)  # type: ignore[arg-type]
    item_id = uuid.uuid4()
    item = SimpleNamespace(
        id=item_id,
        name="Horn",
        effect_type="announce",
        effect_data={"message": "{user} blew the {item}!", "auto_use": False},
    )
    user = SimpleNamespace(id=50, mention="<@50>", display_name="Alice")
    channel = SimpleNamespace(send=AsyncMock())
    ix = SimpleNamespace(
        user=user,
        guild_id=100,
        guild=SimpleNamespace(owner_id=1),
        channel=channel,
        response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )

    with (
        patch("shadow_bot.cogs.store.economy.get_settings", AsyncMock(return_value=_settings())),
        patch("shadow_bot.cogs.store.store_db.get_item", AsyncMock(return_value=item)),
        patch(
            "shadow_bot.cogs.store.store_db.consume_item",
            AsyncMock(return_value=(MagicMock(), item, 0, uuid.uuid4())),
        ),
    ):
        await cog.use_item.callback(cog, ix, item="Horn")

    ix.response.defer.assert_awaited_once_with(ephemeral=True)
    allowed = channel.send.await_args.kwargs["allowed_mentions"]
    assert allowed.everyone is False
    assert allowed.roles is False
    assert allowed.users == [user]
    assert ix.followup.send.await_args.kwargs["embed"].title == "Used Horn"


@pytest.mark.asyncio
async def test_use_item_refunds_inventory_with_correlation_id_on_discord_failure() -> None:
    bot = _make_bot()
    cog = StoreCog(bot)  # type: ignore[arg-type]
    item_id = uuid.uuid4()
    corr_id = uuid.uuid4()
    item = SimpleNamespace(
        id=item_id,
        name="Horn",
        effect_type="announce",
        effect_data={"message": "{user} blew the {item}!", "auto_use": False},
    )
    channel = SimpleNamespace(
        send=AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "missing access"))
    )
    ix = SimpleNamespace(
        user=SimpleNamespace(id=50, mention="<@50>", display_name="Alice"),
        guild_id=100,
        guild=SimpleNamespace(owner_id=1),
        channel=channel,
        response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )

    with (
        patch("shadow_bot.cogs.store.economy.get_settings", AsyncMock(return_value=_settings())),
        patch("shadow_bot.cogs.store.store_db.get_item", AsyncMock(return_value=item)),
        patch(
            "shadow_bot.cogs.store.store_db.consume_item",
            AsyncMock(return_value=(MagicMock(), item, 0, corr_id)),
        ),
        patch("shadow_bot.cogs.store.store_db.refund_consumed_item", AsyncMock()) as mock_refund,
    ):
        await cog.use_item.callback(cog, ix, item="Horn")

    mock_refund.assert_awaited_once()
    assert mock_refund.await_args.kwargs["correlation_id"] == corr_id
    assert mock_refund.await_args.kwargs["item_name"] == "Horn"
    assert "refunded to your inventory" in ix.followup.send.await_args.args[0]


@pytest.mark.asyncio
async def test_buy_auto_use_single_vs_bulk_and_fallback() -> None:
    bot = _make_bot()
    cog = StoreCog(bot)  # type: ignore[arg-type]
    item = SimpleNamespace(
        id=uuid.uuid4(),
        name="Horn",
        enabled=True,
        effect_type="announce",
        effect_data={"message": "{user} HONK!", "auto_use": True},
    )
    ix = SimpleNamespace(
        user=SimpleNamespace(id=50, mention="<@50>", display_name="Alice"),
        guild_id=100,
        guild=SimpleNamespace(owner_id=1),
        channel=SimpleNamespace(send=AsyncMock()),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )

    # Single-unit auto-use success decrements owned back to 0.
    with (
        patch("shadow_bot.cogs.store.economy.get_settings", AsyncMock(return_value=_settings())),
        patch("shadow_bot.cogs.store.store_db.get_item", AsyncMock(return_value=item)),
        patch(
            "shadow_bot.cogs.store.store_db.purchase",
            AsyncMock(return_value=(SimpleNamespace(cash=900), item, SimpleNamespace(quantity=1))),
        ),
        patch.object(cog, "_activate_owned_item", AsyncMock(return_value=(True, "Posted!", 0))),
    ):
        await cog.buy.callback(cog, ix, item="Horn", quantity=1)
    embed = ix.followup.send.await_args.kwargs["embed"]
    assert embed.fields[0].value == "0"
    assert embed.fields[2].value == "Posted!"

    # Bulk purchase (quantity=2) skips auto-use and tells the buyer to use /store use.
    ix.followup.send.reset_mock()
    with (
        patch("shadow_bot.cogs.store.economy.get_settings", AsyncMock(return_value=_settings())),
        patch("shadow_bot.cogs.store.store_db.get_item", AsyncMock(return_value=item)),
        patch(
            "shadow_bot.cogs.store.store_db.purchase",
            AsyncMock(return_value=(SimpleNamespace(cash=800), item, SimpleNamespace(quantity=2))),
        ),
        patch.object(
            cog, "_activate_owned_item", AsyncMock(side_effect=AssertionError("skip bulk"))
        ),
    ):
        await cog.buy.callback(cog, ix, item="Horn", quantity=2)
    embed2 = ix.followup.send.await_args.kwargs["embed"]
    assert embed2.fields[0].value == "2"
    assert "/store use" in embed2.fields[2].value
