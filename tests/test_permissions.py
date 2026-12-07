"""Unit tests for delegated capabilities, limits, `/permissions`, and cog guards."""

from __future__ import annotations

from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from shadow_bot.cogs._permissions import member_role_ids, resolve_capability
from shadow_bot.cogs.admin import AdminEconomyCog, AuditPagerView
from shadow_bot.cogs.economy import EconomyCog, HistoryPagerView
from shadow_bot.cogs.flavor import FlavorCog, FlavorListPagerView
from shadow_bot.cogs.games import GamesCog, OutcomesModal, StartParams
from shadow_bot.cogs.permissions import PermissionsCog
from shadow_bot.cogs.setup import EconomySetupCog, SetupModal
from shadow_bot.domain.amounts import CurrencyStyle
from shadow_bot.domain.authority import Authority
from shadow_bot.domain.banking import BankingError
from shadow_bot.domain.history import PageWindow
from shadow_bot.domain.permissions import (
    DENIED_GRANT,
    UNLIMITED_GRANT,
    Capability,
    CapabilityGrant,
    EffectiveGrant,
    LimitCheckResult,
    PermissionLimitError,
    check_limit,
    combine_grants,
    format_limit,
    local_calendar_date,
    parse_optional_limit,
    validate_limits,
)

# --- Pure domain rules -------------------------------------------------------


def test_no_roles_means_not_allowed() -> None:
    assert not combine_grants([]).allowed


def test_most_generous_limits_win() -> None:
    result = combine_grants(
        [
            CapabilityGrant(per_action_limit=500, daily_limit=2_000),
            CapabilityGrant(per_action_limit=1_000, daily_limit=1_500),
        ]
    )
    assert result.allowed
    assert result.per_action_limit == 1_000
    assert result.daily_limit == 2_000


def test_unlimited_grant_wins() -> None:
    result = combine_grants(
        [
            CapabilityGrant(per_action_limit=500, daily_limit=2_000),
            CapabilityGrant(per_action_limit=None, daily_limit=None),
        ]
    )
    assert result.per_action_limit is None
    assert result.daily_limit is None


def test_unlimited_wins_per_axis_independently() -> None:
    result = combine_grants(
        [
            CapabilityGrant(per_action_limit=None, daily_limit=1_000),
            CapabilityGrant(per_action_limit=250, daily_limit=None),
        ]
    )
    assert result.allowed
    assert result.per_action_limit is None
    assert result.daily_limit is None


def test_validate_limits_accepts_valid_and_rejects_invalid() -> None:
    validate_limits(None, None)
    validate_limits(0, 0)
    validate_limits(500, 1_000)
    validate_limits(1_000, 1_000)
    validate_limits(500, None)
    validate_limits(None, 500)

    with pytest.raises(PermissionLimitError, match="negative"):
        validate_limits(-1, 100)
    with pytest.raises(PermissionLimitError, match="negative"):
        validate_limits(100, -1)
    with pytest.raises(PermissionLimitError, match="cannot exceed daily limit"):
        validate_limits(2_000, 1_000)


def test_parse_optional_limit_variants() -> None:
    assert parse_optional_limit(None, label="limit") is None
    assert parse_optional_limit("   ", label="limit") is None
    assert parse_optional_limit("unlimited", label="limit") is None
    assert parse_optional_limit("NONE", label="limit") is None
    assert parse_optional_limit("0", label="limit") == 0
    assert parse_optional_limit("2.5k", label="limit") == 2_500
    assert parse_optional_limit("1,000", label="limit") == 1_000

    with pytest.raises(PermissionLimitError, match="Invalid per-action limit"):
        parse_optional_limit("not-a-number", label="per-action limit")


def test_format_limit() -> None:
    assert format_limit(None) == "unlimited"
    assert format_limit(0) == "0"
    assert format_limit(25_000) == "25,000"


