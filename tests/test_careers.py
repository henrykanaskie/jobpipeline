import http.server
import json
import socket
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
import requests

from jobpipeline.sources import SOURCES, careers

FIXTURES = Path(__file__).parent / "fixtures" / "careers"
BOARD = {"token": "acme", "company": "Acme, Inc.", "url": "https://acme.com/careers"}
NOW = datetime(2026, 12, 22, tzinfo=timezone.utc)


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text()


def ld(*nodes) -> str:
    return f'<script type="application/ld+json">{json.dumps(list(nodes))}</script>'


def job(**kw) -> dict:
    return {"@type": "JobPosting", "title": "Engineer", "description": "Do things",
            "url": "https://acme.com/careers/1", **kw}


class FakeResponse:
    def __init__(self, status, body, headers):
        self.status_code, self.body = status, body.encode() if isinstance(body, str) else body
        self.headers = requests.structures.CaseInsensitiveDict(headers)

    def iter_content(self, n):
        for i in range(0, len(self.body), n):
            yield self.body[i:i + n]

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)

    def json(self):
        return json.loads(self.body)

    def close(self):
        pass


class FakeSession:
    """routes: url -> html, (status, body, headers), or an exception. Unknown URLs are 404."""
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def request(self, method, url, **kw):
        self.calls.append(url)
        r = self.routes.get(url, (404, "", {}))
        if isinstance(r, Exception):
            raise r
        if isinstance(r, str):
            r = (200, r, {"content-type": "text/html; charset=utf-8"})
        return FakeResponse(*r)


@pytest.fixture
def web(monkeypatch):
    """web(routes) -> FakeSession used for pages. Every host resolves to a public address."""
    clock = [1000.0]
    monkeypatch.setattr(careers.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(careers.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    monkeypatch.setattr(careers.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("93.184.216.34", 443))])

    def make(routes):
        sess = FakeSession(routes)
        sess.clock = clock
        monkeypatch.setattr(careers, "_session", lambda: sess)
        return sess
    return make


def crawl(sess, **board):
    b = {**BOARD, **board}
    return careers.parse(careers.fetch(sess, b), b, now=NOW)


def test_registered():
    assert SOURCES["careers"] is careers


# --- robots.txt ---

def test_robots_disallow_stops_before_the_page(web):
    sess = web({"https://acme.com/robots.txt": "User-agent: *\nDisallow: /careers",
                BOARD["url"]: fixture("listing.html")})
    with pytest.raises(careers.CareersError, match="robots.txt disallows"):
        crawl(sess)
    assert sess.calls == ["https://acme.com/robots.txt"]


def test_robots_group_for_our_agent_wins(web):
    sess = web({"https://acme.com/robots.txt": "User-agent: *\nDisallow: /\n\nUser-agent: jobpipeline-crawler\nAllow: /",
                BOARD["url"]: ld(job())})
    assert len(crawl(sess)) == 1


@pytest.mark.parametrize("robots, allowed", [
    ((404, "", {}), True), ((410, "", {}), True), ((200, "", {}), True),
    ((401, "", {}), False), ((403, "", {}), False), ((429, "", {}), False), ((500, "", {}), False),
    ((503, "", {}), False), (requests.ConnectionError("down"), False), (requests.Timeout("slow"), False),
    ((302, "", {"location": "https://acme.com/robots.txt"}), False)])     # redirect loop
def test_robots_status(web, robots, allowed):
    sess = web({"https://acme.com/robots.txt": robots, BOARD["url"]: ld(job())})
    if allowed:
        assert len(crawl(sess)) == 1
    else:
        with pytest.raises(careers.CareersError, match="robots.txt"):
            crawl(sess)
        assert BOARD["url"] not in sess.calls


def test_robots_longest_rule_wins(web):
    sess = web({"https://acme.com/robots.txt": "User-agent: *\nAllow: /\nDisallow: /careers/private\n",
                BOARD["url"]: '<a href="/careers/private/engineer-1">Engineer</a>' + ld(job())})
    assert len(crawl(sess)) == 1
    assert "https://acme.com/careers/private/engineer-1" not in sess.calls


