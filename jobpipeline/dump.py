"""Crawl every configured board and print JSON Lines; needs no database.

    python -m jobpipeline.dump                                  # config/sources.yaml
    python -m jobpipeline.dump --sources my.yaml --only careers > jobs.jsonl

For each board: one "posting" line per job, then one "run" line. Logs go to stderr. Exits 0 if
at least one board succeeded, else 1. Format: docs/careers-and-dump.md
"""
import argparse
import json
import logging
import sys
import time
from pathlib import Path

import yaml

from . import config, http
from .sources import SOURCES, fetch_payload

log = logging.getLogger("dump")
PAUSE_BETWEEN_BOARDS = 1.0   # seconds; be polite to public APIs


def _text(v) -> str | None:
    """Postgres and some readers reject NUL."""
    return v.replace("\x00", "").strip() or None if v is not None else None


def posting_line(source: str, p: dict) -> str:
    row = {"type": "posting", "source": p.get("source") or source, "company": _text(p["company_display"]),
           "title": _text(p["title"]), "location": _text(p.get("location")), "url": _text(p["url"]),
           "description": _text(p.get("full_text"))}
    if not (row["company"] and row["title"] and (row["url"] or "").startswith(("http://", "https://"))):
        raise ValueError(f"no company, title or http(s) url: {row['title']!r} {row['url']!r}")
    return json.dumps(row)


def dump_board(sess, source: str, board, out) -> bool:
    lines, error = [], None
    token = board.get("token") if isinstance(board, dict) else None
    try:
        if source not in SOURCES:
            raise ValueError(f"unknown source {source!r}")
        if not token:
            raise ValueError(f"board has no token: {str(board)[:100]}")
        mod = SOURCES[source]
        for p in mod.parse(fetch_payload(sess, mod, board), board):
            try:
                lines.append(posting_line(source, p))
            except Exception as e:   # one bad record must not lose the board
                log.warning("%s/%s: skipped a record: %s", source, token, e)
    except Exception as e:           # one broken board must not stop the rest
        error = f"{type(e).__name__}: {e}"[:500]
        log.error("%s/%s failed: %s", source, token, error)
    run = {"type": "run", "source": source, "board": str(token) if token else None,
           "fetched": len(lines), "error": error}
    out.write("\n".join([*lines, json.dumps(run)]) + "\n")
    out.flush()
    log.info("%s/%s fetched=%d", source, token, len(lines))
    return error is None


def dump(boards: dict, out, only: str | None = None) -> int:
    """Crawl boards ({source: [board, ...]}) to `out`. Returns the exit code."""
    todo = [(source, b) for source, bs in boards.items() if only in (None, source)
            for b in (bs if isinstance(bs, list) else [bs] if bs else [])]
    if not todo:
        log.error("no boards configured%s", f" for {only}" if only else "")
    sess, ok = http.session(), 0
    for i, (source, board) in enumerate(todo):
        if i:
            time.sleep(PAUSE_BETWEEN_BOARDS)
        ok += dump_board(sess, source, board, out)
    return 0 if ok else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Crawl every configured board to JSON Lines on stdout.")
    ap.add_argument("--sources", type=Path, default=config.CONFIG_DIR / "sources.yaml", metavar="PATH")
    ap.add_argument("--only", choices=sorted(SOURCES), metavar="SOURCE", help=", ".join(sorted(SOURCES)))
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s",
                        stream=sys.stderr)
    try:
        boards = yaml.safe_load(args.sources.read_text(encoding="utf-8")) or {}
        if not isinstance(boards, dict):
            raise ValueError("expected a mapping of source to boards")
    except (OSError, ValueError, yaml.YAMLError) as e:
        log.error("can't read %s: %s", args.sources, e)
        return 1
    return dump(boards, sys.stdout, args.only)


if __name__ == "__main__":
    sys.exit(main())
