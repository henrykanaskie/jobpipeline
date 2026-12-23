import logging
import os
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from .normalize import location_covered, normalize_title

log = logging.getLogger(__name__)
SCHEMA = Path(__file__).resolve().parent.parent / "db" / "schema.sql"


def connect(url: str | None = None) -> psycopg.Connection:
    return psycopg.connect(url or os.environ["DATABASE_URL"], row_factory=dict_row)


def migrate(conn: psycopg.Connection) -> None:
    # Several services start at once; the lock stops their migrations from colliding.
    conn.execute("SELECT pg_advisory_xact_lock(727274)")
    conn.execute(SCHEMA.read_text())
    conn.commit()


# SQL condition on `postings p`: hidden because of an application. That is the posting's own
# application, or another one at the same company: a submitted one for APPLIED_WINDOW_DAYS, one
# being filled in while it is moving. If that crashed or was handed back, the company is back in view.
APPLIED_WINDOW_DAYS = int(os.environ.get("APPLIED_WINDOW_DAYS") or 180)
APPLIED = f"""EXISTS (
    SELECT 1 FROM applications a WHERE a.posting_id = p.id OR (a.company = p.company AND (
        (a.status = 'submitted' AND a.submitted_at > now() - interval '{APPLIED_WINDOW_DAYS} days')
        OR (a.status IN ('in_progress', 'captcha_wait') AND a.updated_at > now() - interval '1 day'))))"""

CROSS_SOURCE_DEDUPE_DAYS = 45


def insert_postings(conn: psycopg.Connection, postings: list[dict]) -> list[dict]:
    """Insert postings, skipping (a) URLs already present and (b) the same company + title
    in the same place already seen from a *different* source recently (e.g. a Greenhouse job that
    Simplify also lists under another link). Rows we filtered out don't count: they must not hide
    a posting that would pass. Returns the rows actually inserted."""
    inserted, duplicates = [], 0
    with conn.cursor() as cur:
        for p in postings:
            p = {**p, "dedupe_key": f"{p['company']}|{normalize_title(p['title'])}",
                 "days": CROSS_SOURCE_DEDUPE_DAYS}
            cur.execute(
                """SELECT location FROM postings
                   WHERE dedupe_key = %(dedupe_key)s AND source <> %(source)s AND status <> 'filtered_out'
                     AND first_seen_at > now() - make_interval(days => %(days)s)""", p)
            if any(location_covered(p["location"], r["location"]) for r in cur.fetchall()):
                duplicates += 1
                continue
            cur.execute(
                """INSERT INTO postings (source, company, company_display, title, location, url,
                                         full_text, dedupe_key)
                   VALUES (%(source)s, %(company)s, %(company_display)s, %(title)s, %(location)s,
                          %(url)s, %(full_text)s, %(dedupe_key)s)
                   ON CONFLICT (url) DO NOTHING
                   RETURNING id, source, company_display, title, location, url""",
                p,
            )
            row = cur.fetchone()
            if row:
                inserted.append(row)
    conn.commit()
    if duplicates:
        log.info("%d postings already listed by another source", duplicates)
    return inserted


def record_run(conn, source: str, board: str, fetched: int, inserted: int, error: str | None):
    conn.execute(
        "INSERT INTO source_runs (source, board, fetched, inserted, error) VALUES (%s, %s, %s, %s, %s)",
        (source, board, fetched, inserted, error),
    )
    conn.commit()


def previous_run_healthy(conn, source: str, board: str) -> bool | None:
    """Health of the run before the latest one; None if there was no earlier run."""
    row = conn.execute(
        """SELECT fetched, error FROM source_runs WHERE source = %s AND board = %s
           ORDER BY ran_at DESC, id DESC OFFSET 1 LIMIT 1""",
        (source, board),
    ).fetchone()
    if row is None:
        return None
    return row["error"] is None and row["fetched"] > 0
