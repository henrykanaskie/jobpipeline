import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import requests

from jobpipeline import db, fulltext

PAGES = Path(__file__).parent / "fixtures" / "pages"


def page(name: str) -> str:
    return (PAGES / name).read_text()


class FakeResponse:
    def __init__(self, text="", url="https://jobs.example.com/1", ctype="text/html; charset=utf-8", status=200):
        self.text, self.url, self.status_code = text, url, status
        self.headers = {"content-type": ctype}
        self.encoding, self.closed = "utf-8", False

    def iter_content(self, size):
        data = self.text.encode()
        for i in range(0, len(data), size):
            yield data[i:i + size]

    def close(self):
        self.closed = True


@pytest.fixture
def serve(monkeypatch):
    """serve(resp) makes the next http.request return resp (or raise it); records calls."""
    calls, queue = [], []

    def fake_request(sess, method, url, **kw):
        calls.append((method, url, kw))
        r = queue.pop(0)
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setattr(fulltext.http, "request", fake_request)

    def push(r):
        queue.append(r)
        return calls
    return push


def test_extract_prefers_jsonld_over_page_chrome():
    text = fulltext.extract(page("jsonld.html"))
    assert text.startswith("We are looking for a backend engineer")
    assert text.endswith("Python\n\nPostgres") and "Home | Jobs" not in text and "Loading" not in text


def test_extract_main_content_without_scripts_or_chrome():
    text = fulltext.extract(page("main.html"))
    assert text.startswith("Data Engineer") and "Airflow" in text
    assert "analytics" not in text and "Log in" not in text and "Copyright" not in text


def test_extract_body_drops_nav_and_footer():
    text = fulltext.extract(page("body_only.html"))
    assert "Platform Engineer" in text and "Menu items" not in text and "Footer" not in text


def test_fetch_text_jsonld_page_with_apply_captcha_is_not_blocked(serve):
    calls = serve(FakeResponse(page("jsonld.html")))
    assert len(fulltext.fetch_text(None, "https://jobs.example.com/1")) >= fulltext.MIN_TEXT_CHARS
    assert calls[0][2]["timeout"] == fulltext.TIMEOUT and calls[0][2]["attempts"] == 2


@pytest.mark.parametrize("name", ["cf_challenge.html", "login.html"])
def test_fetch_text_challenge_and_login_pages_are_blocked(serve, name):
    serve(FakeResponse(page(name)))
    with pytest.raises(fulltext.Blocked):
        fulltext.fetch_text(None, "https://jobs.example.com/1")


def test_fetch_text_redirect_to_login_is_blocked(serve):
    serve(FakeResponse(page("main.html"), url="https://example.icims.com/jobs/login?redirect=1"))
    with pytest.raises(fulltext.Blocked, match="login"):
        fulltext.fetch_text(None, "https://example.icims.com/jobs/1/job")


def test_fetch_text_forbidden_is_blocked(serve):
    resp = requests.Response()
    resp.status_code = 403
    serve(requests.HTTPError(response=resp))
    with pytest.raises(fulltext.Blocked):
        fulltext.fetch_text(None, "https://jobs.example.com/1")


def test_fetch_text_js_only_and_non_html_give_nothing(serve):
    serve(FakeResponse(page("spa.html")))
    assert len(fulltext.fetch_text(None, "https://jobs.example.com/1")) < fulltext.MIN_TEXT_CHARS
    serve(FakeResponse("%PDF-1.4", ctype="application/pdf"))
    assert fulltext.fetch_text(None, "https://jobs.example.com/2.pdf") == ""


def test_lever_apply_links_fetch_the_posting_page(serve):
    calls = serve(FakeResponse(page("main.html")))
    fulltext.fetch_text(None, "https://jobs.lever.co/acme/abc-123/apply")
    assert calls[0][1] == "https://jobs.lever.co/acme/abc-123"


def test_rate_limiter_spaces_requests_per_host_and_overall():
    t, slept = [0.0], []

    def sleep(s):
        slept.append(round(s, 2))
        t[0] += s
    lim = fulltext.RateLimiter(per_host=5, overall=1, clock=lambda: t[0], sleep=sleep)
    lim.wait("https://a.com/1")                     # first: no wait
    lim.wait("https://b.com/1")                     # other host: overall gap only
    lim.wait("https://a.com/2")                     # same host: 5 s after the first a.com
    assert slept == [1, 4]


class FakeConn:
    def __init__(self, rows):
        self.rows, self.updates, self.committed = rows, [], False

    def execute(self, sql, params=()):
        if sql.lstrip().startswith("UPDATE"):
            self.updates.append((" ".join(sql.split()), params))
        return self

    def fetchall(self):
        return self.rows

    def commit(self):
        self.committed = True


