"""Pure helpers for turning source data into comparable values."""
import html
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_SUFFIXES = {
    "inc", "incorporated", "llc", "ltd", "limited", "corp", "corporation",
    "co", "company", "plc", "gmbh", "ag", "sa", "lp", "llp", "pbc",
}
_TRACKING_PARAMS = {"ref", "source", "src", "gh_src", "lever-source", "lever-origin",
                    "mobile", "needsredirect"}


def clean_text(s: str) -> str:
    """Drop what Postgres refuses to store in text: NUL bytes and lone surrogates."""
    return s.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")


def normalize_company(name: str) -> str:
    """'Stripe, Inc.' -> 'stripe'; 'The Trade Desk' -> 'the trade desk'.
    A name with nothing left (no Latin letters) stays as written, so it can't match another one."""
    s = name.lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    words = s.split()
    while words and words[-1] in _SUFFIXES:
        words.pop()
    return " ".join(words or name.lower().split())


def normalize_url(url: str) -> str:
    """Lowercase scheme/host, drop fragments, tracking params and trailing slashes. Fragments that
    are the page's route ('#/job/1', '#!/job/1') stay. Raises ValueError unless http(s) with a host."""
    parts = urlsplit(url.strip())
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise ValueError(f"not a web address: {url[:200]!r}")
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_PARAMS]
    path = parts.path.rstrip("/") or "/"
    fragment = parts.fragment if parts.fragment.startswith(("/", "!")) else ""
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path,
                       urlencode(sorted(query)), fragment))


def html_to_text(raw: str | None) -> str:
    """Greenhouse returns HTML-escaped HTML; collapse it to plain text."""
    if not raw:
        return ""
    s = html.unescape(html.unescape(raw))
    # [^<>] rather than [^>]: a run of unclosed '<' would otherwise take quadratic time.
    s = re.sub(r"<(br|p|/p|li|/li|/h\d|/div)\b[^<>]*>", "\n", s, flags=re.I)
    return collapse_space(re.sub(r"<[^<>]+>", "", s))


def collapse_space(s: str) -> str:
    s = re.sub(r"[ \t]+", " ", clean_text(s))
    return re.sub(r"\n\s*\n+", "\n\n", s).strip()


def location_covered(new: str | None, existing: str | None) -> bool:
    """True if every place in `new` is already named by `existing`, e.g. 'Seattle' by
    'Seattle, WA; Remote'. Leans towards False: a duplicate is cheaper than a lost job."""
    def places(loc):
        parts = (frozenset(re.findall(r"[^\W_]+", p)) for p in re.split(r"[;|]", (loc or "").lower()))
        return [p for p in parts if p]
    have = places(existing)
    return all(any(p <= h for h in have) for p in places(new))


def normalize_title(title: str) -> str:
    """'Software Engineer, New Grad (2027)' -> 'software engineer new grad 2027'.
    A title with no Latin letters stays as written, like in normalize_company."""
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", title.lower()).split() or title.lower().split())