def test_delays_and_crawl_delay(web):
    routes = {BOARD["url"]: fixture("listing.html"),
              "https://acme.com/careers/backend-engineer-12": fixture("job_jsonld.html"),
              "https://acme.com/careers/data-analyst-13": fixture("job_plain.html")}
    sess = web(routes)
    crawl(sess)
    assert sess.clock[0] - 1000 == careers.DELAY * (len(sess.calls) - 1)
    sess = web({**routes, "https://acme.com/robots.txt": "User-agent: *\nCrawl-delay: 10"})
    start = sess.clock[0]
    crawl(sess)
    assert sess.clock[0] - start == 10 * (len(sess.calls) - 1)
    sess = web({**routes, "https://acme.com/robots.txt": "User-agent: *\nCrawl-delay: 3600"})
    with pytest.raises(careers.CareersError, match="3600 s"):
        crawl(sess)


# --- addresses and scope ---

@pytest.mark.parametrize("addr", [
    "127.0.0.1", "10.0.0.5", "172.16.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1", "0.0.0.0",
    "224.0.0.1", "::1", "::", "fe80::1%en0", "fc00::1", "::ffff:127.0.0.1", "64:ff9b::7f00:1", "2002:7f00:1::"])
def test_private_addresses_refused(monkeypatch, addr):
    monkeypatch.setattr(careers.socket, "getaddrinfo",
                        lambda *a, **k: [(2, 1, 6, "", ("93.184.216.34", 443)), (2, 1, 6, "", (addr, 443))])
    with pytest.raises(careers.Refused, match="not a public address"):
        careers.check_url("https://acme.com/careers")


def test_public_addresses_pass():
    for addr in ("93.184.216.34", "2606:4700::1111", "64:ff9b::808:808"):
        careers.check_ip(addr)


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://acme.com/x", "https://user:pw@acme.com/",
                                 "https:///x", "https://[bad/x", "https://acme.com:99999/"])
def test_bad_urls_refused(url):
    with pytest.raises(careers.Refused):
        careers.check_url(url)


def test_redirect_to_private_address_refused(web, monkeypatch):
    sess = web({BOARD["url"]: (302, "", {"location": "http://intra.acme.com/admin"})})
    monkeypatch.setattr(careers.socket, "getaddrinfo", lambda host, *a, **k: [
        (2, 1, 6, "", ("10.0.0.5" if host == "intra.acme.com" else "93.184.216.34", 443))])
    with pytest.raises(careers.CareersError, match="intra.acme.com.*not a public address"):
        crawl(sess)
    assert not any("intra" in c for c in sess.calls)


def test_connection_checks_the_peer_it_actually_reached(monkeypatch):
    """DNS rebinding: check_url saw a public address, the connection lands on loopback."""
    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass
    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/"
    try:
        with pytest.raises(careers.Refused):
            careers._session().get(url, timeout=5)
        assert hits == []
        monkeypatch.setattr(careers, "check_ip", lambda addr: None)      # the adapter itself works
        assert careers._session().get(url, timeout=5).status_code == 200
    finally:
        server.shutdown()


def test_off_site_redirect_refused(web):
    sess = web({BOARD["url"]: (301, "", {"location": "https://other.com/jobs"})})
    with pytest.raises(careers.CareersError, match="redirects off the company's site"):
        crawl(sess)
    assert "https://other.com/jobs" not in sess.calls


def test_site_of():
    assert careers.site_of("careers.acme.com") == careers.site_of("www.acme.com") == "acme.com"
    assert careers.site_of("www.acme.co.uk") == "acme.co.uk"
    assert careers.site_of("acme.github.io") != careers.site_of("evil.github.io")


# --- ATS boards ---

@pytest.mark.parametrize("url, board", [
    ("https://boards.greenhouse.io/acme/jobs/123", ("greenhouse", "acme")),
    ("https://job-boards.greenhouse.io/acme", ("greenhouse", "acme")),
    ("https://boards.greenhouse.io/embed/job_board/js?for=acme", ("greenhouse", "acme")),
    ("https://boards.greenhouse.io/embed/job_app?for=acme&token=9", ("greenhouse", "acme")),
    ("https://boards-api.greenhouse.io/v1/boards/acme/jobs", ("greenhouse", "acme")),
    ("https://jobs.lever.co/acme/ab-12/apply", ("lever", "acme")),
    ("https://api.lever.co/v0/postings/acme?mode=json", ("lever", "acme")),
    ("https://jobs.ashbyhq.com/acme/embed?version=2", ("ashby", "acme")),
    ("https://api.ashbyhq.com/posting-api/job-board/acme", ("ashby", "acme")),
    ("https://boards.greenhouse.io/embed/job_board/js", None), ("https://jobs.lever.co/", None),
    ("https://jobs.lever.co/../x", None), ("https://jobs.lever.co.evil.com/acme", None),
    ("https://greenhouse.io/acme", None), ("https://[bad", None)])
