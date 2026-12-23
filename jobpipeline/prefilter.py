"""Keyword pre-filter: decides which postings are worth an LLM call. Pure, no I/O."""
import re


def _norm(s: str) -> str:
    return " ".join(re.sub(r"[-\u2010-\u2015]", " ", s.lower()).split())      # "Full-Stack" = "full stack"


def _any_phrase(text: str, phrases: list[str]) -> bool:
    # Not \b: it needs a letter or digit on one side, so "c++" could never match.
    return any(re.search(rf"(?<!\w){re.escape(_norm(p))}(?!\w)", text) for p in phrases)


def passes(title: str, location: str | None, prefs: dict) -> bool:
    t = _norm(title)
    if _any_phrase(t, prefs.get("title_exclude") or []):
        return False
    include = prefs.get("title_include") or []
    if include and not _any_phrase(t, include):
        return False
    locs = prefs.get("location_include") or []
    if locs and not _any_phrase(_norm(location or ""), locs):
        return False
    return True