def test_check_limit_enforces_per_action_and_daily_caps() -> None:
    assert not check_limit(DENIED_GRANT, amount=10, used_today=0).allowed
    assert check_limit(UNLIMITED_GRANT, amount=999_999, used_today=0).allowed

    grant = EffectiveGrant(allowed=True, per_action_limit=500, daily_limit=1_000)
    ok = check_limit(grant, amount=400, used_today=300)
    assert ok.allowed
    assert ok.remaining_daily == 300

    over_action = check_limit(grant, amount=600, used_today=0)
    assert not over_action.allowed
    assert "per-action limit" in (over_action.reason or "")

    over_daily = check_limit(grant, amount=400, used_today=700)
    assert not over_daily.allowed
    assert "remaining daily limit" in (over_daily.reason or "")
    assert over_daily.remaining_daily == 300

    exact_daily = check_limit(grant, amount=300, used_today=700)
    assert exact_daily.allowed
    assert exact_daily.remaining_daily == 0


def test_local_calendar_date_respects_guild_timezone() -> None:
    # 2026-12-06 03:30 UTC is still 2026-12-05 in America/Los_Angeles (UTC-8).
    moment = datetime(2026, 12, 6, 3, 30, tzinfo=UTC)
    assert local_calendar_date(moment, "UTC") == date(2026, 12, 6)
    assert local_calendar_date(moment, "America/Los_Angeles") == date(2026, 12, 5)
    # Invalid timezone falls back gracefully to UTC.
    assert local_calendar_date(moment, "Not/A_Zone") == date(2026, 12, 6)


# --- Capability resolver helper ----------------------------------------------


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
        timezone="UTC",
        cash_floor=-1_000,
        bank_floor=-10_000,
        game_name="Hungry Games",
        game_default_style="standard",
        game_signup_seconds=300,
        game_round_seconds=15,
    )


def test_member_role_ids_extracts_ids_safely() -> None:
    user = SimpleNamespace(roles=[SimpleNamespace(id=10), SimpleNamespace(id=20)])
    assert member_role_ids(user) == [10, 20]
    assert member_role_ids(SimpleNamespace()) == []


@pytest.mark.asyncio
async def test_resolve_capability_root_owners_bypass_db() -> None:
    bot = _make_bot()
    owner_ix = SimpleNamespace(
        user=SimpleNamespace(id=1, roles=[]),
        guild_id=100,
        guild=SimpleNamespace(owner_id=1),
    )
    app_owner_ix = SimpleNamespace(
        user=SimpleNamespace(id=999, roles=[]),
        guild_id=100,
        guild=SimpleNamespace(owner_id=1),
    )

    with patch(
        "shadow_bot.cogs._permissions.permissions_db.effective_grant_for_roles",
        AsyncMock(side_effect=AssertionError("root owner should not query DB")),
    ):
        standing, grant = await resolve_capability(bot, owner_ix, Capability.MANAGE_PERMISSIONS)
        assert standing is Authority.GUILD_OWNER
        assert grant == UNLIMITED_GRANT

        standing2, grant2 = await resolve_capability(bot, app_owner_ix, Capability.CREATE_CURRENCY)
        assert standing2 is Authority.APP_OWNER
        assert grant2 == UNLIMITED_GRANT


@pytest.mark.asyncio
async def test_resolve_capability_delegated_and_denied() -> None:
    bot = _make_bot()
    staff_ix = SimpleNamespace(
        user=SimpleNamespace(id=50, roles=[SimpleNamespace(id=777)]),
        guild_id=100,
        guild=SimpleNamespace(owner_id=1),
    )
    expected = EffectiveGrant(allowed=True, per_action_limit=500, daily_limit=2_000)

    with patch(
        "shadow_bot.cogs._permissions.permissions_db.effective_grant_for_roles",
        AsyncMock(return_value=expected),
    ):
        standing, grant = await resolve_capability(bot, staff_ix, Capability.CREATE_CURRENCY)
        assert standing is Authority.DELEGATED
        assert grant == expected

    with patch(
        "shadow_bot.cogs._permissions.permissions_db.effective_grant_for_roles",
        AsyncMock(return_value=DENIED_GRANT),
    ):
        standing, grant = await resolve_capability(bot, staff_ix, Capability.RESET_ACCOUNTS)
        assert standing is Authority.NONE
        assert grant == DENIED_GRANT


