"""The resume client and screening loop against a real HTTP server on localhost, so status codes
and malformed bodies go through the actual client. Most tests need TEST_DATABASE_URL."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from jobpipeline import db, resume_client, screening


class FakeService:
    """`reply(method, path, body) -> (status, body)`; dicts are sent as JSON, strings as is."""
    def __init__(self):
        self.reply = lambda method, path, body: (200, {"fit_score": 10, "reasons": "ok"})
        self.calls, self.alerts = [], []

    def count(self, path):
        return sum(p.startswith(path) for _, p in self.calls)


@pytest.fixture
def service(monkeypatch):
    svc = FakeService()

    class Handler(BaseHTTPRequestHandler):
        def _handle(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            svc.calls.append((self.command, self.path))
            status, body = svc.reply(self.command, self.path, json.loads(raw) if raw else None)
            data = (body if isinstance(body, str) else json.dumps(body)).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        do_GET = do_POST = _handle

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    monkeypatch.setenv("RESUME_SERVICE_URL", f"http://127.0.0.1:{httpd.server_port}")
    monkeypatch.setenv("RESUME_SERVICE_TOKEN", "test-token")
    monkeypatch.setattr(resume_client, "down_since", {})
    monkeypatch.setattr(resume_client, "last_failure", {})
    monkeypatch.setattr(resume_client, "outage_alerted", set())
    monkeypatch.setattr(resume_client, "config_errors", {})
    monkeypatch.setattr(resume_client, "config_alerted", set())
    monkeypatch.setattr(screening, "_score_failures", 0)
    monkeypatch.setattr(screening, "_score_resume_at", 0.0)
    monkeypatch.setattr(screening.notify, "alert", svc.alerts.append)
    monkeypatch.setattr(screening.notify, "match", lambda p: None)
    yield svc
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
def clock(monkeypatch):
    """Controls screening's backoff clock."""
    now = {"t": 1000.0}
    monkeypatch.setattr(screening.time, "monotonic", lambda: now["t"])
    return now


def _add(conn, n, status="pending_score"):
    db.insert_postings(conn, [
        {"source": "greenhouse", "company": f"c{i}", "company_display": f"C{i}", "title": "Software Engineer",
         "location": "Remote", "url": f"https://a/{i}", "full_text": "x" * 300} for i in range(n)])
    conn.execute("UPDATE postings SET status = %s", (status,))
    conn.commit()


def _statuses(conn):
    return {r["url"][-1]: r["status"] for r in conn.execute("SELECT url, status FROM postings").fetchall()}


def _score_calls(conn):
    return conn.execute("SELECT count(*) AS n FROM score_calls").fetchone()["n"]


@pytest.mark.parametrize("failure", [(429, "wait"), (503, "down"), (500, "boom"), (200, "<html>proxy</html>")])
def test_failed_calls_are_free_and_back_off(conn, service, clock, failure):
    _add(conn, 3)
    service.reply = lambda *a: failure
    for _ in range(12 * 60):                    # 12 hours of one-minute loops
        screening.score_pending(conn)
        clock["t"] += 60
    assert service.count("/score") <= 12 * 4 + 5            # settles at one try per 15 min
    assert _score_calls(conn) == 0
    assert set(_statuses(conn).values()) == {"pending_score"}

    service.reply = lambda *a: (200, {"fit_score": 10})
    conn.execute("UPDATE postings SET score_retry_at = NULL")
    clock["t"] += screening.SCORE_BACKOFF_MAX
    assert screening.score_pending(conn) == 3


def test_connection_refused_is_unavailable_and_free(conn, service, monkeypatch):
    _add(conn, 1)
    monkeypatch.setenv("RESUME_SERVICE_URL", "http://127.0.0.1:1")
    assert screening.score_pending(conn) == 0
    assert _score_calls(conn) == 0 and _statuses(conn) == {"0": "pending_score"}


