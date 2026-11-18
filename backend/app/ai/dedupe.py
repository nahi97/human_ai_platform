"""Never let an AI seat repeat a longer line that is already in the chat."""
import re

MIN_LEN = 20  # short lines like "ok", "sounds good" may legitimately repeat


def normalize(text: str) -> str:
    """Lower-case, drop punctuation and collapse whitespace, so trivial variants compare equal."""
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", "", text.lower())).strip()


def is_duplicate(text: str, transcript: list[str]) -> bool:
    """True if `text` equals, contains or is contained in an earlier line (both >= MIN_LEN once normalized)."""
    cand = normalize(text)
    if len(cand) < MIN_LEN:
        return False
    for line in transcript:
        other = normalize(line)
        if len(other) < MIN_LEN:
            continue
        if cand == other or cand in other or other in cand:
            return True
    return False
