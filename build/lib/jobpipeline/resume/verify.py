"""Deterministic "no invented claims" check for a tailored resume.

The model is told to cite fact ids; this module does not trust it. For every bullet:
  1. it cites at least one fact, and every cited id exists;
  2. every number in it appears in the cited facts (no "improved latency 40%" from thin air);
  3. every named term in it (a capitalised word that doesn't start the bullet, or a token with a
     digit, + or #: "Kubernetes", "AWS", "C++", "S3") appears in the cited facts;
  4. nothing from the "never claim" list appears in it.
Entry headings, subheadings and dates get checks 2-4 against the whole profile, since they name
the role/school rather than a single fact.

It is deliberately strict and shallow: it catches invented numbers, tools and employers, which
are the expensive lies on a resume. It cannot catch a fact reworded into something stronger
("helped with" -> "led"); the prompt and your review of the PDF cover that.
"""
import re

from .profile import Profile

_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
_STRIP = "\"'.,;:!?()[]{}<>*_`"


def numbers(text: str) -> set[str]:
    return {m.group().replace(",", "") for m in _NUMBER.finditer(text)}


def terms(text: str, sentence: bool = True) -> set[str]:
    """Named terms. In a sentence the first word is skipped ("Built ..."); in a heading it isn't."""
    out = set()
    for i, tok in enumerate(text.split()):
        tok = tok.strip(_STRIP)
        if not tok or _NUMBER.fullmatch(tok):
            continue
        named = ((i > 0 or not sentence) and any(c.isupper() for c in tok)) or any(c.isdigit() for c in tok) or \
            "+" in tok or "#" in tok
        if named:
            out.add(tok)
    return out


def _mentions(source_lower: str, term: str) -> bool:
    """Whole-word match, tolerant of a plural on either side: "API" ~ "APIs", but "Go" !~ "Google"."""
    t = term.lower()
    stem = t[:-1] if len(t) > 3 and t.endswith("s") else t
    return re.search(r"(?<!\w)" + re.escape(stem) + r"(?:s|es)?(?!\w)", source_lower) is not None


def _missing(text: str, source: str, sentence: bool = True) -> list[str]:
    src_lower = source.lower()
    src_numbers = numbers(source)
    miss = [n for n in sorted(numbers(text)) if n not in src_numbers]
    miss += [t for t in sorted(terms(text, sentence)) if not _mentions(src_lower, t)]
    return miss


def _forbidden(text: str, never_claim: list[str]) -> list[str]:
    return [p for p in never_claim
            if re.search(r"(?<!\w)" + re.escape(p.lower()) + r"(?!\w)", text.lower())]


def check(resume: dict, prof: Profile) -> list[str]:
    """-> list of human-readable violations; empty means the resume passes."""
    facts = prof.by_id()
    corpus = "\n".join([f.full() for f in prof.facts] + [f"{k}: {v}" for k, v in prof.contact.items()])
    problems: list[str] = []
    sections = resume.get("sections") or []
    if not sections:
        return ["resume has no sections"]
    for s in sections:
        for e in s.get("entries") or []:
            label = e.get("heading") or s.get("title") or "?"
            for fld in ("heading", "subheading", "dates"):
                val = e.get(fld) or ""
                if miss := _missing(val, corpus, sentence=False):
                    problems.append(f"{label}: {fld} {val!r} has {miss} which is not in the profile")
                if bad := _forbidden(val, prof.never_claim):
                    problems.append(f"{label}: {fld} {val!r} mentions never-claim item(s) {bad}")
            for b in e.get("bullets") or []:
                text, cited = b.get("text") or "", b.get("sources") or []
                unknown = [c for c in cited if c not in facts]
                if not cited:
                    problems.append(f"{label}: bullet {text!r} cites no fact")
                    continue
                if unknown:
                    problems.append(f"{label}: bullet {text!r} cites unknown fact id(s) {unknown}")
                    continue
                source = "\n".join(facts[c].full() for c in cited)
                if miss := _missing(text, source):
                    problems.append(f"{label}: bullet {text!r} has {miss} not found in cited {cited}")
                if bad := _forbidden(text, prof.never_claim):
                    problems.append(f"{label}: bullet {text!r} mentions never-claim item(s) {bad}")
    return problems