def test_one_failing_posting_does_not_hold_up_the_others(conn, service, clock):
    _add(conn, 3)
    service.reply = lambda m, path, body: (500, "boom") if body["company"] == "C0" else (200, {"fit_score": 10})
    for _ in range(3):
        screening.score_pending(conn)
        clock["t"] += 60
    assert _statuses(conn) == {"0": "pending_score", "1": "screened", "2": "screened"}
    assert service.count("/score") == 3         # C0 once, then it waits its own turn


@pytest.mark.parametrize("body", [{"fit_score": None}, {}, [], None, {"fit_score": "high"}, {"fit_score": True},
                                  {"fit_score": [1]}, {"fit_score": 101}, {"fit_score": float("nan")}])
def test_unusable_score_is_a_refusal_not_a_crash(conn, service, body):
    _add(conn, 2)
    service.reply = lambda m, path, b: (200, body if b["company"] == "C0" else {"fit_score": 10, "reasons": "a\x00b"})
    screening.screen_once(conn)
    rows = conn.execute("SELECT status, fit_score FROM postings ORDER BY url").fetchall()
    assert [r["status"] for r in rows] == ["screened", "screened"]
    assert rows[0]["fit_score"] is None and rows[1]["fit_score"] == 10
    assert len(service.alerts) == 1 and "no score for 1" in service.alerts[0]


@pytest.mark.parametrize("code", [401, 403, 404, 405])
def test_wrong_token_or_url_keeps_postings_and_alerts_once(conn, service, clock, code):
    _add(conn, 25)
    service.reply = lambda *a: (code, "no")
    for _ in range(5):
        screening.screen_once(conn)
        clock["t"] += screening.SCORE_BACKOFF_MAX
    assert set(_statuses(conn).values()) == {"pending_score"}
    assert service.count("/score") == 5         # stops at the first one each time
    assert _score_calls(conn) == 0
    assert len(service.alerts) == 1 and f"HTTP {code}" in service.alerts[0] and "test-token" not in service.alerts[0]

    service.reply = lambda *a: (200, {"fit_score": 10})
    assert screening.score_pending(conn) == 20
    assert resume_client.config_errors == {}


def test_wrong_token_does_not_fail_tailoring(conn, service):
    _add(conn, 2, "tailoring")
    conn.execute("UPDATE postings SET tailor_requested_at = now() WHERE url = 'https://a/1'")
    conn.commit()
    service.reply = lambda *a: (401, "no")
    screening.poll_tailoring(conn)
    assert set(_statuses(conn).values()) == {"tailoring"}


def test_ordinary_refusal_still_applies_to_the_job(conn, service):
    _add(conn, 1)
    service.reply = lambda *a: (422, "unsupported\x00")
    screening.score_pending(conn)
    assert _statuses(conn) == {"0": "screened"} and _score_calls(conn) == 1


def test_tailor_accepts_empty_body_and_unknown_job_fails(conn, service):
    _add(conn, 1, "tailoring")
    service.reply = lambda m, path, b: (202, "") if m == "POST" else (404, "unknown job")
    screening.poll_tailoring(conn)
    assert _statuses(conn) == {"0": "tailor_failed"}


@pytest.mark.parametrize("body", ["not json", [], None, {}, {"status": ["done"]}])
def test_malformed_tailor_status_does_not_crash_or_block(conn, service, body):
    _add(conn, 2, "tailoring")
    conn.execute("UPDATE postings SET tailor_requested_at = now() - (CASE WHEN url = 'https://a/0' "
                 "THEN interval '2 hours' ELSE interval '1 hour' END)")
    conn.commit()
    bad = str(conn.execute("SELECT id FROM postings WHERE url = 'https://a/0'").fetchone()["id"])
    service.reply = lambda m, path, b: (200, body if bad in path else
                                        {"status": "done", "resume_path": "r.pdf", "summary": {"changed": 1}})
    assert screening.poll_tailoring(conn) == 1
    assert _statuses(conn) == {"0": "tailoring", "1": "tailored"}


