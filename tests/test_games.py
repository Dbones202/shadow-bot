import random
from decimal import Decimal

import pytest

from shadow_bot.domain.games import (
    EventKind,
    Tribute,
    eliminations_for,
    placements,
    plan_round,
    split_pot,
)


def tributes(n: int) -> list[Tribute]:
    return [Tribute(user_id=i, name=f"T{i}") for i in range(1, n + 1)]


def rng(seed: int = 42) -> random.Random:
    return random.Random(seed)


# --- How many fall ------------------------------------------------------------


@pytest.mark.parametrize("alive", [0, 1])
def test_no_eliminations_when_the_game_is_already_over(alive: int) -> None:
    assert eliminations_for(alive) == 0


def test_two_tributes_leaves_exactly_one() -> None:
    assert eliminations_for(2) == 1


def test_always_eliminates_at_least_one_so_a_game_terminates() -> None:
    """Without this a run of small fields could loop forever."""
    for alive in range(2, 8):
        assert eliminations_for(alive, Decimal("0.001")) >= 1


def test_never_eliminates_everyone() -> None:
    """The arena must leave a winner, not be emptied."""
    for alive in range(2, 40):
        assert eliminations_for(alive, Decimal("1")) == alive - 1


def test_rate_scales_with_the_field() -> None:
    assert eliminations_for(10, Decimal("0.3")) == 3
    assert eliminations_for(20, Decimal("0.3")) == 6


def test_rounding_is_half_up() -> None:
    # 5 * 0.3 = 1.5 -> 2, where Python's round() would give 2 as well, but
    # 5 * 0.5 = 2.5 -> 3, where banker's rounding would give 2.
    assert eliminations_for(5, Decimal("0.5")) == 3


# --- Round planning -----------------------------------------------------------


def test_every_tribute_appears_in_exactly_one_event() -> None:
    """Nobody is silently skipped, so the narration covers the whole field."""
    field = tributes(12)
    plan = plan_round(field, rng=rng())
    appearing = [e.subject.user_id for e in plan.events]
    appearing += [e.victim.user_id for e in plan.events if e.victim]
    assert sorted(appearing) == sorted(t.user_id for t in field)


def test_eliminated_and_survivors_partition_the_field() -> None:
    field = tributes(9)
    plan = plan_round(field, rng=rng())
    assert len(plan.eliminated) + len(plan.survivors) == 9
    assert not ({t.user_id for t in plan.eliminated} & {t.user_id for t in plan.survivors})


def test_a_killer_is_always_a_survivor() -> None:
    """Crediting a kill to someone who just died would read as nonsense."""
    for seed in range(25):
        plan = plan_round(tributes(10), rng=rng(seed))
        survivor_ids = {t.user_id for t in plan.survivors}
        for event in plan.events:
            if event.kind is EventKind.KILL:
                assert event.subject.user_id in survivor_ids


def test_a_victim_is_always_eliminated() -> None:
    for seed in range(25):
        plan = plan_round(tributes(10), rng=rng(seed))
        doomed = {t.user_id for t in plan.eliminated}
        for event in plan.events:
            if event.victim is not None:
                assert event.victim.user_id in doomed


def test_nobody_kills_twice_in_one_round() -> None:
    """Otherwise one name dominates a round's narration."""
    for seed in range(25):
        plan = plan_round(tributes(12), rng=rng(seed), kill_share=1.0)
        killers = [e.subject.user_id for e in plan.events if e.kind is EventKind.KILL]
        assert len(killers) == len(set(killers))


def test_kill_share_of_zero_gives_only_deaths() -> None:
    plan = plan_round(tributes(10), rng=rng(), kill_share=0.0)
    assert all(e.kind is not EventKind.KILL for e in plan.events)


def test_two_tributes_produces_a_winner() -> None:
    plan = plan_round(tributes(2), rng=rng())
    assert plan.is_final
    assert plan.winner is not None
    assert len(plan.eliminated) == 1


def test_a_single_tribute_is_already_the_winner() -> None:
    plan = plan_round(tributes(1), rng=rng())
    assert plan.winner is not None
    assert plan.events == ()


def test_an_empty_field_is_handled() -> None:
    plan = plan_round([], rng=rng())
    assert plan.events == () and plan.winner is None


