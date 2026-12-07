"""Pure domain rules for Never Have I Ever (`/nhie`) and Truth or Dare (`/truthordare`).

Prompt libraries reuse `domain.narration`'s plain-text parser and per-guild
`flavor_texts` overrides while staying cleanly decoupled from the 5 economy
event files (`EVENT_CATEGORY_FILES`).
"""

from __future__ import annotations

import logging
import random
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from importlib.resources import as_file, files
from pathlib import Path

from shadow_bot.domain.narration import (
    NarrationError,
    NarrationLibrary,
    load,
    render,
)

LOGGER = logging.getLogger(__name__)
_RNG = random.SystemRandom()

PARTY_EVENT_FILES: tuple[str, ...] = ("nhie.md", "truthordare.md")

NHIE_CATEGORY = "nhie"
TOD_CATEGORY = "truthordare"


class PartyGameError(ValueError):
    """Raised when a party game option violates a rule. Safe to show a member."""


class Rating(StrEnum):
    MILD = "mild"
    SPICY = "spicy"
    ANY = "any"


class TodChoice(StrEnum):
    TRUTH = "truth"
    DARE = "dare"
    RANDOM = "random"


def load_party_prompts(events_dir: Path | None) -> dict[tuple[str, str], list[str]]:
    """Load packaged NHIE & Truth-or-Dare defaults, optionally overlaid by ``events_dir``.

    Unlike economy narration (which treats ``events_dir`` as all-or-nothing),
    party files overlay per-section onto the packaged defaults so existing
    deployments with only the 5 economy files in ``EVENTS_DIR`` still get the
    bundled party prompts automatically.
    """
    merged: dict[tuple[str, str], list[str]] = {}
    packaged = files("shadow_bot") / "data" / "narration"
    with as_file(packaged) as packaged_dir:
        for name in PARTY_EVENT_FILES:
            path = packaged_dir / name
            if not path.is_file():
                continue
            try:
                for key, lines in load(path).items():
                    if lines:
                        merged[key] = lines
            except NarrationError:
                LOGGER.exception("Packaged party prompt file %s is invalid", name)

    if events_dir is not None:
        for name in PARTY_EVENT_FILES:
            path = events_dir / name
            try:
                exists = path.is_file()
            except OSError:
                continue
            if not exists:
                continue
            try:
                for key, lines in load(path).items():
                    if lines:
                        merged[key] = lines
            except NarrationError:
                LOGGER.exception(
                    "EVENTS_DIR party prompt file %s is invalid; keeping packaged defaults for it",
                    path,
                )

    return merged


def nhie_outcomes(rating: Rating, *, channel_is_nsfw: bool) -> tuple[str, ...]:
    """Return allowed ``nhie`` outcome keys for ``rating``, enforcing NSFW gating."""
    if rating is Rating.SPICY:
        if not channel_is_nsfw:
            raise PartyGameError(
                "Spicy prompts can only be played in an age-restricted (NSFW) channel."
            )
        return ("spicy",)
    if rating is Rating.ANY:
        return ("mild", "spicy") if channel_is_nsfw else ("mild",)
    return ("mild",)


def tod_outcome(
    choice: TodChoice,
    rating: Rating,
    *,
    channel_is_nsfw: bool,
    rng: random.Random | None = None,
) -> tuple[str, tuple[str, ...]]:
    """Resolve a Truth or Dare selection to ``(resolved_kind, outcome_keys)``.

    ``resolved_kind`` is always ``"truth"`` or ``"dare"``.
    """
    if rating is Rating.SPICY and not channel_is_nsfw:
        raise PartyGameError(
            "Spicy Truth or Dare can only be played in an age-restricted (NSFW) channel."
        )
    picker = rng or _RNG
    resolved = picker.choice(("truth", "dare")) if choice is TodChoice.RANDOM else choice.value
    if rating is Rating.SPICY:
        return resolved, (f"spicy_{resolved}",)
    if rating is Rating.ANY and channel_is_nsfw:
        return resolved, (resolved, f"spicy_{resolved}")
    return resolved, (resolved,)


class PartyPromptDeck:
    """Per-guild non-repeating prompt deck supporting multi-outcome draws (e.g. mild + spicy)."""

    def __init__(self, *, rng: random.Random | None = None) -> None:
        self._rng = rng or _RNG
        self._seen: dict[tuple[str, tuple[str, ...]], set[str]] = {}
        self._last: dict[tuple[str, tuple[str, ...]], str] = {}

    def draw(
        self,
        library: NarrationLibrary,
        category: str,
        outcomes: Sequence[str],
        values: dict[str, str] | None = None,
        *,
        fallback: str = "",
    ) -> str:
        """Draw one non-repeating prompt across ``outcomes``, rendering ``values``."""
        cat = category.lower()
        key_outcomes = tuple(sorted(o.lower() for o in outcomes))
        pool: list[str] = []
        for out in key_outcomes:
            pool.extend(library.lines_for(cat, out))
        if not pool:
            return render(fallback, values or {}) if fallback else ""

        # Deduplicate while preserving deterministic order.
        unique_pool = list(dict.fromkeys(pool))
        bucket = (cat, key_outcomes)
        seen = self._seen.setdefault(bucket, set())
        fresh = [line for line in unique_pool if line not in seen]
        if not fresh:
            seen.clear()
            fresh = list(unique_pool)
            prev = self._last.get(bucket)
            if prev is not None and len(fresh) > 1:
                fresh = [line for line in fresh if line != prev]

        chosen = self._rng.choice(fresh)
        seen.add(chosen)
        self._last[bucket] = chosen
        return render(chosen, values or {})


@dataclass
class NhieVoteState:
    """In-memory vote tally for one Never Have I Ever card."""

    have_ids: set[int] = field(default_factory=set)
    never_ids: set[int] = field(default_factory=set)

    def vote(self, user_id: int, *, had: bool) -> str:
        """Record, toggle off, or switch a member's vote. Returns a short status."""
        if had:
            if user_id in self.have_ids:
                self.have_ids.remove(user_id)
                return "cleared"
            self.never_ids.discard(user_id)
            self.have_ids.add(user_id)
            return "have"
        if user_id in self.never_ids:
            self.never_ids.remove(user_id)
            return "cleared"
        self.have_ids.discard(user_id)
        self.never_ids.add(user_id)
        return "never"

    @staticmethod
    def format_voters(user_ids: set[int], *, max_shown: int = 15) -> str:
        if not user_ids:
            return "—"
        ordered = sorted(user_ids)
        shown = [f"<@{uid}>" for uid in ordered[:max_shown]]
        extra = len(ordered) - max_shown
        if extra > 0:
            shown.append(f"+{extra} more")
        return ", ".join(shown)