def test_fill_missing_stores_text_only_on_success_and_stops_retrying_blocked(monkeypatch):
    results = {"https://ok/1": "x" * 300, "https://short/1": "tiny",
               "https://blocked/1": fulltext.Blocked("login"), "https://err/1": TimeoutError("slow")}

    def fake_fetch(sess, url, limiter):
        r = results[url]
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setattr(fulltext, "fetch_text", fake_fetch)
    conn = FakeConn([{"id": i, "url": u} for i, u in enumerate(results)])
    assert fulltext.fill_missing(conn) == 1 and conn.committed
    stored = [(params[0], "fulltext_attempts = 3" in sql) for sql, params in conn.updates]
    assert stored == [("x" * 300, False), (None, False), (None, True), (None, False)]


@pytest.mark.parametrize("title", ["Design Infrastructure Engineer", "Blog Intern", "Sign Installer",
                                   "Security Checkpoint Engineer"])
def test_job_titles_that_contain_login_words_are_not_blocked(title):
    html = f"<html><head><title>{title}</title></head><body>{'x ' * 200}</body></html>"
    fulltext.check_blocked("https://jobs.example.com/careers/auth-platform-engineer", html, fulltext._Page(html))


@pytest.mark.parametrize("url", ["https://acme.okta.com/app/x", "https://accounts.google.com/v3/x", "https://a.com/auth",
                                 "https://a.com/auth/start", "https://a.com/login.aspx", "https://a.com/session/new"])
def test_login_urls(url):
    assert fulltext._is_login_url(url)


@pytest.mark.parametrize("url", ["https://www.okta.com/company/careers/1", "https://careers.okta.com/1",
                                 "https://notokta.com/jobs/1", "https://a.com/careers/auth-platform-engineer",
                                 "https://a.com/login-systems-engineer"])
def test_not_login_urls(url):
    assert not fulltext._is_login_url(url)


def test_jsonld_description_beats_a_login_looking_address():
    html = page("jsonld.html")
    fulltext.check_blocked("https://a.com/auth/jobs/1", html, fulltext._Page(html))


def test_login_page_titles_are_still_blocked():
    for title in ["Sign In", "Log in to Acme", "Login | Acme", "Just a moment..."]:
        html = f"<title>{title}</title><body>hello</body>"
        with pytest.raises(fulltext.Blocked):
            fulltext.check_blocked("https://a.com/1", html, fulltext._Page(html))


@pytest.mark.parametrize("unit", ["<svg ", "<svg>", "<", "<p ", "<!--", "<script ", "<input ", "<title>", "<main>",
                                  "<script type='application/ld+json'>", "</", "<a href='", "&#"])