def test_a_game_always_terminates() -> None:
    """Run it to completion from many sizes and seeds; must always end with one."""
    for size in (2, 3, 5, 11, 24):
        for seed in range(10):
            alive = tributes(size)
            generator = rng(seed)
            rounds = 0
            while len(alive) > 1:
                plan = plan_round(alive, rng=generator)
                alive = list(plan.survivors)
                rounds += 1
                assert rounds < 200, "game failed to terminate"
            assert len(alive) == 1


# --- Standings and payouts ----------------------------------------------------


def test_placements_rank_the_winner_first_and_the_first_out_last() -> None:
    field = tributes(4)
    eliminated = [field[0], field[1], field[2]]  # in elimination order
    standings = placements(eliminated, winner=field[3])
    assert standings[field[3].user_id] == 1
    assert standings[field[2].user_id] == 2  # last eliminated
    assert standings[field[0].user_id] == 4  # first eliminated


def test_winner_takes_all_by_default() -> None:
    standings = {10: 1, 20: 2, 30: 3}
    assert split_pot(1_000, standings) == {10: 1_000}


def test_pot_can_be_split_across_places() -> None:
    standings = {10: 1, 20: 2, 30: 3}
    payouts = split_pot(1_000, standings, shares=(70, 20, 10))
    assert payouts == {10: 700, 20: 200, 30: 100}


def test_the_whole_pot_is_always_distributed() -> None:
    """Rounding must not quietly destroy currency."""
    for pot in (1, 7, 33, 101, 999, 1_000_001):
        payouts = split_pot(pot, {10: 1, 20: 2, 30: 3}, shares=(70, 20, 10))
        assert sum(payouts.values()) == pot, pot


def test_remainder_goes_to_first_place() -> None:
    payouts = split_pot(10, {10: 1, 20: 2, 30: 3}, shares=(33, 33, 33))
    assert sum(payouts.values()) == 10
    assert payouts[10] > payouts[20]


def test_shares_beyond_the_field_are_ignored() -> None:
    payouts = split_pot(100, {10: 1}, shares=(70, 20, 10))
    assert payouts == {10: 100}


def test_no_pot_pays_nothing() -> None:
    assert split_pot(0, {10: 1}) == {}


# --- Battle-card avatar fetching & caching ------------------------------------


def _make_games_cog():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from shadow_bot.cogs.games import GamesCog

    class _SessionCM:
        async def __aenter__(self):
            return SimpleNamespace(get=AsyncMock(return_value=None))

        async def __aexit__(self, *exc):
            return False

    class _Sessions:
        def __call__(self):
            return _SessionCM()

        def begin(self):
            return _SessionCM()

    bot = SimpleNamespace(
        database=SimpleNamespace(sessions=_Sessions()),
        get_channel=MagicMock(return_value=None),
        add_dynamic_items=MagicMock(),
    )
    return GamesCog(bot)  # type: ignore[arg-type]


def _make_guild(guild_id: int, members: dict[int, tuple[str, str]]):
    from types import SimpleNamespace

    member_map = {
        uid: SimpleNamespace(
            id=uid,
            display_name=name,
            display_avatar=SimpleNamespace(url=url),
        )
        for uid, (name, url) in members.items()
    }
    return SimpleNamespace(id=guild_id, get_member=lambda uid: member_map.get(uid))


def _make_round_outcome(round_number: int, events: list, *, finished: bool = False):
    from types import SimpleNamespace

    return SimpleNamespace(
        round_number=round_number,
        plan=SimpleNamespace(events=events, survivors=()),
        finished=finished,
        pot=0,
        game_number=1,
        winner_user_id=1 if finished else None,
        standings={1: 1} if finished else {},
    )


def _kill_event(killer_id: int, victim_id: int):
    from shadow_bot.domain.games import Event

    return Event(
        kind=EventKind.KILL,
        subject=Tribute(user_id=killer_id, name=f"U{killer_id}"),
        victim=Tribute(user_id=victim_id, name=f"U{victim_id}"),
    )


def _death_event(user_id: int):
    from shadow_bot.domain.games import Event

    return Event(
        kind=EventKind.DEATH,
        subject=Tribute(user_id=user_id, name=f"U{user_id}"),
    )