# --- PermissionsCog ----------------------------------------------------------


def test_permissions_cog_commands_and_no_default_admin_gate() -> None:
    cog = PermissionsCog(_make_bot())  # type: ignore[arg-type]
    (group,) = cog.get_app_commands()
    assert group.name == "permissions"
    assert group.default_permissions is None
    assert {c.name for c in group.commands} == {"grant", "revoke", "list", "check"}


@pytest.mark.asyncio
async def test_permissions_grant_rejects_everyone_and_non_limited_caps() -> None:
    bot = _make_bot()
    cog = PermissionsCog(bot)  # type: ignore[arg-type]
    owner = SimpleNamespace(id=1, display_name="Owner", roles=[])
    ix = SimpleNamespace(
        user=owner,
        guild_id=100,
        guild=SimpleNamespace(owner_id=1),
        response=SimpleNamespace(send_message=AsyncMock()),
    )

    everyone_role = SimpleNamespace(id=100, mention="@everyone", is_default=lambda: True)
    staff_role = SimpleNamespace(id=200, mention="<@&200>", is_default=lambda: False)

    with patch(
        "shadow_bot.cogs.permissions.economy.get_settings", AsyncMock(return_value=_settings())
    ):
        await cog.grant.callback(
            cog,
            ix,
            role=everyone_role,
            capability=discord.app_commands.Choice(name="Create currency", value="create_currency"),
        )
        assert "@everyone" in ix.response.send_message.await_args.args[0]

        ix.response.send_message.reset_mock()
        await cog.grant.callback(
            cog,
            ix,
            role=staff_role,
            capability=discord.app_commands.Choice(name="Manage settings", value="manage_settings"),
            per_action_limit="500",
        )
        assert "does not use numeric limits" in ix.response.send_message.await_args.args[0]


