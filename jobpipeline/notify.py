"""Discord notifications via channel webhooks (one-way pushes; no bot process needed).

DISCORD_WEBHOOK_URL        new postings feed (can be muted on your phone)
DISCORD_ALERT_WEBHOOK_URL  matches, CAPTCHAs, breakage (keep phone notifications ON);
                           falls back to DISCORD_WEBHOOK_URL if unset
"""
import logging
import os
import time

import requests

log = logging.getLogger(__name__)
MAX_ITEMS_PER_MESSAGE = 10   # Discord allows 10 embeds per message
MAX_NEW_JOB_POSTS = 30       # above this (e.g. first crawl), send a summary instead
MAX_CONTENT = 2000           # Discord rejects longer messages outright
MAX_RATE_LIMIT_WAIT = 10.0   # seconds; Discord's per-channel limit clears in a few
ATTEMPTS = 3


def clip(s: str, limit: int) -> str:
    return s if len(s) <= limit else s[:limit - 3] + "..."


def _describe(e: requests.RequestException) -> str:
    """What went wrong, without the URL: webhook and heartbeat URLs are secrets."""
    status = f" (HTTP {e.response.status_code})" if e.response is not None else ""
    return type(e).__name__ + status


def _retry_after(r: requests.Response) -> float:
    try:
        return max(0.0, float(r.headers.get("Retry-After", 1)))
    except ValueError:
        return 1.0


def _post(payload: dict, channel: str = "feed") -> bool:
    """True if Discord accepted the message."""
    url = os.environ.get("DISCORD_WEBHOOK_URL")
    if channel == "alert":
        url = os.environ.get("DISCORD_ALERT_WEBHOOK_URL") or url
    if not url:
        log.info("no Discord webhook set; would have sent: %s", payload.get("content") or payload)
        return False
    if "content" in payload:
        payload = {**payload, "content": clip(payload["content"], MAX_CONTENT)}
    try:
        for i in range(ATTEMPTS):
            r = requests.post(url, json=payload, timeout=10)
            if r.status_code != 429 or i == ATTEMPTS - 1 or _retry_after(r) > MAX_RATE_LIMIT_WAIT:
                break
            time.sleep(_retry_after(r))
        r.raise_for_status()
        return True
    except requests.RequestException as e:   # notifications must never crash a service
        log.warning("Discord post failed: %s", _describe(e))
        return False


def alert(message: str) -> bool:
    return _post({"content": f":warning: {message}"}, "alert")


def match(row: dict) -> bool:
    return _post({"content": f":dart: Match {round(float(row['fit_score']))}%", "embeds": [{
        "title": f"{row['company_display']} · {row['title']}"[:256],
        "url": row["url"],
        "description": (row.get("fit_reasons") or "")[:1000],
    }]}, "alert")


def captcha(posting: dict, note: str | None) -> bool:
    live = os.environ.get("LIVE_BROWSER_URL", "(set LIVE_BROWSER_URL)")
    return _post({"content": (f":lock: CAPTCHA on {posting['company_display']} · {posting['title']}\n"
                              f"Solve it here: {live}\n{clip(note or '', 1000)}\n"
                              "Times out to needs_manual in 30 min.")}, "alert")


def new_jobs(rows: list[dict]) -> None:
    if not rows:
        return
    if len(rows) > MAX_NEW_JOB_POSTS:
        _post({"content": f"{len(rows)} new postings this run (too many to list)."})
        return
    for i in range(0, len(rows), MAX_ITEMS_PER_MESSAGE):
        chunk = rows[i:i + MAX_ITEMS_PER_MESSAGE]
        _post({"embeds": [{
            "title": f"{r['company_display']} · {r['title']}"[:256],
            "url": r["url"],
            "description": (r.get("location") or "")[:200],
        } for r in chunk]})


def heartbeat(env_var: str) -> None:
    """Ping an external dead-man's switch (e.g. healthchecks.io) so you hear about it
    when the host itself is down, which no in-process alert can report."""
    url = os.environ.get(env_var)
    if url:
        try:
            requests.get(url, timeout=10)
        except requests.RequestException as e:
            log.warning("heartbeat failed: %s", _describe(e))