@pytest.mark.asyncio
async def test_build_card_fetches_concurrently_and_deduplicates_round_avatars() -> None:
    import asyncio
    import uuid
    from unittest.mock import patch

    from shadow_bot.domain.cards import RenderResult

    cog = _make_games_cog()
    guild = _make_guild(
        100,
        {
            1: ("Alpha", "https://cdn.example/1.png"),
            2: ("Beta", "https://cdn.example/2.png"),
            3: ("Gamma", "https://cdn.example/3.png"),
        },
    )
    game_id = uuid.uuid4()
    outcome = _make_round_outcome(
        1,
        [
            _kill_event(1, 2),
            _kill_event(1, 3),  # repeated killer 1 must be fetched once
        ],
    )

    entered: list[int] = []
    all_three_started = asyncio.Event()

    async def fake_avatar(_guild, uid: int) -> bytes:
        entered.append(uid)
        if len(entered) == 3:
            all_three_started.set()
        await asyncio.wait_for(all_three_started.wait(), timeout=2.0)
        return f"img-{uid}".encode()

    captured_pairs = []

    def fake_render(_name, _round_number, pairs):
        captured_pairs.extend(pairs)
        return RenderResult(png=b"png-bytes", render_ms=1.0, faces=4)

    with (
        patch.object(cog, "_avatar", side_effect=fake_avatar),
        patch("shadow_bot.cogs.games.cards.render_duel", side_effect=fake_render),
    ):
        card = await cog._build_card(
            outcome, guild, "Hungry Games", "round", game_id, spoiler=False
        )

    assert card is not None
    assert sorted(entered) == [1, 2, 3]
    assert len(captured_pairs) == 2
    assert captured_pairs[0][0].avatar == b"img-1"
    assert captured_pairs[0][1].avatar == b"img-2"
    assert captured_pairs[1][0].avatar == b"img-1"
    assert captured_pairs[1][1].avatar == b"img-3"


@pytest.mark.asyncio
async def test_avatar_cache_reuses_same_game_refetches_new_url_and_new_game() -> None:
    import uuid
    from unittest.mock import AsyncMock, patch

    from shadow_bot.domain.cards import RenderResult

    cog = _make_games_cog()
    game_one = uuid.uuid4()
    game_two = uuid.uuid4()
    guild = _make_guild(
        100,
        {
            1: ("Alpha", "https://cdn.example/1-v1.png"),
            2: ("Beta", "https://cdn.example/2-v1.png"),
        },
    )
    fetch = AsyncMock(side_effect=lambda _g, uid: f"bytes-{uid}".encode())
    fake_result = RenderResult(png=b"png-bytes", render_ms=1.0, faces=2)

    with (
        patch.object(cog, "_avatar", fetch),
        patch("shadow_bot.cogs.games.cards.render_duel", return_value=fake_result),
    ):
        # Round 1 fetches both avatars.
        await cog._build_card(
            _make_round_outcome(1, [_kill_event(1, 2)]),
            guild,
            "HG",
            "round",
            game_one,
            spoiler=False,
        )
        assert fetch.await_count == 2

        # Round 2 in same game with unchanged URLs reuses both cached avatars.
        await cog._build_card(
            _make_round_outcome(2, [_kill_event(1, 2)]),
            guild,
            "HG",
            "round",
            game_one,
            spoiler=False,
        )
        assert fetch.await_count == 2

        # Avatar URL change for user 1 triggers a fresh fetch only for user 1.
        guild_updated = _make_guild(
            100,
            {
                1: ("Alpha", "https://cdn.example/1-v2.png"),
                2: ("Beta", "https://cdn.example/2-v1.png"),
            },
        )
        await cog._build_card(
            _make_round_outcome(3, [_kill_event(1, 2)]),
            guild_updated,
            "HG",
            "round",
            game_one,
            spoiler=False,
        )
        assert fetch.await_count == 3
        assert fetch.await_args.args[1] == 1

        # A new game_id replaces the guild cache and refetches both avatars.
        await cog._build_card(
            _make_round_outcome(1, [_kill_event(1, 2)]),
            guild_updated,
            "HG",
            "round",
            game_two,
            spoiler=False,
        )
        assert fetch.await_count == 5


