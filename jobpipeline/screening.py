"""Screening Service.

Every SCREEN_INTERVAL seconds:
  0. applications in captcha_wait for 30+ min           -> needs_manual
  1. postings from companies you applied to lately     -> skipped_applied (undone if the
                                                           application is never submitted)
  2. postings failing the keyword pre-filter            -> filtered_out
  3. the rest                                           -> pending_score
  4. fetch descriptions missing from the source feed
  5. ask the resume service for a fit score             -> screened, or tailoring if >= threshold
  6. poll the resume service for finished tailoring     -> tailored / tailor_failed

Stages 5-6 run only when RESUME_SERVICE_URL is set. If the service is down, rate-limited or
rejects our token, postings stay where they are and scoring is retried with a growing delay.
"""
import argparse
import logging
import os
import time
from pathlib import Path

from . import config, db, fulltext, notify, prefilter, resume_client

log = logging.getLogger("screening")


REOPEN_DAYS = 30        # older postings stay hidden when an application falls through or preferences change


def skip_applied(conn) -> int:
    reopened = conn.execute(
        f"""UPDATE postings p SET status = 'new' WHERE p.status = 'skipped_applied'
              AND p.first_seen_at > now() - make_interval(days => %s) AND NOT {db.APPLIED}""", (REOPEN_DAYS,)).rowcount
    cur = conn.execute(
        f"""UPDATE postings p SET status = 'skipped_applied'
            WHERE p.status IN ('new', 'pending_score') AND {db.APPLIED}""")
    conn.commit()
    if reopened:
        log.info("%d postings back in play: their company's application wasn't submitted", reopened)
    return cur.rowcount


_last_prefs: dict | None = None


def apply_prefilter(conn, prefs: dict) -> tuple[int, int]:
    """New postings go to pending_score or filtered_out. After an edit to the preferences (and on
    start), recent filtered_out postings are checked again too."""
    global _last_prefs
    rows = conn.execute("SELECT id, title, location FROM postings WHERE status = 'new'").fetchall()
    if prefs != _last_prefs:
        again = conn.execute("""SELECT id, title, location FROM postings WHERE status = 'filtered_out'
                                  AND first_seen_at > now() - make_interval(days => %s)""", (REOPEN_DAYS,)).fetchall()
        rows += [r for r in again if prefilter.passes(r["title"], r["location"], prefs)]
        _last_prefs = prefs
    keep, drop = [], []
    for r in rows:
        (keep if prefilter.passes(r["title"], r["location"], prefs) else drop).append(r["id"])
    with conn.cursor() as cur:
        cur.execute("UPDATE postings SET status = 'pending_score' WHERE id = ANY(%s)", (keep,))
        cur.execute("UPDATE postings SET status = 'filtered_out' WHERE id = ANY(%s)", (drop,))
    conn.commit()
    return len(keep), len(drop)


CAPTCHA_TIMEOUT_MINUTES = 30


def expire_captchas(conn) -> int:
    """Applications stuck on a CAPTCHA for 30+ min are handed back to you."""
    cur = conn.execute(
        """UPDATE applications SET status = 'needs_manual', updated_at = now()
           WHERE status = 'captcha_wait'
             AND captcha_started_at < now() - make_interval(mins => %s)""",
        (CAPTCHA_TIMEOUT_MINUTES,))
    conn.commit()
    return cur.rowcount


MATCH_THRESHOLD = float(os.environ.get("MATCH_THRESHOLD", "75"))
SCORE_DAILY_LIMIT = int(os.environ.get("SCORE_DAILY_LIMIT", "300"))
TAILOR_TIMEOUT_HOURS = 24
MAX_JOB_ERRORS = 3                # per pass; one job's 5xx doesn't stop the others, a run of them does
BATCH = 20
OUTAGE_ALERT_SECONDS = 30 * 60
SCORE_BACKOFF_MAX = 15 * 60       # longest pause between /score tries while the service is failing
JOB_BACKOFF_MAX_MINUTES = 4 * 60  # longest pause for one posting that keeps failing on its own

_score_failures = 0               # consecutive failed /score calls, for the backoff
_score_resume_at = 0.0            # time.monotonic() before which /score is not called


def _score_calls_today(conn) -> int:
    return conn.execute("SELECT count(*) AS n FROM score_calls WHERE called_at > now() - interval '24 hours'"
                        ).fetchone()["n"]