def test_hostile_markup_takes_linear_time(unit):
    html = "<body>" + unit * (400_000 // len(unit))
    start = time.monotonic()
    p = fulltext._Page(html)
    fulltext.extract(html, p)
    try:
        fulltext.check_blocked("https://a.com/1", html, p)
    except fulltext.Blocked:
        pass
    fulltext.html_to_text(html)
    assert time.monotonic() - start < 10


def test_unclosed_navigation_does_not_hide_the_page():
    assert "The job" in fulltext.extract("<body><nav>Menu<div>The job</div></body>")
    assert "Menu" not in fulltext.extract("<body><nav>Menu</nav><div>The job</div></body>")


@pytest.fixture
def local_site():
    """A real HTTP server on localhost; yields (base_url, requests seen)."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            try:
                self.wfile.write(b"<main>" + b"job " * 1_500_000)
            except OSError:      # the client had enough
                pass

        def log_message(self, *args):
            pass
    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}", seen
    httpd.shutdown()
    httpd.server_close()


def test_private_addresses_are_refused_before_connecting(local_site):
    base, seen = local_site
    with pytest.raises(fulltext.Blocked, match="private"):
        fulltext.fetch_text(fulltext.page_session(), base + "/1")
    assert seen == []


@pytest.mark.parametrize("ip, ok", [("10.0.0.5", False), ("172.18.0.2", False), ("169.254.169.254", False),
                                    ("100.100.1.1", False), ("::1", False), ("::ffff:10.0.0.5", False),
                                    ("93.184.216.34", True), ("2606:2800:220:1::1", True)])
def test_address_check(monkeypatch, ip, ok):
    monkeypatch.setattr(fulltext.socket, "getaddrinfo", lambda *a, **k: [(socket.AF_INET, 1, 6, "", (ip, 443))])
    monkeypatch.setattr(fulltext.HTTPAdapter, "send", lambda self, request, *a, **k: "sent")
    req = requests.Request("GET", "http://postgres:5432/x").prepare()
    if ok:
        assert fulltext.PublicOnlyAdapter().send(req) == "sent"
    else:
        with pytest.raises(fulltext.PrivateAddress):
            fulltext.PublicOnlyAdapter().send(req)


def test_download_stops_at_the_size_limit(local_site):
    base, _ = local_site
    text = fulltext.fetch_text(fulltext.http.session(), base + "/big")      # plain session: localhost allowed
    assert fulltext.MAX_HTML_BYTES * 0.9 < len(text) <= fulltext.MAX_HTML_BYTES


def _pending(conn, *urls):
    db.insert_postings(conn, [{"source": "s", "company": u, "company_display": u, "title": "SWE", "location": None,
                               "url": u, "full_text": None} for u in urls])
    conn.execute("UPDATE postings SET status = 'pending_score'")
    conn.commit()


def _row(conn, url):
    return conn.execute("SELECT full_text, fulltext_attempts AS n, fulltext_retry_at IS NOT NULL AS waits "
                        "FROM postings WHERE url = %s", (url,)).fetchone()


def test_text_the_database_refuses_does_not_stop_the_others(conn, monkeypatch):
    _pending(conn, "https://bad/1", "https://ok/1")
    monkeypatch.setattr(fulltext, "fetch_text", lambda s, url, lim: ("a\x00" if "bad" in url else "b") * 300)
    assert fulltext.fill_missing(conn) == 1
    assert _row(conn, "https://bad/1") == {"full_text": None, "n": 1, "waits": True}
    assert _row(conn, "https://ok/1")["full_text"] == "b" * 300


def test_nul_bytes_in_a_page_are_dropped():
    assert fulltext.extract("<main>a\x00b\x00 c</main>").replace("\ufffd", "") == "ab c"
    assert "\x00" not in fulltext.html_to_text("a\x00b")


def test_errors_wait_before_the_next_try_and_outages_are_free(conn, monkeypatch):
    def fetch(sess, url, limiter):
        if "js" in url:
            return "short"
        raise requests.ConnectionError("no route") if "down" in url else requests.ReadTimeout("slow")
    monkeypatch.setattr(fulltext, "fetch_text", fetch)
    _pending(conn, "https://down/1")
    for _ in range(3):
        fulltext.fill_missing(conn)
    assert _row(conn, "https://down/1") == {"full_text": None, "n": 0, "waits": True}
    _pending(conn, "https://err/1", "https://js/1")
    for _ in range(3):
        fulltext.fill_missing(conn)
    assert _row(conn, "https://err/1") == {"full_text": None, "n": 1, "waits": True}
    assert _row(conn, "https://js/1") == {"full_text": None, "n": 3, "waits": False}   # answered: nothing to wait for
    # a site still unreachable after a day uses up attempts, so its postings get scored in the end
    for _ in range(3):
        conn.execute("UPDATE postings SET fulltext_retry_at = NULL, first_seen_at = now() - interval '2 days'")
        fulltext.fill_missing(conn)
    assert _row(conn, "https://down/1")["n"] == 3


def test_dead_site_uses_up_attempts_when_others_answer(conn, monkeypatch):
    _pending(conn, "https://down/1", "https://ok/1", "https://badcert/1")

    def fetch(sess, url, limiter):
        if "ok" in url:
            return "x" * 300
        raise requests.exceptions.SSLError("expired") if "badcert" in url else requests.ConnectionError("no such host")
    monkeypatch.setattr(fulltext, "fetch_text", fetch)
    assert fulltext.fill_missing(conn) == 1
    assert _row(conn, "https://down/1")["n"] == 1 and _row(conn, "https://badcert/1")["n"] == 1


def test_a_pass_stops_when_nothing_can_be_reached(conn, monkeypatch):
    _pending(conn, *(f"https://down{i}/1" for i in range(10)))
    tried = []

    def fetch(sess, url, limiter):
        tried.append(url)
        raise requests.ConnectTimeout("no route")
    monkeypatch.setattr(fulltext, "fetch_text", fetch)
    fulltext.fill_missing(conn)
    assert len(tried) == fulltext.MAX_UNREACHABLE
    fulltext.fill_missing(conn)
    assert len(set(tried)) == 10            # the first ones wait; the others get their turn


def test_icon_titles_are_not_the_page_title():
    icon = "<svg><title>Sign in</title></svg>"
    for html in (f"<title>\nEngineer | X Inc.\n</title><body>{icon}</body>", f"{icon}<title>Engineer</title>"):
        p = fulltext._Page(html)
        assert p.title().startswith("Engineer") and "Sign" not in p.title()
        fulltext.check_blocked("https://a.com/1", html, p)


def test_host_that_changes_its_dns_answer_is_refused(local_site, monkeypatch):
    base, seen = local_site
    port, real, answers = int(base.rsplit(":", 1)[1]), socket.getaddrinfo, ["93.184.216.34"]

    def resolve(host, *a, **k):          # public for the check, localhost for the connection
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (answers.pop(), port))] if answers \
            else real("127.0.0.1", port, type=socket.SOCK_STREAM)
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    with pytest.raises(fulltext.Blocked, match="private"):
        fulltext.fetch_text(fulltext.page_session(), f"http://rebind.example:{port}/1")
    assert answers == [] and seen == []