@pytest.mark.asyncio
async def test_failed_avatar_fetch_is_not_cached_and_retries() -> None:
    import uuid
    from unittest.mock import AsyncMock, patch

    from shadow_bot.domain.cards import RenderResult

    cog = _make_games_cog()
    guild = _make_guild(100, {1: ("Alpha", "https://cdn.example/1.png")})
    game_id = uuid.uuid4()
    fetch = AsyncMock(side_effect=[None, b"recovered"])
    captured = []

    def fake_render(_name, _round_number, pairs):
        captured.append(pairs[0][0].avatar)
        return RenderResult(png=b"png-bytes", render_ms=1.0, faces=1)

    with (
        patch.object(cog, "_avatar", fetch),
        patch("shadow_bot.cogs.games.cards.render_duel", side_effect=fake_render),
    ):
        await cog._build_card(
            _make_round_outcome(1, [_death_event(1)]),
            guild,
            "HG",
            "round",
            game_id,
            spoiler=False,
        )
        await cog._build_card(
            _make_round_outcome(2, [_death_event(1)]),
            guild,
            "HG",
            "round",
            game_id,
            spoiler=False,
        )
        await cog._build_card(
            _make_round_outcome(3, [_death_event(1)]),
            guild,
            "HG",
            "round",
            game_id,
            spoiler=False,
        )

    assert fetch.await_count == 2
    assert captured == [None, b"recovered", b"recovered"]


@pytest.mark.asyncio
async def test_avatar_cache_cleared_on_cancel_start_and_finish() -> None:
    import uuid
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    cog = _make_games_cog()
    guild_id = 100
    game_id = uuid.uuid4()
    channel = SimpleNamespace(
        guild=SimpleNamespace(id=guild_id, get_member=lambda _uid: None),
        send=AsyncMock(),
    )
    cog.bot.get_channel = lambda _cid: channel

    # 1) /hungrygames cancel command clears cache.
    cog._avatar_caches[guild_id] = (game_id, {(1, "https://cdn.example/1.png"): b"a"})
    interaction = SimpleNamespace(
        guild_id=guild_id,
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    with (
        patch.object(cog, "_can_manage_games", AsyncMock(return_value=True)),
        patch("shadow_bot.cogs.games.game_db.active_game", AsyncMock(return_value=object())),
        patch("shadow_bot.cogs.games.game_db.cancel_game", AsyncMock(return_value=[1])),
    ):
        await cog.cancel.callback(cog, interaction)
    assert guild_id not in cog._avatar_caches

    # 2) _advance cancellation clears cache.
    cog._avatar_caches[guild_id] = (game_id, {(1, "https://cdn.example/1.png"): b"a"})
    signup_game = SimpleNamespace(
        id=game_id,
        guild_id=guild_id,
        channel_id=50,
        status="signup",
        style="standard",
        outcome_winner=None,
        outcome_killed_by=None,
        outcome_killed_self=None,
        signup_message_id=None,
    )

    class _SessionCM:
        def __init__(self, obj):
            self._obj = obj

        async def __aenter__(self):
            return SimpleNamespace(get=AsyncMock(return_value=self._obj))

        async def __aexit__(self, *exc):
            return False

    cog.bot.database.sessions.begin = lambda: _SessionCM(signup_game)
    with (
        patch("shadow_bot.cogs.games.game_db.close_signups", AsyncMock(return_value=False)),
        patch("shadow_bot.cogs.games.game_db.participants", AsyncMock(return_value=[])),
        patch("shadow_bot.cogs.games.economy.get_settings", AsyncMock(return_value=None)),
        patch.object(cog, "_library", AsyncMock(return_value=object())),
        patch.object(cog, "_narrator", return_value=SimpleNamespace(pick=lambda *a, **k: "won")),
    ):
        await cog._advance(game_id)
    assert guild_id not in cog._avatar_caches

    # 3) _advance start clears any stale cache.
    cog._avatar_caches[guild_id] = (uuid.uuid4(), {(1, "https://cdn.example/1.png"): b"old"})
    with (
        patch("shadow_bot.cogs.games.game_db.close_signups", AsyncMock(return_value=True)),
        patch("shadow_bot.cogs.games.game_db.participants", AsyncMock(return_value=[1, 2, 3])),
        patch("shadow_bot.cogs.games.economy.get_settings", AsyncMock(return_value=None)),
        patch.object(
            cog, "_library", AsyncMock(return_value=SimpleNamespace(lines_for=lambda *_: ()))
        ),
    ):
        await cog._advance(game_id)
    assert guild_id not in cog._avatar_caches

    # 4) _advance finishing round clears cache.
    running_game = SimpleNamespace(
        id=game_id,
        guild_id=guild_id,
        channel_id=50,
        status="running",
        style="standard",
        outcome_winner=None,
        outcome_killed_by=None,
        outcome_killed_self=None,
        signup_message_id=None,
    )
    cog.bot.database.sessions.begin = lambda: _SessionCM(running_game)
    cog._avatar_caches[guild_id] = (game_id, {(1, "https://cdn.example/1.png"): b"a"})
    final_outcome = _make_round_outcome(3, [_death_event(2)], finished=True)
    with (
        patch("shadow_bot.cogs.games.game_db.run_round", AsyncMock(return_value=final_outcome)),
        patch("shadow_bot.cogs.games.economy.get_settings", AsyncMock(return_value=None)),
        patch.object(cog, "_library", AsyncMock(return_value=object())),
        patch.object(cog, "_narrator", return_value=SimpleNamespace(pick=lambda *a, **k: "won")),
        patch.object(cog, "_build_card", AsyncMock(return_value=None)),
    ):
        await cog._advance(game_id)
    assert guild_id not in cog._avatar_caches


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_factory",
    [
        lambda: __import__("aiohttp").ClientError("connection reset"),
        lambda: TimeoutError("timed out"),
        lambda: OSError("network unreachable"),
    ],
)
async def test_avatar_degrades_to_none_on_network_errors(error_factory) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    cog = _make_games_cog()
    asset = SimpleNamespace(read=AsyncMock(side_effect=error_factory()))
    display_avatar = SimpleNamespace(replace=lambda **_kwargs: asset)
    member = SimpleNamespace(id=1, display_avatar=display_avatar)
    guild = SimpleNamespace(id=100, get_member=lambda uid: member if uid == 1 else None)

    assert await cog._avatar(guild, 1) is None


