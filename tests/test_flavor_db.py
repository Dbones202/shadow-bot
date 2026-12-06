"""Integration tests for per-guild narration CRUD (`flavor_texts`) against PostgreSQL.

Skipped unless TEST_DATABASE_URL is set — see test_economy_db.py's docstring.
"""

from __future__ import annotations

import os

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shadow_bot.db import narration as narration_db
from shadow_bot.db.models import GuildSettings
from shadow_bot.domain.narration import NarrationLibrary

TEST_URL = os.getenv("TEST_DATABASE_URL")

pytestmark = [
    pytest.mark.skipif(not TEST_URL, reason="TEST_DATABASE_URL is not set"),
    pytest.mark.asyncio,
]

GUILD_A = 888_000_000_000_000_001
GUILD_B = 888_000_000_000_000_002


@pytest_asyncio.fixture
async def sessions():
    engine = create_async_engine(TEST_URL, pool_size=10, max_overflow=10)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async with maker.begin() as session:
        await session.execute(text("TRUNCATE guild_settings CASCADE"))
        session.add_all(
            [
                GuildSettings(guild_id=GUILD_A, economy_enabled=True),
                GuildSettings(guild_id=GUILD_B, economy_enabled=True),
            ]
        )

    yield maker
    await engine.dispose()


async def test_add_list_count_and_duplicate_rejection(sessions) -> None:
    async with sessions.begin() as session:
        await narration_db.add_flavor_line(
            session,
            GUILD_A,
            category="work",
            outcome="success",
            text="{user} fixed a bug for {amount}.",
        )
        await narration_db.add_flavor_line(
            session,
            GUILD_A,
            category="work",
            outcome="failure",
            text="{user} broke prod (-{amount}).",
        )

    async with sessions.begin() as session:
        with pytest.raises(narration_db.DuplicateFlavorError):
            await narration_db.add_flavor_line(
                session,
                GUILD_A,
                category="work",
                outcome="success",
                text="{USER} FIXED A BUG FOR {AMOUNT}.",
            )

    # Same text is allowed in a different guild.
    async with sessions.begin() as session:
        await narration_db.add_flavor_line(
            session,
            GUILD_B,
            category="work",
            outcome="success",
            text="{user} fixed a bug for {amount}.",
        )

    async with sessions() as session:
        counts = await narration_db.count_flavor_by_section(session, GUILD_A)
        assert counts == {("work", "success"): 1, ("work", "failure"): 1}
        work_success = await narration_db.list_flavor_lines(
            session, GUILD_A, category="work", outcome="success"
        )
        assert len(work_success) == 1


async def test_remove_prefix_lookup_and_guild_isolation(sessions) -> None:
    async with sessions.begin() as session:
        row_a = await narration_db.add_flavor_line(
            session, GUILD_A, category="crime", outcome="success", text="Guild A heist."
        )
        row_b = await narration_db.add_flavor_line(
            session, GUILD_B, category="crime", outcome="success", text="Guild B heist."
        )
        id_a, id_b = row_a.id, row_b.id

    async with sessions() as session:
        found = await narration_db.find_flavor_line_by_prefix(session, GUILD_A, prefix=id_a.hex[:8])
        assert [r.id for r in found] == [id_a]
        # Guild A cannot find or delete Guild B's line.
        assert (
            await narration_db.find_flavor_line_by_prefix(session, GUILD_A, prefix=str(id_b)) == []
        )

    async with sessions.begin() as session:
        assert await narration_db.remove_flavor_line(session, GUILD_A, line_id=id_b) is None
        deleted = await narration_db.remove_flavor_line(session, GUILD_A, line_id=id_a)
        assert deleted is not None and deleted.id == id_a

    async with sessions() as session:
        assert await narration_db.list_flavor_lines(session, GUILD_A) == []
        assert len(await narration_db.list_flavor_lines(session, GUILD_B)) == 1


async def test_clear_section_restores_defaults_in_narration_library(sessions) -> None:
    defaults = {("work", "success"): ["Default work line."]}

    async with sessions.begin() as session:
        await narration_db.add_flavor_line(
            session, GUILD_A, category="work", outcome="success", text="Custom work line."
        )
        await narration_db.add_flavor_line(
            session, GUILD_A, category="work", outcome="failure", text="Custom fail line."
        )

    async with sessions() as session:
        overrides = await narration_db.flavor_overrides(session, GUILD_A)
    lib = NarrationLibrary(defaults=defaults, overrides=overrides)
    assert lib.lines_for("work", "success") == ["Custom work line."]

    async with sessions.begin() as session:
        cleared = await narration_db.clear_flavor_section(
            session, GUILD_A, category="work", outcome="success"
        )
    assert cleared == 1

    async with sessions() as session:
        overrides_after = await narration_db.flavor_overrides(session, GUILD_A)
    lib_after = NarrationLibrary(defaults=defaults, overrides=overrides_after)
    assert lib_after.lines_for("work", "success") == ["Default work line."]
    assert lib_after.lines_for("work", "failure") == ["Custom fail line."]