def _set_requested(conn):
    conn.execute("UPDATE postings SET tailor_requested_at = now()")
    conn.commit()


def test_rate_limited_scoring_alerts_even_while_tailoring_works(conn, service, clock):
    _add(conn, 2)
    conn.execute("UPDATE postings SET status = 'tailoring', tailor_requested_at = now() WHERE url = 'https://a/1'")
    conn.commit()
    service.reply = lambda m, path, b: (429, "wait") if path == "/score" else (200, {"status": "running"})
    screening.screen_once(conn)
    assert service.alerts == [] and list(resume_client.down_since) == ["POST /score"]
    resume_client.down_since["POST /score"] -= screening.OUTAGE_ALERT_SECONDS + 1
    screening.screen_once(conn)
    screening.screen_once(conn)
    assert len(service.alerts) == 1 and "POST /score" in service.alerts[0]
    service.reply = lambda *a: (200, {"fit_score": 10})
    clock["t"] += screening.SCORE_BACKOFF_MAX
    screening.screen_once(conn)
    assert resume_client.down_since == {} and resume_client.outage_alerted == set()


def test_a_job_whose_status_always_fails_does_not_block_the_others(conn, service):
    _add(conn, 4, "tailoring")
    _set_requested(conn)
    bad = str(conn.execute("SELECT id FROM postings WHERE url = 'https://a/0'").fetchone()["id"])
    service.reply = lambda m, path, b: (500, "boom") if bad in path else (200, {"status": "done", "resume_path": "r"})
    assert screening.poll_tailoring(conn) == 3
    assert _statuses(conn) == {"0": "tailoring", "1": "tailored", "2": "tailored", "3": "tailored"}


@pytest.mark.parametrize("requested, answer, calls", [(True, 500, 3), (True, 503, 1), (False, 500, 3), (False, 429, 1)])
def test_failing_tailor_calls_stop_the_pass(conn, service, requested, answer, calls):
    _add(conn, 6, "tailoring")
    if requested:
        _set_requested(conn)
    service.reply = lambda *a: (answer, "no")
    screening.poll_tailoring(conn)
    assert service.count("/tailor") == calls and set(_statuses(conn).values()) == {"tailoring"}


def test_tailor_request_that_keeps_failing_times_out(conn, service):
    _add(conn, 2, "tailoring")

    def a_day_passes():
        conn.execute("UPDATE postings SET scored_at = now() - interval '3 days', "
                     "tailor_failing_since = tailor_failing_since - interval '25 hours'")
        conn.commit()
    only_c0_fails = lambda m, path, b: (500, "boom") if (b or {}).get("company") == "C0" else (202, {})
    a_day_passes()
    service.reply = lambda *a: (500, "starting")         # first error long after the score
    screening.poll_tailoring(conn)
    a_day_passes()
    service.reply = lambda *a: (503, "off")              # whole service off: matches are kept
    screening.poll_tailoring(conn)
    service.reply = only_c0_fails
    screening.poll_tailoring(conn)
    assert set(_statuses(conn).values()) == {"tailoring"}
    a_day_passes()
    screening.poll_tailoring(conn)
    assert _statuses(conn) == {"0": "tailor_failed", "1": "tailoring"}
    assert len(service.alerts) == 1 and "C0" in service.alerts[0]


def test_one_failure_with_nothing_left_to_send_is_not_an_outage(conn, service):
    _add(conn, 1)
    service.reply = lambda *a: (429, "wait")
    screening.screen_once(conn)
    conn.execute("UPDATE postings SET status = 'skipped_applied'")
    conn.commit()
    resume_client.down_since["POST /score"] -= 2 * screening.OUTAGE_ALERT_SECONDS
    resume_client.last_failure["POST /score"] -= 2 * screening.OUTAGE_ALERT_SECONDS
    screening.screen_once(conn)
    assert service.alerts == []