@pytest.mark.asyncio
async def test_build_card_isolates_single_avatar_exception_and_keeps_others() -> None:
    import uuid
    from unittest.mock import patch

    from shadow_bot.domain.cards import RenderResult

    cog = _make_games_cog()
    guild = _make_guild(
        100,
        {
            1: ("Alpha", "https://cdn.example/1.png"),
            2: ("Beta", "https://cdn.example/2.png"),
            3: ("Gamma", "https://cdn.example/3.png"),
        },
    )
    game_id = uuid.uuid4()
    outcome = _make_round_outcome(
        1,
        [
            _kill_event(1, 2),
            _death_event(3),
        ],
    )

    async def fake_avatar(_guild, uid: int) -> bytes:
        if uid == 2:
            raise RuntimeError("boom")
        return f"img-{uid}".encode()

    captured_pairs = []

    def fake_render(_name, _round_number, pairs):
        captured_pairs.extend(pairs)
        return RenderResult(png=b"png-bytes", render_ms=1.0, faces=3)

    with (
        patch.object(cog, "_avatar", side_effect=fake_avatar),
        patch("shadow_bot.cogs.games.cards.render_duel", side_effect=fake_render),
    ):
        card = await cog._build_card(
            outcome, guild, "Hungry Games", "round", game_id, spoiler=False
        )

    assert card is not None
    assert len(captured_pairs) == 2
    assert captured_pairs[0][0].avatar == b"img-1"
    assert captured_pairs[0][1].avatar is None
    assert captured_pairs[1][0].avatar == b"img-3"

    cache_game_id, cache = cog._avatar_caches[100]
    assert cache_game_id == game_id
    assert cache == {
        (1, "https://cdn.example/1.png"): b"img-1",
        (3, "https://cdn.example/3.png"): b"img-3",
    }


@pytest.mark.asyncio
async def test_fetch_avatars_for_round_reraises_cancelled_error() -> None:
    import asyncio
    import uuid
    from unittest.mock import patch

    cog = _make_games_cog()
    guild = _make_guild(100, {1: ("Alpha", "https://cdn.example/1.png")})

    async def cancel_avatar(_guild, _uid: int) -> bytes:
        raise asyncio.CancelledError()

    with (
        patch.object(cog, "_avatar", side_effect=cancel_avatar),
        pytest.raises(asyncio.CancelledError),
    ):
        await cog._fetch_avatars_for_round(guild, uuid.uuid4(), [1])
