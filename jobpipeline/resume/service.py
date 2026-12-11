"""Resume service HTTP API (contract: docs/resume-service.md).

    python -m jobpipeline.resume.service [--host 0.0.0.0] [--port 8800]

POST /score            synchronous fit score (cheap model)
POST /tailor           queue a tailored resume; idempotent on job_id
GET  /tailor/{job_id}  queued | running | done | failed
GET  /health           spend today, budget, queue depth

The AI is whatever the user connects (see llm.py): their logged-in Claude Code or Codex CLI,
or a model on their own machine. Scoring and tailoring can use different ones. No API key.
A background thread works the tailoring queue one job at a time, so tailoring never blocks
scoring. Usage-limit waits and a signed-out CLI push the job back onto the queue with a delay;
they never turn into failures. Anything that can't be finished ends as `failed` with an `error`.

RESUMES_DIR   where PDFs are written (default ./resumes); resume_path is reported as resumes/YYYY-MM/...
RESUME_SERVICE_TOKEN  if set, every request must send `Authorization: Bearer <token>`
"""
import argparse
import hmac
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .. import db
from . import llm, profile, render, tailor

log = logging.getLogger("resume.service")

RESUMES_DIR = Path(os.environ.get("RESUMES_DIR") or Path(__file__).resolve().parents[2] / "resumes")
BUSY_RETRY_MINUTES = 5
MAX_ATTEMPTS = 3          # for unexpected errors; usage-limit waits are not attempts
JOB_FIELDS = ("job_id", "company", "title", "url")


def _err(status: int, msg: str) -> JSONResponse:
    return JSONResponse({"error": msg}, status_code=status)


def _valid_job(body) -> str | None:
    if not isinstance(body, dict):
        return "body must be a JSON object"
    missing = [k for k in JOB_FIELDS if not isinstance(body.get(k), str) or not body[k].strip()]
    return f"missing or empty: {', '.join(missing)}" if missing else None


# ------------------------------------------------------------------------------- queue (DB) ops

def enqueue(conn, job: dict) -> dict:
    row = conn.execute(
        """INSERT INTO tailor_jobs (job_id, job) VALUES (%s, %s)
           ON CONFLICT (job_id) DO UPDATE SET job_id = EXCLUDED.job_id   -- no-op, so RETURNING works
           RETURNING *""", (job["job_id"], Jsonb(job))).fetchone()
    conn.commit()
    return row


def claim(conn) -> dict | None:
    row = conn.execute(
        """UPDATE tailor_jobs SET status = 'running', updated_at = now()
           WHERE job_id = (SELECT job_id FROM tailor_jobs
                           WHERE status = 'queued' AND not_before <= now()
                           ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1)
           RETURNING *""").fetchone()
    conn.commit()
    return row


def recover(conn) -> int:
    """Jobs left `running` by a crash or restart go back on the queue."""
    n = conn.execute("UPDATE tailor_jobs SET status = 'queued', updated_at = now() "
                     "WHERE status = 'running'").rowcount
    conn.commit()
    return n


def _set(conn, job_id: str, **cols) -> None:
    sets = ", ".join(f"{k} = %({k})s" for k in cols)
    conn.execute(f"UPDATE tailor_jobs SET {sets}, updated_at = now() WHERE job_id = %(job_id)s",
                 {**cols, "job_id": job_id})
    conn.commit()


def _requeue_later(conn, job_id: str, minutes: float, **cols) -> None:
    params = {"job_id": job_id, "secs": minutes * 60, **cols}
    extra = "".join(f", {k} = %({k})s" for k in cols)
    conn.execute("UPDATE tailor_jobs SET status = 'queued', not_before = now() + make_interval(secs => %(secs)s), "
                 f"updated_at = now(){extra} WHERE job_id = %(job_id)s", params)
    conn.commit()


def output_path(job: dict, now: datetime | None = None) -> tuple[str, Path]:
    """-> (resume_path as reported, file path on disk)."""
    month = (now or datetime.now(timezone.utc)).strftime("%Y-%m")
    name = f"{render.slug(job['company'], 30)}-{render.slug(job['title'], 40)}-{job['job_id'][:8]}.pdf"
    return f"resumes/{month}/{name}", RESUMES_DIR / month / name


def process(conn, row: dict, load_profile=profile.load) -> str:
    """Tailor one claimed job and record the result. -> final status written."""
    job, job_id = row["job"], row["job_id"]
    try:
        prof = load_profile()
        if prof.empty:
            _set(conn, job_id, status="failed", error="data/profile.md has no facts yet; fill it in and re-run")
            return "failed"
        resume = tailor.tailor(conn, prof, job)
        rel, path = output_path(job)
        render.pdf(resume, prof.contact, path)
        path.with_suffix(".md").write_text(render.markdown(resume, prof.contact))
        _set(conn, job_id, status="done", resume_path=rel, summary=resume.get("summary") or "", error=None)
        log.info("tailored %s -> %s", job_id, rel)
        return "done"
    except (llm.Busy, llm.NotConnected) as e:
        # Waiting out a usage limit, or for you to sign the CLI back in. Not the job's fault, so
        # it doesn't use an attempt; Screening's 24 h timeout still surfaces a wait that never ends.
        (log.info if isinstance(e, llm.Busy) else log.error)(
            "tailoring %s waits %d min: %s", job_id, BUSY_RETRY_MINUTES, e)
        _requeue_later(conn, job_id, BUSY_RETRY_MINUTES, error=str(e))
        return "queued"
    except (llm.ModelError, tailor.Unverifiable) as e:
        _set(conn, job_id, status="failed", error=str(e))
        return "failed"
    except Exception as e:                                  # bug, bad config, disk full, ...
        log.exception("tailoring %s raised", job_id)
        conn.rollback()
        attempts = row["attempts"] + 1
        msg = f"{type(e).__name__}: {e}"
        if attempts >= MAX_ATTEMPTS:
            _set(conn, job_id, status="failed", attempts=attempts, error=f"gave up after {attempts} attempts: {msg}")
            return "failed"
        _requeue_later(conn, job_id, 2 ** attempts, attempts=attempts, error=msg)
        return "queued"