def _score_unavailable(conn, p: dict, call_id: int, e: resume_client.Unavailable) -> None:
    """A failed call is not a score: give the daily cap its slot back, and back off instead."""
    global _score_failures, _score_resume_at
    conn.execute("DELETE FROM score_calls WHERE id = %s", (call_id,))
    if isinstance(e, resume_client.JobError):
        conn.execute(
            """UPDATE postings SET score_failures = score_failures + 1,
                   score_retry_at = now() + make_interval(mins => LEAST(%s, power(2, LEAST(score_failures, 10))::int))
               WHERE id = %s""", (JOB_BACKOFF_MAX_MINUTES, p["id"]))
    conn.commit()
    _score_failures += 1
    delay = min(60 * 2 ** min(_score_failures - 1, 10), SCORE_BACKOFF_MAX)
    _score_resume_at = time.monotonic() + delay
    log.warning("/score unavailable, next try in %d s: %s", delay, e)


def score_pending(conn) -> int:
    global _score_failures
    if time.monotonic() < _score_resume_at:
        return 0
    budget = min(BATCH, SCORE_DAILY_LIMIT - _score_calls_today(conn))
    if budget <= 0:
        return 0
    rows = conn.execute(
        """SELECT * FROM postings WHERE status = 'pending_score'
             AND (full_text IS NOT NULL OR fulltext_attempts >= %s)
             AND (score_retry_at IS NULL OR score_retry_at <= now())
           ORDER BY first_seen_at LIMIT %s""", (fulltext.MAX_ATTEMPTS, budget)).fetchall()
    done, refused = 0, []
    for p in rows:
        # Recorded before the call so a crash mid-call still counts against the cap.
        call_id = conn.execute("INSERT INTO score_calls DEFAULT VALUES RETURNING id").fetchone()["id"]
        conn.commit()
        try:
            score, reasons = resume_client.score(p)
        except resume_client.Unavailable as e:
            _score_unavailable(conn, p, call_id, e)
            break
        except resume_client.Rejected as e:
            _score_failures = 0
            refused.append(e)
            conn.execute("UPDATE postings SET status = 'screened', fit_reasons = %s, scored_at = now() "
                         "WHERE id = %s", (f"score rejected: {e}", p["id"]))
            conn.commit()
            continue
        _score_failures = 0
        p = {**p, "fit_score": score, "fit_reasons": reasons}
        is_match = score >= MATCH_THRESHOLD
        conn.execute(
            """UPDATE postings SET fit_score = %s, fit_reasons = %s, scored_at = now(), status = %s,
                   tailor_requested_at = NULL
               WHERE id = %s""",
            (score, reasons, "tailoring" if is_match else "screened", p["id"]))
        conn.commit()
        if is_match:
            notify.match(p)
            send_tailor_request(conn, p)
        done += 1
    if refused:
        notify.alert(f"Resume service gave no score for {len(refused)} posting(s); last reason: {refused[-1]}")
    return done


def send_tailor_request(conn, p: dict) -> resume_client.Unavailable | None:
    """Ask the resume service to tailor. If it is unavailable tailor_requested_at stays NULL and
    poll_tailoring re-sends it next loop (the score is kept; no second /score call).
    Returns that error, or None once the service has answered."""
    try:
        resume_client.request_tailoring(p)
    except resume_client.Unavailable as e:
        log.warning("tailor request failed, will retry: %s", e)
        return e
    except resume_client.Rejected as e:
        conn.execute("UPDATE postings SET status = 'tailor_failed', tailor_error = %s WHERE id = %s",
                     (str(e), p["id"]))
        conn.commit()
        notify.alert(f"Resume service refused to tailor {p['company_display']} · {p['title']}: {e}")
        return None
    conn.execute("UPDATE postings SET tailor_requested_at = now() WHERE id = %s", (p["id"],))
    conn.commit()
    return None