@pytest.mark.asyncio
async def test_permissions_grant_and_check_flow() -> None:
    bot = _make_bot()
    cog = PermissionsCog(bot)  # type: ignore[arg-type]
    owner = SimpleNamespace(id=1, display_name="Owner", roles=[])
    ix = SimpleNamespace(
        user=owner,
        guild_id=100,
        guild=SimpleNamespace(owner_id=1),
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    staff_role = SimpleNamespace(id=200, mention="<@&200>", is_default=lambda: False)

    with (
        patch(
            "shadow_bot.cogs.permissions.economy.get_settings", AsyncMock(return_value=_settings())
        ),
        patch(
            "shadow_bot.cogs.permissions.permissions_db.grant_capability", AsyncMock()
        ) as mock_grant,
    ):
        await cog.grant.callback(
            cog,
            ix,
            role=staff_role,
            capability=discord.app_commands.Choice(name="Create currency", value="create_currency"),
            per_action_limit="500",
            daily_limit="2k",
        )

    mock_grant.assert_awaited_once()
    kwargs = mock_grant.await_args.kwargs
    assert kwargs["role_id"] == 200
    assert kwargs["capability"] is Capability.CREATE_CURRENCY
    assert kwargs["per_action_limit"] == 500
    assert kwargs["daily_limit"] == 2_000
    embed = ix.response.send_message.await_args.kwargs["embed"]
    assert embed.title == "Capability granted"


@pytest.mark.asyncio
async def test_permissions_check_denies_inspecting_others_without_manage_permissions() -> None:
    bot = _make_bot()
    cog = PermissionsCog(bot)  # type: ignore[arg-type]
    caller = SimpleNamespace(id=10, display_name="Alice", roles=[])
    other = SimpleNamespace(id=20, display_name="Bob", roles=[])
    ix = SimpleNamespace(
        user=caller,
        guild_id=100,
        guild=SimpleNamespace(owner_id=1),
        response=SimpleNamespace(send_message=AsyncMock()),
    )

    await cog.check.callback(cog, ix, member=other)
    msg = ix.response.send_message.await_args.args[0]
    assert "own permissions" in msg


# --- AdminEconomyCog delegated limits & reset --------------------------------


@pytest.mark.asyncio
async def test_economy_add_rejects_and_audits_over_limit_delegated_attempt() -> None:
    bot = _make_bot()
    cog = AdminEconomyCog(bot)  # type: ignore[arg-type]
    staff = SimpleNamespace(id=50, display_name="Mod", roles=[SimpleNamespace(id=200)])
    target = SimpleNamespace(id=60, display_name="Player", mention="<@60>", bot=False)
    ix = SimpleNamespace(
        user=staff,
        guild_id=100,
        guild=SimpleNamespace(owner_id=1),
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    grant = EffectiveGrant(allowed=True, per_action_limit=500, daily_limit=1_000)
    denied = LimitCheckResult(
        allowed=False, reason="Amount (900) exceeds your per-action limit (500)."
    )

    with (
        patch(
            "shadow_bot.cogs.admin.resolve_capability",
            AsyncMock(return_value=(Authority.DELEGATED, grant)),
        ),
        patch("shadow_bot.cogs.admin.economy.get_settings", AsyncMock(return_value=_settings())),
        patch(
            "shadow_bot.cogs.admin.permissions_db.consume_capability_usage",
            AsyncMock(return_value=denied),
        ),
        patch(
            "shadow_bot.cogs.admin.permissions_db.record_denied_audit", AsyncMock()
        ) as mock_audit,
        patch(
            "shadow_bot.cogs.admin.economy.grant_currency",
            AsyncMock(side_effect=AssertionError("must not mint when limit denied")),
        ),
    ):
        await cog.add.callback(cog, ix, member=target, amount="900")

    mock_audit.assert_awaited_once()
    assert mock_audit.await_args.kwargs["event_type"] == "currency_created"
    assert mock_audit.await_args.kwargs["amount"] == 900
    assert "per-action limit" in ix.response.send_message.await_args.args[0]


@pytest.mark.asyncio
async def test_economy_add_handles_banking_error_outside_transaction() -> None:
    bot = _make_bot()
    cog = AdminEconomyCog(bot)  # type: ignore[arg-type]
    staff = SimpleNamespace(id=50, display_name="Mod", roles=[SimpleNamespace(id=200)])
    target = SimpleNamespace(id=60, display_name="Player", mention="<@60>", bot=False)
    ix = SimpleNamespace(
        user=staff,
        guild_id=100,
        guild=SimpleNamespace(owner_id=1),
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    grant = EffectiveGrant(allowed=True, per_action_limit=500, daily_limit=1_000)

    with (
        patch(
            "shadow_bot.cogs.admin.resolve_capability",
            AsyncMock(return_value=(Authority.DELEGATED, grant)),
        ),
        patch("shadow_bot.cogs.admin.economy.get_settings", AsyncMock(return_value=_settings())),
        patch(
            "shadow_bot.cogs.admin.permissions_db.consume_capability_usage",
            AsyncMock(return_value=LimitCheckResult(allowed=True, remaining_daily=500)),
        ),
        patch(
            "shadow_bot.cogs.admin.economy.grant_currency",
            AsyncMock(side_effect=BankingError("overflow")),
        ),
    ):
        await cog.add.callback(cog, ix, member=target, amount="500")

    assert ix.response.send_message.await_args.args[0] == "overflow"
    assert ix.response.send_message.await_args.kwargs["ephemeral"] is True


@pytest.mark.asyncio
async def test_economy_reset_resets_account_for_delegated_holder() -> None:
    bot = _make_bot()
    cog = AdminEconomyCog(bot)  # type: ignore[arg-type]
    staff = SimpleNamespace(id=50, display_name="Mod", roles=[SimpleNamespace(id=200)])
    target = SimpleNamespace(id=60, display_name="Player", mention="<@60>", bot=False)
    ix = SimpleNamespace(
        user=staff,
        guild_id=100,
        guild=SimpleNamespace(owner_id=1),
        response=SimpleNamespace(send_message=AsyncMock()),
    )

    with (
        patch(
            "shadow_bot.cogs.admin.resolve_capability",
            AsyncMock(return_value=(Authority.DELEGATED, UNLIMITED_GRANT)),
        ),
        patch("shadow_bot.cogs.admin.economy.get_settings", AsyncMock(return_value=_settings())),
        patch(
            "shadow_bot.cogs.admin.economy.reset_account",
            AsyncMock(return_value=(SimpleNamespace(cash=0, bank=0), 400, 1_200)),
        ) as mock_reset,
    ):
        await cog.reset.callback(cog, ix, member=target)

    mock_reset.assert_awaited_once()
    embed = ix.response.send_message.await_args.kwargs["embed"]
    assert embed.title == "Account reset"
    assert any("400" in f.value for f in embed.fields)
    assert any("1,200" in f.value for f in embed.fields)


# --- GamesCog seed capability enforcement ------------------------------------


@pytest.mark.asyncio
async def test_hungrygames_seed_requires_create_currency_even_before_modal() -> None:
    bot = _make_bot()
    cog = GamesCog(bot)  # type: ignore[arg-type]
    staff = SimpleNamespace(id=50, display_name="Host", roles=[SimpleNamespace(id=200)])
    ix = SimpleNamespace(
        user=staff,
        guild_id=100,
        guild=SimpleNamespace(owner_id=1),
        response=SimpleNamespace(send_message=AsyncMock(), send_modal=AsyncMock()),
    )

    async def _fake_resolve(_bot, _ix, cap):
        if cap is Capability.MANAGE_ACTIVITIES:
            return Authority.DELEGATED, UNLIMITED_GRANT
        return Authority.NONE, DENIED_GRANT

    with (
        patch("shadow_bot.cogs.games.resolve_capability", side_effect=_fake_resolve),
        patch("shadow_bot.cogs.games.economy.get_settings", AsyncMock(return_value=_settings())),
    ):
        await cog.start.callback(
            cog,
            ix,
            seed="1000",
            style=discord.app_commands.Choice(name="Organizer", value="organizer_defined"),
        )

    ix.response.send_modal.assert_not_awaited()
    assert "Create currency" in ix.response.send_message.await_args.args[0]


@pytest.mark.asyncio
async def test_hungrygames_seed_over_limit_audits_with_preserved_reason() -> None:
    bot = _make_bot()
    cog = GamesCog(bot)  # type: ignore[arg-type]
    staff = SimpleNamespace(id=50, display_name="Host", roles=[SimpleNamespace(id=200)])
    ix = SimpleNamespace(
        user=staff,
        guild_id=100,
        channel_id=10,
        guild=SimpleNamespace(owner_id=1),
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    grant = EffectiveGrant(allowed=True, per_action_limit=500, daily_limit=1_000)
    denied = LimitCheckResult(
        allowed=False, reason="Amount (2,000) exceeds your per-action limit (500)."
    )
    params = StartParams(
        entry_fee=0,
        seeded_pot=2_000,
        min_players=2,
        signup_seconds=60,
        round_seconds=15,
        style="standard",
    )

    with (
        patch(
            "shadow_bot.cogs.games.resolve_capability",
            AsyncMock(return_value=(Authority.DELEGATED, grant)),
        ),
        patch(
            "shadow_bot.cogs.games.permissions_db.consume_capability_usage",
            AsyncMock(return_value=denied),
        ),
        patch(
            "shadow_bot.cogs.games.permissions_db.record_denied_audit", AsyncMock()
        ) as mock_audit,
        patch(
            "shadow_bot.cogs.games.game_db.create_game",
            AsyncMock(side_effect=AssertionError("must not create game when seed denied")),
        ),
    ):
        await cog._open_signups(ix, params, _settings())

    mock_audit.assert_awaited_once()
    audit_kwargs = mock_audit.await_args.kwargs
    assert audit_kwargs["reason"] == denied.reason
    assert audit_kwargs["extra"] == {"context": "hungrygames_seed"}
    assert "per-action limit" in ix.response.send_message.await_args.args[0]


# --- Open-interaction revocation & commit-before-reply regressions -----------


@pytest.mark.asyncio
async def test_setup_modal_rechecks_manage_settings_on_submit() -> None:
    bot = _make_bot()
    cog = EconomySetupCog(bot)  # type: ignore[arg-type]
    cog.save = AsyncMock()  # type: ignore[method-assign]
    modal = SetupModal(cog, existing=None)
    ix = SimpleNamespace(
        user=SimpleNamespace(id=50, roles=[]),
        guild_id=100,
        guild=SimpleNamespace(owner_id=1),
        response=SimpleNamespace(send_message=AsyncMock()),
    )

    with patch(
        "shadow_bot.cogs.setup.resolve_capability",
        AsyncMock(return_value=(Authority.NONE, DENIED_GRANT)),
    ):
        await modal.on_submit(ix)  # type: ignore[arg-type]

    cog.save.assert_not_awaited()
    assert "no longer have" in ix.response.send_message.await_args.args[0]


@pytest.mark.asyncio
async def test_outcomes_modal_rechecks_manage_activities_on_submit() -> None:
    bot = _make_bot()
    cog = GamesCog(bot)  # type: ignore[arg-type]
    cog._open_signups = AsyncMock()  # type: ignore[method-assign]
    params = StartParams(
        entry_fee=0,
        seeded_pot=0,
        min_players=3,
        signup_seconds=60,
        round_seconds=15,
        style="organizer_defined",
    )
    modal = OutcomesModal(cog, params, _settings())
    ix = SimpleNamespace(
        user=SimpleNamespace(id=50, roles=[]),
        guild_id=100,
        guild=SimpleNamespace(owner_id=1),
        response=SimpleNamespace(send_message=AsyncMock()),
    )

    with patch(
        "shadow_bot.cogs.games.resolve_capability",
        AsyncMock(return_value=(Authority.NONE, DENIED_GRANT)),
    ):
        await modal.on_submit(ix)  # type: ignore[arg-type]

    cog._open_signups.assert_not_awaited()
    assert "Manage activities" in ix.response.send_message.await_args.args[0]


@pytest.mark.asyncio
async def test_pagers_recheck_capabilities_on_page_turn() -> None:
    bot = _make_bot()
    style = CurrencyStyle(symbol="🪙", singular="coin", plural="coins")
    window = PageWindow(page=1, total_pages=3, total_items=25, offset=0, limit=10)
    viewer = SimpleNamespace(id=50, roles=[])
    ix = SimpleNamespace(
        user=viewer,
        guild_id=100,
        guild=SimpleNamespace(owner_id=1),
        response=SimpleNamespace(send_message=AsyncMock()),
    )

    # Audit pager denies when VIEW_AUDIT was revoked.
    audit_view = AuditPagerView(
        AdminEconomyCog(bot),  # type: ignore[arg-type]
        viewer_id=50,
        guild_id=100,
        subject_id=None,
        subject_name=None,
        event_type=None,
        event_label=None,
        style=style,
        window=window,
    )
    with patch(
        "shadow_bot.cogs.admin.resolve_capability",
        AsyncMock(return_value=(Authority.NONE, DENIED_GRANT)),
    ):
        assert await audit_view.interaction_check(ix) is False  # type: ignore[arg-type]

    # History pager denies viewing ANOTHER member when VIEW_AUDIT was revoked,
    # but still allows viewing ONE'S OWN history.
    other_history_view = HistoryPagerView(
        EconomyCog(bot),  # type: ignore[arg-type]
        viewer_id=50,
        guild_id=100,
        target_id=60,
        target_name="Bob",
        category_filter=None,
        category_label=None,
        style=style,
        window=window,
    )
    with patch(
        "shadow_bot.cogs.economy.resolve_capability",
        AsyncMock(return_value=(Authority.NONE, DENIED_GRANT)),
    ):
        assert await other_history_view.interaction_check(ix) is False  # type: ignore[arg-type]

    own_history_view = HistoryPagerView(
        EconomyCog(bot),  # type: ignore[arg-type]
        viewer_id=50,
        guild_id=100,
        target_id=50,
        target_name="Self",
        category_filter=None,
        category_label=None,
        style=style,
        window=window,
    )
    assert await own_history_view.interaction_check(ix) is True  # type: ignore[arg-type]

    # Flavor pager denies when MANAGE_SETTINGS was revoked.
    flavor_view = FlavorListPagerView(
        FlavorCog(bot),  # type: ignore[arg-type]
        viewer_id=50,
        guild_id=100,
        category="work",
        outcome="success",
        window=window,
    )
    with patch(
        "shadow_bot.cogs.flavor.resolve_capability",
        AsyncMock(return_value=(Authority.NONE, DENIED_GRANT)),
    ):
        assert await flavor_view.interaction_check(ix) is False  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_denied_audit_commits_before_discord_reply_even_if_reply_fails() -> None:
    events: list[str] = []

    class _TrackedTx:
        async def __aenter__(self):
            events.append("tx_enter")
            return MagicMock()

        async def __aexit__(self, exc_type, exc, tb):
            events.append("tx_commit" if exc_type is None else "tx_rollback")
            return False

    class _Sessions:
        def __call__(self):
            return _TrackedTx()

        def begin(self):
            return _TrackedTx()

    bot = SimpleNamespace(
        settings=SimpleNamespace(bot_owner_ids=frozenset({999})),
        database=SimpleNamespace(sessions=_Sessions()),
    )
    cog = AdminEconomyCog(bot)  # type: ignore[arg-type]
    staff = SimpleNamespace(id=50, display_name="Mod", roles=[SimpleNamespace(id=200)])
    target = SimpleNamespace(id=60, display_name="Player", mention="<@60>", bot=False)

    async def _fail_send(*_args, **_kwargs):
        events.append("discord_send")
        raise RuntimeError("discord http failure")

    ix = SimpleNamespace(
        user=staff,
        guild_id=100,
        guild=SimpleNamespace(owner_id=1),
        response=SimpleNamespace(send_message=_fail_send),
    )
    grant = EffectiveGrant(allowed=True, per_action_limit=100, daily_limit=500)
    denied = LimitCheckResult(allowed=False, reason="Over limit.")

    with (
        patch(
            "shadow_bot.cogs.admin.resolve_capability",
            AsyncMock(return_value=(Authority.DELEGATED, grant)),
        ),
        patch("shadow_bot.cogs.admin.economy.get_settings", AsyncMock(return_value=_settings())),
        patch(
            "shadow_bot.cogs.admin.permissions_db.consume_capability_usage",
            AsyncMock(return_value=denied),
        ),
        patch("shadow_bot.cogs.admin.permissions_db.record_denied_audit", AsyncMock()),
        pytest.raises(RuntimeError, match="discord http failure"),
    ):
        await cog.add.callback(cog, ix, member=target, amount="500")

    # The transaction that wrote the denied audit committed before Discord's send_message ran.
    assert events[-3:] == ["tx_enter", "tx_commit", "discord_send"]
