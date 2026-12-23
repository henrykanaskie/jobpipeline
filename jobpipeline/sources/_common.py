import logging

from ..normalize import clean_text, normalize_company, normalize_url

log = logging.getLogger(__name__)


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


def each(source: str, records, build) -> list[dict]:
    """build(record) for every record. None drops it; an exception skips that record only,
    so one bad row can't lose a whole feed. Raises if nothing survived the bad ones."""
    out, bad, last = [], 0, None
    for r in records:
        try:
            p = build(r)
        except Exception as e:
            bad, last = bad + 1, e
            continue
        if p is not None:
            out.append(p)
    if bad and not out:
        raise ValueError(f"{bad} malformed records and no usable ones; last: {type(last).__name__}: {last}")
    if bad:
        log.warning("%s: skipped %d malformed records; last: %s: %s", source, bad, type(last).__name__, last)
    return out