def worker(stop: threading.Event, poll_seconds: float = 5) -> None:
    conn = None
    while not stop.is_set():
        try:
            if conn is None or conn.closed:
                conn = db.connect()
                if n := recover(conn):
                    log.info("re-queued %d job(s) left running", n)
            row = claim(conn)
            if row is None:
                stop.wait(poll_seconds)
                continue
            process(conn, row)
        except psycopg.OperationalError as e:
            log.warning("database unavailable, retrying: %s", e)
            conn = None
            stop.wait(poll_seconds)


# ------------------------------------------------------------------------------------- HTTP

async def score_route(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except ValueError:
        return _err(400, "body is not JSON")
    if problem := _valid_job(body):
        return _err(422, problem)
    return await run_in_threadpool(_score_sync, body)


def _score_sync(job: dict) -> JSONResponse:
    prof = profile.load()
    if prof.empty:
        # 503, not 4xx: the posting is fine, the service isn't ready. Screening retries and alerts.
        return _err(503, "data/profile.md has no facts yet")
    with db.connect() as conn:
        try:
            s, reasons = tailor.score(conn, prof, job)
        except llm.Busy as e:
            return _err(429, str(e))
        except llm.NotConnected as e:
            # 503, not 4xx: the posting is fine; the AI CLI needs signing in. Screening retries and alerts.
            log.error("/score: %s", e)
            return _err(503, str(e))
        except llm.ModelError as e:
            return _err(422, str(e))
        except llm.CliError as e:
            log.warning("/score: CLI failed: %s", e)
            return _err(502, str(e))
    return JSONResponse({"fit_score": s, "reasons": reasons})


async def tailor_route(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except ValueError:
        return _err(400, "body is not JSON")
    if problem := _valid_job(body):
        return _err(422, problem)

    def go():
        with db.connect() as conn:
            row = enqueue(conn, body)
        return JSONResponse({"status": row["status"]}, status_code=202)
    return await run_in_threadpool(go)


async def status_route(request: Request) -> JSONResponse:
    job_id = request.path_params["job_id"]

    def go():
        with db.connect() as conn:
            row = conn.execute("SELECT * FROM tailor_jobs WHERE job_id = %s", (job_id,)).fetchone()
        if row is None:
            return _err(404, f"no tailoring job {job_id}")
        out = {"status": row["status"]}
        for k in ("resume_path", "summary", "error"):
            if row[k]:
                out[k] = row[k]
        return JSONResponse(out)
    return await run_in_threadpool(go)


def _safe(f):
    try:
        return f()
    except llm.NotConnected as e:
        return f"not configured: {e}"


async def health_route(request: Request) -> JSONResponse:

    def go():
        with db.connect() as conn:
            q = conn.execute("SELECT status, count(*) AS n FROM tailor_jobs GROUP BY status").fetchall()
            return JSONResponse({"ok": True, "profile_facts": len(profile.load().facts),
                                 "score_ai": _safe(lambda: f"{llm.backend('score')}:{llm.score_model()}"),
                                 "tailor_ai": _safe(lambda: f"{llm.backend('tailor')}:{llm.tailor_model()}"),
                                 "ai_calls_24h": llm.calls_today(conn),
                                 "ai_call_limit_24h": llm.daily_limit(),
                                 "tailor_jobs": {r["status"]: r["n"] for r in q}})
    return await run_in_threadpool(go)


class BearerAuth(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        token = os.environ.get("RESUME_SERVICE_TOKEN")
        if token and request.url.path != "/health":
            sent = request.headers.get("authorization", "")
            if not hmac.compare_digest(sent.encode(), f"Bearer {token}".encode()):
                return _err(401, "missing or wrong bearer token")
        return await call_next(request)


def create_app() -> Starlette:
    return Starlette(routes=[
        Route("/score", score_route, methods=["POST"]),
        Route("/tailor", tailor_route, methods=["POST"]),
        Route("/tailor/{job_id}", status_route, methods=["GET"]),
        Route("/health", health_route, methods=["GET"]),
    ], middleware=[Middleware(BearerAuth)])


def main():
    import uvicorn
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8800)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    with db.connect() as conn:
        db.migrate(conn)
    stop = threading.Event()
    threading.Thread(target=worker, args=(stop,), daemon=True, name="tailor-worker").start()
    try:
        uvicorn.run(create_app(), host=args.host, port=args.port)
    finally:
        stop.set()
        time.sleep(0.1)


if __name__ == "__main__":
    main()
