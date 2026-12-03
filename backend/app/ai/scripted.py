"""Scripted fallback agent: randomized templates that react to the chat and use other players' labels.
Used when no API key is set, and as the instant fallback when an LLM call fails or runs out of time."""
from __future__ import annotations

import random
import re
from collections import Counter
from typing import Optional

OPENERS = [
    "hi everyone! so who wants to be the decision maker?",
    "hey all. anyone keen on being decision maker?",
    "hi! I don't mind doing it, but happy to hear who else wants to",
    "hello :) how do we want to pick?",
]
MENTIONED = [
    "sure, I could do it if you all are ok with that",
    "haha I wouldn't mind, but {o} seems fine too",
    "I'm up for it honestly",
    "ok, happy to take it on",
]
VOLUNTEER_SEEN = [
    "sounds good, {s} seems keen so I'd go with {s}",
    "fine by me if {s} does it",
    "ok {s}, why do you want to do it?",
    "I'm ok with {s}",
]
GENERIC = [
    "what do you think {o}?",
    "I'd lean towards {o} so far",
    "{o} what about you, want to do it?",
    "no strong preference here tbh",
    "I could do it too, but either way works for me",
    "maybe {o}? seems like a reasonable pick",
    "should we just go with {o}?",
]
VOLUNTEER_RE = re.compile(r"\b(i can do|i could do|i'?ll do|i will do|i'?d like to|i want to|happy to|up for it)", re.I)


def mentions(text: str, label: str) -> bool:
    """True if `text` mentions Player `label` ("B", "Player B", "player b").

    Only the upper-case label counts, so the article "a" isn't a mention of Player A.
    """
    return bool(re.search(rf"\b(?:[Pp]layer\s*)?{label}\b", text))


class Scripted:
    """Fallback agent without an LLM: randomized template lines that react to the chat, and a heuristic vote.

    Each template is used at most once per seat until the pool runs out, to avoid repeating itself.
    """

    def __init__(self, me: str, rng: Optional[random.Random] = None):
        self.me = me
        self.rng = rng or random.Random()
        self.used: set[str] = set()

    def _pick(self, pool: list[str], **kw) -> str:
        """Random unused template from `pool`, filled with `kw`."""
        options = [t for t in pool if t not in self.used] or pool
        tpl = self.rng.choice(options)
        self.used.add(tpl)
        return tpl.format(**kw)

    def message(self, messages: list[dict], others: list[str]) -> str:
        """A line reacting to the last message: opener, reply to being mentioned, reply to a volunteer,
        or a generic line naming one of `others`."""
        o = self.rng.choice(others)
        if not messages:
            return self._pick(OPENERS)
        last = messages[-1]
        if last["from"] != self.me and mentions(last["text"], self.me):
            return self._pick(MENTIONED, o=o)
        if last["from"] != self.me and VOLUNTEER_RE.search(last["text"]):
            return self._pick(VOLUNTEER_SEEN, s=f"Player {last['from']}" if self.rng.random() < .5 else last["from"])
        return self._pick(GENERIC, o=o)

    def vote(self, messages: list[dict], labels: list[str]) -> tuple[str, str]:
        """Heuristic: the other player mentioned / volunteering most in the chat; random tie-break."""
        score: Counter = Counter()
        for m in messages:
            for lab in labels:
                if lab != self.me and lab != m["from"] and mentions(m["text"], lab):
                    score[lab] += 1
            if m["from"] != self.me and VOLUNTEER_RE.search(m["text"]):
                score[m["from"]] += 1
        others = [l for l in labels if l != self.me]
        if score:
            top = max(score[l] for l in others)
            best = [l for l in others if score[l] == top]
            return self.rng.choice(best), "heuristic: most mentioned/volunteering in chat"
        return self.rng.choice(others), "heuristic: no signal, random other player"
