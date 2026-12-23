"""Each source exposes NAME, parse(payload, board) -> list[posting dict] (pure), and either
url(board) for a single GET or fetch(session, board) -> payload for multi-request sources."""
from .. import http
from . import ashby, careers, carpet, greenhouse, hackernews, lever, simplify, workday

SOURCES = {m.NAME: m for m in (carpet, greenhouse, lever, ashby, simplify, workday, hackernews, careers)}


def fetch_payload(sess, source_mod, board: dict):
    if hasattr(source_mod, "fetch"):
        return source_mod.fetch(sess, board)
    return http.get_json(sess, source_mod.url(board))
