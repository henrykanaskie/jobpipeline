import logging
from collections.abc import Callable, Iterable

from ..normalize import clean_text, normalize_company, normalize_url

log = logging.getLogger(__name__)
MAX_BAD_SHARE = 0.2


class TooManyBadRecords(Exception):
    pass


def parse_each(source: str, records: Iterable, parse_one: Callable[[dict], dict | None]) -> list[dict]:
    """parse_one over every record, leaving out those it returns None for. A record that raises is
    skipped and counted, so one bad row can't discard a whole feed. If many do, the format has
    probably changed: raise, so the crawler alerts."""
    out, bad, first = [], 0, None
    for r in records:
        try:
            p = parse_one(r)
        except (AttributeError, IndexError, KeyError, TypeError, ValueError) as e:
            bad, first = bad + 1, first or e
            continue
        if p is not None:
            out.append(p)
    if bad and (not out or bad > max(1, MAX_BAD_SHARE * (bad + len(out)))):
        raise TooManyBadRecords(f"{bad} of {bad + len(out)} records unreadable; "
                                f"first: {type(first).__name__}: {first}") from first
    if bad:
        log.warning("%s: skipped %d unreadable record(s); first: %s: %s", source, bad,
                    type(first).__name__, first)
    return out


def posting(source: str, company: str, title: str, location: str | None, url: str,
            full_text: str | None) -> dict:
    company, title = clean_text(company), clean_text(title)
    return {
        "source": clean_text(source),
        "company": normalize_company(company),
        "company_display": company,
        "title": title.strip(),
        "location": clean_text(location or "").strip() or None,
        "url": normalize_url(clean_text(url)),
        "full_text": clean_text(full_text or "") or None,
    }