def poll_tailoring(conn) -> int:
    # Random order, so jobs that always fail can't keep the ones behind them from being reached.
    errors, failing = 0, []
    for p in conn.execute("SELECT * FROM postings WHERE status = 'tailoring' AND tailor_requested_at IS NULL "
                          "ORDER BY random() LIMIT %s", (BATCH,)).fetchall():
        if e := send_tailor_request(conn, p):
            if not isinstance(e, resume_client.JobError):
                # The whole service is down, busy or misconfigured: no job is to blame.
                conn.execute("UPDATE postings SET tailor_failing_since = NULL WHERE status = 'tailoring'")
                conn.commit()
                break
            failing.append(p["id"])
            conn.execute("UPDATE postings SET tailor_failing_since = COALESCE(tailor_failing_since, now()) "
                         "WHERE id = %s", (p["id"],))
            conn.commit()
            if len(failing) >= MAX_JOB_ERRORS:
                break
    rows = conn.execute("SELECT * FROM postings WHERE status = 'tailoring' AND tailor_requested_at IS NOT NULL "
                        "ORDER BY random() LIMIT %s", (BATCH,)).fetchall()
    finished = 0
    for p in rows:
        try:
            st = resume_client.tailoring_status(str(p["id"]))
        except resume_client.Unavailable as e:
            log.warning("resume service unavailable for status, retrying next loop: %s", e)
            errors += 1
            if not isinstance(e, resume_client.JobError) or errors >= MAX_JOB_ERRORS:
                break
            continue
        except resume_client.Rejected as e:
            st = {"status": "failed", "error": str(e)}
        state = st.get("status")
        if state == "done" and st.get("resume_path"):
            conn.execute("UPDATE postings SET status = 'tailored', resume_path = %s, tailor_summary = %s "
                         "WHERE id = %s", (st["resume_path"], st.get("summary"), p["id"]))
            notify.alert(f"Tailored resume ready: {p['company_display']} · {p['title']} -> {st['resume_path']}")
        elif state == "failed" or (state == "done" and not st.get("resume_path")):
            err = st.get("error") or "service reported done without resume_path"
            conn.execute("UPDATE postings SET status = 'tailor_failed', tailor_error = %s WHERE id = %s",
                         (err, p["id"]))
            notify.alert(f"Tailoring failed for {p['company_display']} · {p['title']}: {err}")
        else:
            continue
        conn.commit()
        finished += 1
    # Never fail silently: anything stuck for a day is surfaced. A request that was never accepted
    # counts from its first 5xx or timeout. While the service is off or busy the matches are kept.
    stuck = conn.execute(
        """UPDATE postings SET status = 'tailor_failed', tailor_error = 'timed out waiting for resume service'
           WHERE status = 'tailoring'
             AND (tailor_requested_at < now() - make_interval(hours => %(h)s)
                  OR (id = ANY(%(failing)s) AND tailor_failing_since < now() - make_interval(hours => %(h)s)))
           RETURNING company_display, title""", {"h": TAILOR_TIMEOUT_HOURS, "failing": failing}).fetchall()
    conn.commit()
    for p in stuck:
        notify.alert(f"Tailoring timed out after {TAILOR_TIMEOUT_HOURS}h: {p['company_display']} · {p['title']}")
    return finished + len(stuck)


BACKUP_MAX_AGE_HOURS = 36
BACKUP_GRACE_SECONDS = 60 * 60      # time for the first backup of a new install to appear
_started = time.monotonic()
_backup_alerted = False


def check_backups() -> None:
    """Alert once when the newest dump in BACKUP_DIR is too old (scripts/backup.sh failing or not running)."""
    global _backup_alerted
    if not (folder := os.environ.get("BACKUP_DIR")):
        return
    newest = max((f.stat().st_mtime for f in Path(folder).glob("jobs-*.sql.gz")), default=None)
    if newest is None:
        stale = time.monotonic() - _started > BACKUP_GRACE_SECONDS
    else:
        stale = time.time() - newest > BACKUP_MAX_AGE_HOURS * 3600
    if stale and not _backup_alerted:
        notify.alert(f"No database backup in the last {BACKUP_MAX_AGE_HOURS} hours: check `docker compose logs backup`."
                     if newest else "No database backup exists: check `docker compose logs backup`.")
    _backup_alerted = stale


def screen_once(conn) -> dict:
    try:
        check_backups()
    except OSError as e:
        log.warning("can't check the backups: %s", e)
    expired = expire_captchas(conn)
    if expired:
        notify.alert(f"{expired} application(s) timed out on CAPTCHA -> needs_manual")
    skipped = skip_applied(conn)
    kept, dropped = apply_prefilter(conn, config.load("preferences.yaml"))
    stats = {"captcha_expired": expired, "skipped_applied": skipped, "pending_score": kept,
             "filtered_out": dropped, "fulltext_fetched": fulltext.fill_missing(conn)}
    if resume_client.configured():
        stats["scored"] = score_pending(conn)
        stats["tailoring_finished"] = poll_tailoring(conn)
        rc = resume_client
        for endpoint in rc.config_errors.keys() - rc.config_alerted:
            notify.alert(f"Resume service answered {rc.config_errors[endpoint]} to {endpoint}: check "
                         "RESUME_SERVICE_URL and RESUME_SERVICE_TOKEN. Affected postings are kept and retried.")
            rc.config_alerted.add(endpoint)
        # Up to the last failure, not to now: one failure followed by nothing to send is no outage.
        down = {e for e, since in rc.down_since.items() if rc.last_failure[e] - since > OUTAGE_ALERT_SECONDS}
        if new := down - rc.outage_alerted:
            notify.alert(f"Resume service failing or rate-limited for 30+ min on {', '.join(sorted(new))}; "
                         "that work is paused and will be retried.")
            rc.outage_alerted |= new
    return stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    interval = int(os.environ.get("SCREEN_INTERVAL", "60"))
    with db.connect() as conn:
        db.migrate(conn)
        while True:
            stats = screen_once(conn)
            notify.heartbeat("HEARTBEAT_URL_SCREENING")
            if any(stats.values()):
                log.info("screened: %s", stats)
            if args.once:
                return
            time.sleep(interval)


if __name__ == "__main__":
    main()
