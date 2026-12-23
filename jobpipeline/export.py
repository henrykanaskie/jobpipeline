"""Write web/data.json: the browse-only snapshot the Vercel site serves.

    python -m jobpipeline.export [--out web/data.json] [--days 30] [--private]

The site is public unless you put it behind Vercel's Deployment Protection, so fit scores and
application statuses are left out unless you pass --private.
"""
import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from . import db

DEFAULT_OUT = Path(__file__).resolve().parent.parent / "web" / "data.json"


def snapshot(conn, days: int, private: bool = False) -> dict:
    # Without --private the order must not give the scores away either.
    columns = "p.fit_score::float AS fit_score, p.status, a.status AS application_status," if private else ""
    order = "p.fit_score DESC NULLS LAST," if private else ""
    rows = conn.execute(
        f"""SELECT p.id::text, p.source, p.company_display AS company, p.title, p.location, p.url,
                  {columns} p.first_seen_at
           FROM postings p LEFT JOIN applications a ON a.posting_id = p.id
           WHERE p.first_seen_at > now() - make_interval(days => %s)
             AND p.status NOT IN ('filtered_out')
           ORDER BY {order} p.first_seen_at DESC""",
        (days,),
    ).fetchall()
    for r in rows:
        r["first_seen_at"] = r["first_seen_at"].isoformat()
    return {"generated_at": datetime.now(timezone.utc).isoformat(), "count": len(rows), "postings": rows}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--private", action="store_true", help="include fit scores and application statuses")
    args = ap.parse_args()
    with db.connect() as conn:
        data = snapshot(conn, args.days, args.private)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.out.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    tmp.replace(args.out)   # atomic: the site never sees a half-written file
    print(f"wrote {data['count']} postings to {args.out}")


if __name__ == "__main__":
    main()