def test_board_in_url(url, board):
    assert careers.board_in_url(url) == board


def test_board_in_html():
    find = careers.board_in_html
    assert find('<iframe src="https://boards.greenhouse.io/embed/job_board?x=1&amp;for=acme"></iframe>') == ("greenhouse", "acme")
    assert find('<script>load("https:\\/\\/jobs.ashbyhq.com\\/acme\\/embed")</script>') == ("ashby", "acme")
    assert find("<a href='https://jobs.lever.co/partner'>x</a>" + "<a href='https://jobs.lever.co/acme/1'>x</a>" * 2) == ("lever", "acme")
    assert find('<a href="https://notjobs.lever.co/acme">x</a>') is None


GREENHOUSE = "https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true"
GH_JOBS = (200, json.dumps({"jobs": [
    {"title": "Engineer", "absolute_url": f"https://boards.greenhouse.io/acme/jobs/{i}", "content": "Hi"}
    for i in range(3)]}), {"content-type": "application/json"})


def test_linked_board_is_read_through_its_source(web):
    sess = web({BOARD["url"]: '<a href="/company/open">See open roles</a>',
                "https://acme.com/company/open": '<div id="grnhse_app"></div><script src="https://boards.greenhouse.io/embed/job_board/js?for=acme"></script>',
                GREENHOUSE: GH_JOBS})
    out = crawl(sess)
    assert [p["source"] for p in out] == ["careers/greenhouse"] * 3 and out[0]["company_display"] == "Acme, Inc."
    assert len(crawl(sess, max_postings=2)) == 2


def test_redirect_to_a_board_and_board_url_itself(web):
    sess = web({BOARD["url"]: (302, "", {"location": "https://boards.greenhouse.io/acme"}), GREENHOUSE: GH_JOBS})
    assert len(crawl(sess)) == 3
    assert len(crawl(sess, url="https://boards.greenhouse.io/acme")) == 3
    assert "https://boards.greenhouse.io/acme" not in sess.calls


def test_dead_board_falls_back_to_the_page(web):
    sess = web({BOARD["url"]: '<a href="https://boards.greenhouse.io/acme">Old</a>' + ld(job())})
    assert [p["source"] for p in crawl(sess)] == ["careers"]


def test_empty_board_is_an_error(web):
    sess = web({BOARD["url"]: '<a href="https://boards.greenhouse.io/acme">Jobs</a>', GREENHOUSE: (200, '{"jobs": []}', {})})
    with pytest.raises(careers.CareersError, match="has no jobs"):
        crawl(sess)


def test_other_ats_only_for_the_linked_tenant(web):
    ats = "https://acme.recruitee.com"
    sess = web({BOARD["url"]: f'<a href="{ats}/o/engineer">Engineer</a>',
                f"{ats}/o/engineer": '<a href="https://rival.recruitee.com/o/x">x</a>' + ld(job(url=f"{ats}/o/engineer"))})
    assert [p["url"] for p in crawl(sess)] == [f"{ats}/o/engineer"]
    assert not any("rival" in c for c in sess.calls)


def test_workday_link_is_reported(web):
    sess = web({BOARD["url"]: '<a href="https://acme.wd5.myworkdayjobs.com/Ext">Jobs</a>'})
    with pytest.raises(careers.CareersError, match="use the workday source"):
        crawl(sess)


# --- reading jobs ---

def test_follows_job_links(web):
    sess = web({BOARD["url"]: fixture("listing.html"),
                "https://acme.com/careers/backend-engineer-12": fixture("job_jsonld.html"),
                "https://acme.com/careers/data-analyst-13": fixture("job_plain.html"),
                "https://acme.com/careers/engineering": "<h1>Engineering</h1>"})
    a, b = crawl(sess)
    assert a == {"source": "careers", "company": "acme", "company_display": "Acme, Inc.",
                 "title": "Backend Engineer & Tinkerer", "location": "Remote (USA); Austin, TX, US; Berlin",
                 "url": "https://acme.com/careers/backend-engineer-12", "full_text": "Build APIs.\n\nPython"}
    assert b["title"] == "Data Analyst" and b["location"] is None
    assert b["full_text"].startswith("Data Analyst") and "Copyright" not in b["full_text"]
    assert sess.calls == ["https://acme.com/robots.txt", "https://acme.com/careers",
                          "https://acme.com/careers/backend-engineer-12",
                          "https://acme.com/careers/data-analyst-13", "https://acme.com/careers/engineering"]


