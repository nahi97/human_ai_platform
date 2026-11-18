"""Pure vote logic: tallies and Decision Maker selection with documented tie-breaking."""
from __future__ import annotations

import random
from typing import Optional

LABELS = ("A", "B", "C")


def tally(votes: dict[str, Optional[str]], labels: tuple[str, ...] = LABELS) -> dict[str, int]:
    """votes: voter label -> target label (None / missing = abstention)."""
    counts = {label: 0 for label in labels}
    for target in votes.values():
        if target in counts:
            counts[target] += 1
    return counts


def decide(tallies: list[dict[str, int]], seed: str, labels: tuple[str, ...] = LABELS) -> dict:
    """Decision Maker = most votes in the final round.

    Ties: (1) most votes summed over earlier rounds among the tied players,
          (2) random draw seeded with the session id (reproducible).
    Returns {"decision_maker", "rule", "tied"} where rule is
    "most_votes" | "earlier_rounds" | "random_draw".
    """
    final = tallies[-1]
    top = max(final[l] for l in labels)
    tied = sorted(l for l in labels if final[l] == top)
    if len(tied) == 1:
        return {"decision_maker": tied[0], "rule": "most_votes", "tied": []}

    earlier = {l: sum(t[l] for t in tallies[:-1]) for l in tied}
    best = max(earlier.values())
    still_tied = sorted(l for l in tied if earlier[l] == best)
    if len(still_tied) == 1:
        return {"decision_maker": still_tied[0], "rule": "earlier_rounds", "tied": tied}

    winner = random.Random(seed).choice(still_tied)
    return {"decision_maker": winner, "rule": "random_draw", "tied": tied}
