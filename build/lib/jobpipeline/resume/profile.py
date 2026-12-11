"""Turn data/profile.md (and optionally data/base_resume.md) into numbered facts.

Every line of content becomes a fact with an id (P1, P2, ... for the profile, B1, ... for the base
resume) and the headings it sits under. The tailoring model must cite fact ids for every bullet it
writes, and verify.py checks the bullet against the cited facts. That is how "every claim traces
back to profile.md or the base resume" is enforced in code rather than hoped for in a prompt.

Special sections (matched on the `##` heading, case-insensitive):
  Contact          `Key: value` lines, copied verbatim into the resume header, never model-written
  ...never claim   bullets listing things that must not appear in any resume
"""
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

DATA_DIR = Path(os.environ.get("PROFILE_DIR") or Path(__file__).resolve().parents[2] / "data")

_COMMENT = re.compile(r"<!--.*?-->", re.S)
_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])(?:\s+|$)")   # also a bare "-" placeholder


@dataclass
class Fact:
    id: str
    text: str
    context: str          # "Experience > Acme Corp, Software Engineer Intern (2025)"

    def full(self) -> str:
        return f"{self.context}: {self.text}" if self.context else self.text


@dataclass
class Profile:
    facts: list[Fact] = field(default_factory=list)
    contact: dict[str, str] = field(default_factory=dict)
    never_claim: list[str] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not self.facts

    def by_id(self) -> dict[str, Fact]:
        return {f.id: f for f in self.facts}

    def as_prompt(self) -> str:
        """Facts as the model sees them: one per line, id first."""
        return "\n".join(f"[{f.id}] {f.full()}" for f in self.facts)


def parse(text: str, prefix: str, into: Profile | None = None) -> Profile:
    prof = into or Profile()
    stack: list[tuple[int, str]] = []          # (level, heading) for levels >= 2
    n = sum(1 for f in prof.facts if f.id.startswith(prefix))
    for raw in _COMMENT.sub("", text).splitlines():
        line = raw.strip()
        if not line:
            continue
        if m := _HEADING.match(line):
            level = len(m.group(1))
            if level == 1:                     # document title
                stack = []
                continue
            stack = [(lv, h) for lv, h in stack if lv < level] + [(level, m.group(2).strip())]
            continue
        content = _BULLET.sub("", line).strip()
        if not content:
            continue
        section = stack[0][1].lower() if stack else ""
        if section == "contact":
            if ":" in content:
                k, v = content.split(":", 1)
                if v.strip():
                    prof.contact[k.strip()] = v.strip()
            continue
        if "never claim" in section or section.startswith("not true"):
            prof.never_claim.append(content)
            continue
        if not stack:                          # prose under the title, e.g. the file's own preamble
            continue
        n += 1
        prof.facts.append(Fact(f"{prefix}{n}", content, " > ".join(h for _, h in stack)))
    return prof


def load(data_dir: Path | None = None) -> Profile:
    d = data_dir or DATA_DIR
    prof = parse((d / "profile.md").read_text(), "P")
    base = d / "base_resume.md"
    if base.exists():
        parse(base.read_text(), "B", prof)
    return prof