def test_malformed_records_are_skipped():
    html = "".join([
        '<script type="application/ld+json">{not json</script>',
        '<script type="application/ld+json">' + "[" * 100_000 + "</script>",
        ld(job(title=None), job(title={"x": 1}), job(title="Bad", url="https://[bad/1"), "text", None, 7,
           job(title="Odd", jobLocation=[None, 5, {"address": [1]}], description=["x"], validThrough=12,
               url="https://acme.com/careers/2"),
           job(title="Script", url="javascript:alert(1)")),
        ld({"@type": "ItemList", "itemListElement": [{"item": job(title="Nested", url="/careers/3")}]})])
    out = careers.parse({"pages": [{"url": BOARD["url"], "html": html, "job_link": False}]}, BOARD, now=NOW)
    assert [(p["title"], p["url"]) for p in out] == [
        ("Bad", "https://acme.com/careers"), ("Odd", "https://acme.com/careers/2"),
        ("Script", "https://acme.com/careers"), ("Nested", "https://acme.com/careers/3")]


def test_expired_jobs_dropped_and_all_expired_is_an_error():
    def parse(*nodes):
        return careers.parse({"pages": [{"url": BOARD["url"], "html": ld(*nodes), "job_link": False}]}, BOARD, now=NOW)
    old, today = job(validThrough="2026-12-01T00:00:00Z"), job(title="Today", validThrough="2026-12-22")
    assert [p["title"] for p in parse(old, today)] == ["Today"]
    with pytest.raises(careers.CareersError, match="no jobs found"):
        parse(old)


def test_caps(web):
    links = "".join(f'<a href="/careers/engineer-{i}">Engineer {i}</a>' for i in range(50))
    routes = {f"https://acme.com/careers/engineer-{i}": ld(job(url=f"/careers/engineer-{i}")) for i in range(50)}
    sess = web({BOARD["url"]: links, **routes})
    assert len(crawl(sess, max_pages=5)) == 4 and len(sess.calls) == 6      # plus robots.txt
    sess = web({BOARD["url"]: links, **routes})
    assert len(crawl(sess, max_postings=3)) == 3 and len(sess.calls) == 5


def test_page_bytes_capped(web, monkeypatch):
    monkeypatch.setattr(careers, "MAX_PAGE_BYTES", 40_000)
    sess = web({BOARD["url"]: ld(job()) + "x" * 1_000_000})
    assert len(careers.fetch(sess, BOARD)["pages"][0]["html"]) == 40_000


def test_gives_up_on_a_failing_site(web):
    links = "".join(f'<a href="/careers/engineer-{i}">Engineer {i}</a>' for i in range(20))
    sess = web({BOARD["url"]: links})
    with pytest.raises(careers.CareersError, match="HTTP 404"):
        crawl(sess)
    assert len(sess.calls) == 2 + careers.MAX_FAILURES


# --- logins and challenges ---

@pytest.mark.parametrize("reply", [
    (403, "", {}), (401, "", {}), (429, "", {}), "<title>Just a moment...</title>", "<title>Sign in | Acme</title>",
    "<script>window._cf_chl_opt={}</script>", '<input type="password">',
    (302, "", {"location": "https://acme.com/login?next=/careers"}),
    (200, "%PDF", {"content-type": "application/pdf"})])
def test_gated_pages_are_reported_not_retried(web, reply):
    sess = web({BOARD["url"]: reply})
    with pytest.raises(careers.CareersError, match="login|challenge|HTTP 4|not HTML"):
        crawl(sess)
    assert len(sess.calls) == 2


def test_not_a_login_page():
    for html in ("<title>Design Infrastructure Engineer</title>", "<title>Blog Intern</title>",
                 fixture("job_jsonld.html"), '<input type="password"><p>' + "Real content. " * 200):
        careers.check_gate(careers.Page(html), html)
    assert careers.classify("https://acme.com/careers/auth-platform-engineer", "", BOARD["url"]) == "job"


@pytest.mark.parametrize("bad", ["<", "<p ", "<svg ", "<a href='x'>", "<!--", "<h1>", "&lt;p ", "jobs.lever.co/"])
def test_hostile_markup_is_linear(bad):
    html = bad * (400_000 // len(bad))
    start = time.process_time()   # CPU time, so a busy machine cannot fail this
    careers.check_gate(careers.Page(html), html)
    careers.board_in_html(html)
    careers._html_text(html)
    assert time.process_time() - start < 5
