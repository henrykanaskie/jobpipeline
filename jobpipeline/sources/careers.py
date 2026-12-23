"""Company career pages, for companies without a board on a supported ATS.

board = {"token": "acme", "company": "Acme", "url": "https://acme.com/careers",
         "max_postings": 100,     # optional
         "max_pages": 30}         # optional; page requests per crawl, at most 150

In order: a Greenhouse, Lever or Ashby board the page links to or embeds is read through that
source's API; else schema.org JobPosting data (JSON-LD) on the page; else likely job links are
followed and read the same way, falling back to the heading and text of a page that looks
like a job.

Limits: obeys robots.txt, one request per host every DELAY seconds (longer if robots.txt asks),
http(s) only, public addresses only (checked on every redirect and again on connect), and only
the company's own domain or the ATS it links to. Logins and bot challenges are skipped, never
worked around. No JavaScript is run. Finding no jobs is an error, so the crawler alerts.
"""
import html as htmllib
import ipaddress
import json
import logging
import re
import socket
import time
from collections import Counter, deque
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import parse_qs, urldefrag, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import requests
import urllib3
from requests.adapters import HTTPAdapter

from .. import http
from ..normalize import normalize_url
from . import ashby, greenhouse, lever
from ._common import each, posting

NAME = "careers"
log = logging.getLogger(__name__)

DEFAULT_MAX_POSTINGS = 100
DEFAULT_MAX_PAGES = 30
HARD_MAX_PAGES = 150
MAX_DEPTH = 2                 # start page -> listing or category page -> job page
MAX_REDIRECTS = 5
MAX_FAILURES = 3              # failed pages in a row before giving up on the site
MAX_LINKS = 2000              # links read per page
MAX_PAGE_BYTES = 2_000_000
MAX_TOTAL_BYTES = 30_000_000
MAX_ROBOTS_BYTES = 500_000
MAX_TEXT_CHARS = 50_000
MIN_TEXT_CHARS = 200          # a page without JSON-LD needs this much text to count as a job
GATE_TEXT_CHARS = 2000        # login and challenge pages are short; longer pages are content
TIMEOUT = (10, 15)            # connect, read (seconds)
PAGE_SECONDS = 30             # whole body, so a slow drip can't hold the crawl
DELAY = 2.0                   # seconds between requests to one host
MAX_CRAWL_DELAY = 30          # a site asking for more than this is skipped


class CareersError(Exception):
    pass


class Refused(CareersError):
    """We won't fetch this URL, or the site won't serve it to us."""


class Disallowed(Refused):
    """robots.txt says no. No page request was made."""


class FoundBoard(Exception):
    """A redirect led to a supported ATS board."""


# --- addresses ---------------------------------------------------------------

_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def check_ip(addr: str) -> None:
    ip = ipaddress.ip_address(addr.split("%")[0])
    if ip.version == 6:       # look inside addresses that carry an IPv4 one
        if ip in _NAT64:
            ip = ipaddress.ip_address(int(ip) & 0xFFFFFFFF)
        else:
            ip = ip.ipv4_mapped or ip.sixtofour or ip
    if not ip.is_global or ip.is_multicast:
        raise Refused(f"{addr} is not a public address")


def check_url(url: str) -> None:
    """Raise Refused unless url is plain http(s) and its host resolves only to public addresses."""
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError as e:
        raise Refused(f"bad URL {url[:200]!r}: {e}") from None
    if parts.scheme not in ("http", "https") or not host or parts.username is not None:
        raise Refused(f"not a plain http(s) URL: {url[:200]!r}")
    try:
        infos = socket.getaddrinfo(host, port or parts.scheme, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as e:
        raise Refused(f"can't resolve {host}: {e}") from None
    for info in infos:
        try:
            check_ip(info[4][0])
        except Refused as e:
            raise Refused(f"{host}: {e}") from None


class _CheckPeer:
    """DNS can answer differently between check_url and the connection, so check the address
    actually connected to, before anything is sent."""
    def _new_conn(self):
        sock = super()._new_conn()
        try:
            check_ip(sock.getpeername()[0])
        except BaseException:
            sock.close()
            raise
        return sock


class _HTTPConn(_CheckPeer, urllib3.connection.HTTPConnection):
    pass


class _HTTPSConn(_CheckPeer, urllib3.connection.HTTPSConnection):
    pass


class _HTTPPool(urllib3.HTTPConnectionPool):
    ConnectionCls = _HTTPConn


class _HTTPSPool(urllib3.HTTPSConnectionPool):
    ConnectionCls = _HTTPSConn


class _PublicOnly(HTTPAdapter):
    def init_poolmanager(self, *args, **kw):
        super().init_poolmanager(*args, **kw)
        self.poolmanager.pool_classes_by_scheme = {"http": _HTTPPool, "https": _HTTPSPool}


def _session() -> requests.Session:
    s = http.session()
    s.trust_env = False       # no proxy (it would hide the peer address) and no .netrc logins
    s.mount("http://", _PublicOnly())
    s.mount("https://", _PublicOnly())
    return s


# --- HTML --------------------------------------------------------------------

_BLOCK = {"p", "br", "li", "ul", "ol", "div", "section", "tr", "table", "h1", "h2", "h3", "h4", "h5", "h6"}
_SKIP = {"script", "style", "noscript", "svg", "template", "nav", "header", "footer", "form"}


def _tidy(chunks: list[str]) -> str:
    lines = [" ".join(line.split()) for line in "".join(chunks).split("\n")]
    out = []
    for line in lines:
        if line or (out and out[-1]):
            out.append(line)
    return "\n".join(out).strip()


class Page(HTMLParser):
    """One pass over a page: links, JSON-LD blocks, title, first h1, text, password fields."""

    def __init__(self, html: str):
        super().__init__(convert_charrefs=True)
        self.base = ""
        self.links: list[tuple[str, str]] = []       # (href, link text)
        self.ld_json: list[str] = []
        self.has_password = False
        self._title, self._h1, self._body, self._main = [], [], [], []
        self._depth: Counter = Counter()
        self._link: list[str] | None = None
        self._href = ""
        self._h1_done = False
        try:
            self.feed(html)
            self.close()
        except Exception as e:                       # keep whatever was read before the bad markup
            log.debug("HTML parser stopped early: %s", e)
        self._end_link()
        self.title = " ".join("".join(self._title).split())
        self.h1 = " ".join("".join(self._h1).split())
        main = _tidy(self._main)
        self.text = main if len(main) >= MIN_TEXT_CHARS else _tidy(self._body)

    def _end_link(self):
        if self._link is not None and len(self.links) < MAX_LINKS:
            self.links.append((self._href, " ".join("".join(self._link).split())[:300]))
        self._link = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "a":
            self._end_link()
            if a.get("href"):
                self._href, self._link = a["href"].strip(), []
        elif tag == "base" and not self.base:
            self.base = a.get("href") or ""
        elif tag == "input" and (a.get("type") or "").lower() == "password":
            self.has_password = True
        elif tag == "script" and (a.get("type") or "").split(";")[0].strip().lower() == "application/ld+json":
            self.ld_json.append("")
            self._depth["ld"] = 1
        if tag in _SKIP or tag in ("title", "h1", "main", "article"):
            self._depth[tag] += 1
        self._break(tag)

    def handle_endtag(self, tag):
        if tag == "a":
            self._end_link()
        if tag == "script":
            self._depth["ld"] = 0
        if tag == "h1" and self._h1:
            self._h1_done = True
        if self._depth[tag] > 0:
            self._depth[tag] -= 1
        self._break(tag)

    def _break(self, tag):
        if tag in _BLOCK:
            self._body.append("\n")
            self._main.append("\n")

    def handle_data(self, data):
        d = self._depth
        if d["ld"]:
            self.ld_json[-1] += data
            return
        if d["title"]:
            if not d["svg"]:
                self._title.append(data)
            return
        if d["script"] or d["style"]:
            return
        if self._link is not None:
            self._link.append(data)
        if d["h1"] and not self._h1_done:
            self._h1.append(data)
        if any(d[t] for t in _SKIP):
            return
        self._body.append(data)
        if d["main"] or d["article"]:
            self._main.append(data)


def _html_text(raw) -> str | None:
    """Plain text of an HTML description. Not normalize.html_to_text: its patterns are quadratic
    on hostile input, and these pages can be anyone's."""
    if not isinstance(raw, str):
        return None
    if "<" not in raw and "&lt;" in raw:
        raw = htmllib.unescape(raw)
    return Page(raw).text[:MAX_TEXT_CHARS] or None


def job_nodes(page: Page) -> list[dict]:
    """Every schema.org JobPosting in the page's JSON-LD, however deeply it is nested."""
    out = []
    for block in page.ld_json:
        block = block.strip().removeprefix("<!--").removesuffix("-->").strip()
        try:
            todo = [json.loads(block, strict=False)]
        except (ValueError, RecursionError):
            continue
        while todo:
            node = todo.pop()
            if isinstance(node, list):
                todo += reversed(node)
            elif isinstance(node, dict):
                types = node.get("@type")
                types = types if isinstance(types, list) else [types]
                if any(isinstance(t, str) and t.rsplit("/", 1)[-1] == "JobPosting" for t in types):
                    out.append(node)
                else:
                    todo += reversed(node.values())
    return out


# --- supported ATS boards ----------------------------------------------------

_ATS = {m.NAME: m for m in (greenhouse, lever, ashby)}
_BOARD_HOSTS = {
    "boards.greenhouse.io": "greenhouse", "job-boards.greenhouse.io": "greenhouse",
    "boards.eu.greenhouse.io": "greenhouse", "job-boards.eu.greenhouse.io": "greenhouse",
    "boards-api.greenhouse.io": "greenhouse",
    "jobs.lever.co": "lever", "api.lever.co": "lever",
    "jobs.ashbyhq.com": "ashby", "api.ashbyhq.com": "ashby",
}
_API_PREFIX = {"boards-api.greenhouse.io": ["v1", "boards"], "api.lever.co": ["v0", "postings"],
               "api.ashbyhq.com": ["posting-api", "job-board"]}
_TOKEN = re.compile(r"[A-Za-z0-9][\w.%-]{0,99}", re.A)
_NOT_TOKENS = {"embed", "api", "static", "assets", "js", "css", "robots.txt", "favicon.ico"}
_URL_END = re.compile(r"[\s\"'`<>\\)}\]]")


def board_in_url(url: str) -> tuple[str, str] | None:
    """'https://jobs.lever.co/acme/123' -> ('lever', 'acme')."""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return None
    if host not in _BOARD_HOSTS:
        return None
    segs = [s for s in parts.path.split("/") if s]
    if prefix := _API_PREFIX.get(host):
        if segs[:2] != prefix:
            return None
        segs = segs[2:]
    if segs[:1] == ["embed"]:
        segs = parse_qs(parts.query).get("for", [])
    if not segs or segs[0] in _NOT_TOKENS or not _TOKEN.fullmatch(segs[0]):
        return None
    return _BOARD_HOSTS[host], segs[0]


def board_in_html(html: str) -> tuple[str, str] | None:
    """The board mentioned most in links, iframes, or script code; the first one on a tie."""
    html = html.replace("\\/", "/").replace("\\u0026", "&").replace("&amp;", "&")
    found: Counter = Counter()
    for host in _BOARD_HOSTS:
        at = html.find(host + "/")
        while at != -1:
            if at == 0 or not (html[at - 1].isalnum() or html[at - 1] in "-."):
                tail = html[at:at + 300]
                end = _URL_END.search(tail)
                if board := board_in_url("https://" + (tail[:end.start()] if end else tail)):
                    found[board] += 1
            at = html.find(host + "/", at + len(host))
    if len(found) > 1:
        log.info("several ATS boards on the page, using the most linked: %s", dict(found))
    return found.most_common(1)[0][0] if found else None


# --- which links to follow ---------------------------------------------------

# Other ATS: followed only for the tenant the company's own page links to.
_TENANT_IN_PATH = {"apply.workable.com", "jobs.smartrecruiters.com", "careers.smartrecruiters.com",
                   "jobs.eu.lever.co", "ats.rippling.com", "jobs.jobvite.com",
                   "boards.eu.greenhouse.io", "job-boards.eu.greenhouse.io"}
_TENANT_IN_HOST = (".recruitee.com", ".bamboohr.com", ".teamtailor.com", ".breezy.hr", ".icims.com",
                   ".jobs.personio.de", ".jobs.personio.com", ".pinpointhq.com", ".applytojob.com")
_WORKDAY = (".myworkdayjobs.com", ".myworkdaysite.com")
# Second-level labels under which a site has a third: acme.co.uk, acme.github.io.
_SECOND_LEVEL = {"co", "com", "org", "net", "ac", "gov", "edu"}
_SHARED_HOSTS = {"github.io", "gitlab.io", "notion.site", "webflow.io", "vercel.app", "netlify.app",
                 "wixsite.com", "squarespace.com", "wordpress.com", "herokuapp.com", "pages.dev",
                 "web.app", "framer.website", "myshopify.com"}

_JOB_WORDS = {"careers", "career", "jobs", "job", "positions", "position", "openings", "opening",
              "open-positions", "open-roles", "open-jobs", "job-openings", "current-openings",
              "job-board", "vacancies", "vacancy", "roles", "role", "opportunities", "join-us",
              "join", "work-with-us", "hiring"}
_NOT_JOBS = {"benefits", "perks", "culture", "life", "faq", "faqs", "values", "diversity", "about",
             "privacy", "privacy-policy", "terms", "cookies", "blog", "news", "feed", "rss", "events", "stories",
             "login", "log-in", "signin", "sign-in", "register", "signup", "sign-up", "account",
             "apply", "alerts", "job-alerts", "talent-community", "contact", "accessibility"}
_LOGIN_SEGS = {"login", "log-in", "signin", "sign-in", "sign_in", "sso"}
_FILES = (".pdf", ".doc", ".docx", ".zip", ".png", ".jpg", ".jpeg", ".svg", ".gif", ".ics", ".xml", ".rss")
_LIST_VERBS = {"open", "all", "view", "see", "current", "browse", "search", "explore"}
_LIST_NOUNS = {"jobs", "roles", "positions", "openings", "opportunities", "vacancies"}
_JOB_PARAMS = {"gh_jid", "jobid", "job_id", "job", "jid", "jobreq"}
_PAGE_PARAMS = {"page", "p", "pg", "offset", "start"}
# Singular on purpose: a heading that says "Engineers" is a category, not a job.
_ROLE = re.compile(
    r"\b(engineer|developer|scientist|analyst|designer|researcher|architect|manager|director|"
    r"programmer|administrator|technician|specialist|consultant|coordinator|associate|assistant|"
    r"representative|recruiter|accountant|counsel|attorney|writer|editor|operator|intern|"
    r"internship|apprentice|executive|officer|lead|head of|sre|swe|nurse|therapist|teacher|"
    r"driver|machinist|mechanic|strategist|planner|supervisor|buyer|producer)\b", re.I)


def site_of(host: str) -> str:
    """Roughly the registrable domain: careers.acme.com -> acme.com, www.acme.co.uk -> acme.co.uk."""
    labels = host.lower().rstrip(".").split(".")
    n = 2
    if len(labels) > 2 and ((len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVEL)
                            or ".".join(labels[-2:]) in _SHARED_HOSTS):
        n = 3
    return ".".join(labels[-n:])


def _segments(url: str) -> list[str]:
    return [s for s in urlsplit(url).path.lower().split("/") if s]


def tenant_of(url: str) -> tuple[str, str] | None:
    """The company's corner of an ATS we have no source for, or None if it isn't one."""
    host = (urlsplit(url).hostname or "").lower()
    if host.endswith(_TENANT_IN_HOST) and not host.startswith("www."):
        return host, ""
    segs = _segments(url)
    return (host, segs[0]) if host in _TENANT_IN_PATH and segs else None


def classify(url: str, text: str, listing_url: str) -> str | None:
    """'listing', 'job' or None for a link found on listing_url."""
    segs, parts = _segments(url), urlsplit(url)
    if not segs or segs[-1].endswith(_FILES) or segs[-1] in _NOT_JOBS or _LOGIN_SEGS & set(segs):
        return None
    params = {k.lower() for k in parse_qs(parts.query)}
    if params & _JOB_PARAMS:
        return "job"
    here = _segments(listing_url)
    if segs == here:
        return "listing" if params & _PAGE_PARAMS else None
    if tenant := tenant_of(url):
        return "job" if len(segs) > (1 if tenant[1] else 0) and segs[-1] not in _JOB_WORDS else "listing"
    words = set(re.findall(r"[a-z]+", text.lower()))
    if segs[-1] in _JOB_WORDS or (len(words) <= 6 and words & _LIST_VERBS and words & _LIST_NOUNS):
        return "listing"
    if _JOB_WORDS & set(segs[:-1]) or (here and segs[:len(here)] == here):
        return "job"
    return None


# --- fetching ----------------------------------------------------------------

_CHALLENGE = ("_cf_chl_opt", "cf-chl-widget", "geo.captcha-delivery.com", "px-captcha",
              "request unsuccessful. incapsula", "verify you are human", "verify that you are human",
              "are you a robot", "unusual traffic from your computer")
_GATE_TITLE = re.compile(r"(just a moment|attention required|access denied|security check|captcha|"
                         r"log ?in|sign ?in)\b", re.I)


def check_gate(page: Page, html: str) -> None:
    """Raise Refused for a login wall or bot challenge. A login box or captcha script on a page
    that has content, or a title such as "Design Infrastructure Engineer", is not one."""
    if len(page.text) > GATE_TEXT_CHARS or job_nodes(page):
        return
    if _GATE_TITLE.match(page.title):
        raise Refused(f"login or bot challenge (title {page.title[:80]!r})")
    low = html.lower()
    if any(m in low for m in _CHALLENGE):
        raise Refused("bot challenge")
    if page.has_password:
        raise Refused("login page")


def _decode(body: bytes, content_type: str) -> str:
    charset = requests.utils.get_encoding_from_headers({"content-type": content_type}) \
        if "charset" in content_type.lower() else None
    for enc in filter(None, (charset, "utf-8")):
        try:
            return body.decode(enc).replace("\x00", "")
        except (LookupError, UnicodeDecodeError):
            pass
    # A body cut at the size cap can end mid-character; anything else that isn't UTF-8 is legacy.
    text = body.decode("utf-8", "replace")
    if text.count("\ufffd") > 3:
        text = body.decode("cp1252", "replace")
    return text.replace("\x00", "")


class _Crawl:
    """Requests for one board: scope, robots.txt, delays and byte limits."""

    def __init__(self, sess, start: str):
        self.sess = sess
        tenant = tenant_of(start)
        self.site = None if tenant else site_of(urlsplit(start).hostname or "")
        self.tenants = {tenant} if tenant else set()
        self.robots: dict[str, RobotFileParser | str] = {}     # origin -> rules, or why not
        self.delay: dict[str, float] = {}
        self.last: dict[str, float] = {}
        self.bytes = 0

    def on_site(self, url: str) -> bool:
        return self.site is not None and site_of(urlsplit(url).hostname or "") == self.site

    def in_scope(self, url: str, came_from: str) -> bool:
        if self.on_site(url):
            return True
        tenant = tenant_of(url)
        if tenant and tenant not in self.tenants and self.on_site(came_from) and len(self.tenants) < 3:
            self.tenants.add(tenant)
        return tenant in self.tenants

    def _get(self, url: str, limit: int, check):
        """GET, following redirects by hand so that `check` and the address rules see every hop."""
        for _ in range(MAX_REDIRECTS + 1):
            check_url(url)
            check(url)
            host = urlsplit(url).netloc.lower()
            due = self.last.get(host, float("-inf")) + self.delay.get(host, DELAY)
            if (wait := due - time.monotonic()) > 0:
                time.sleep(wait)
            try:
                r = self.sess.request("GET", url, timeout=TIMEOUT, allow_redirects=False, stream=True)
            finally:
                self.last[host] = time.monotonic()
            try:
                location = r.headers.get("location")
                if r.status_code in (301, 302, 303, 307, 308) and location:
                    url = urljoin(url, location)
                    continue
                body, deadline = b"", time.monotonic() + PAGE_SECONDS
                if r.status_code == 200:
                    for chunk in r.iter_content(16_384):
                        body += chunk
                        if len(body) >= limit:
                            break
                        if time.monotonic() > deadline:
                            raise Refused(f"{url} took over {PAGE_SECONDS} s")
                self.bytes += len(body)
                return url, r, body[:limit]
            finally:
                r.close()
        raise Refused(f"more than {MAX_REDIRECTS} redirects")

    def _load_robots(self, origin: str) -> RobotFileParser | str:
        try:
            _, r, body = self._get(origin + "/robots.txt", MAX_ROBOTS_BYTES, lambda url: None)
        except (Refused, requests.RequestException, ValueError) as e:
            return f"robots.txt unreachable ({e})"
        if r.status_code in (401, 403, 429) or r.status_code >= 500 or 300 <= r.status_code < 400:
            return f"robots.txt returned HTTP {r.status_code}"
        rules = RobotFileParser()
        rules.parse(body.decode("utf-8-sig", "replace").splitlines())      # empty body: allow all
        # robotparser takes the first rule that matches; the standard is the longest, allow on a tie.
        for entry in filter(None, [*rules.entries, rules.default_entry]):
            entry.rulelines.sort(key=lambda rule: (-len(rule.path), not rule.allowance))
        rate = rules.request_rate(http.USER_AGENT)
        delay = max(DELAY, float(rules.crawl_delay(http.USER_AGENT) or 0),
                    rate.seconds / rate.requests if rate and rate.requests else 0)
        if delay > MAX_CRAWL_DELAY:
            return f"robots.txt asks for {delay:.0f} s between requests"
        self.delay[urlsplit(origin).netloc.lower()] = delay
        return rules

    def check_robots(self, url: str) -> None:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc.lower()}"
        if origin not in self.robots:
            self.robots[origin] = self._load_robots(origin)
        rules = self.robots[origin]
        if isinstance(rules, str):
            raise Disallowed(f"{url}: {rules}")
        if not rules.can_fetch(http.USER_AGENT, url):
            raise Disallowed(f"robots.txt disallows {url}")

    def page(self, url: str) -> tuple[str, str, Page]:
        """-> (final URL, HTML, parsed page). Raises Refused or FoundBoard."""
        came_from = url

        def check(hop: str) -> None:
            if board := board_in_url(hop):
                raise FoundBoard(board)
            if hop != url:
                if not self.in_scope(hop, came_from):
                    raise Refused(f"{url} redirects off the company's site, to {hop[:200]}")
                if _LOGIN_SEGS & set(_segments(hop)):
                    raise Refused(f"{url} redirects to a login page")
            self.check_robots(hop)

        final, r, body = self._get(url, MAX_PAGE_BYTES, check)
        if r.status_code != 200:
            raise Refused(f"{final} returned HTTP {r.status_code}")
        ctype = r.headers.get("content-type", "")
        if ctype and "html" not in ctype.lower():
            raise Refused(f"{final} is {ctype[:60]}, not HTML")
        html = _decode(body, ctype)
        page = Page(html)
        try:
            check_gate(page, html)
        except Refused as e:
            raise Refused(f"{final}: {e}") from None
        return final, html, page


def _key(url: str) -> str:
    # No JavaScript is run, so "#/job/1" and "#/job/2" are the same page to us.
    return normalize_url(urldefrag(url)[0]).split("://", 1)[1]


def _links(page: Page, page_url: str, crawl: _Crawl, notes: list[str]):
    """Yield (kind, url) for the links worth following."""
    try:
        base = urljoin(page_url, page.base)
    except ValueError:
        base = page_url
    for href, text in page.links:
        try:
            url = urljoin(base, href).split("#", 1)[0]
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.hostname:
                continue
            if parts.hostname.endswith(_WORKDAY):
                note = f"links to Workday ({parts.hostname}): use the workday source"
                if note not in notes:
                    notes.append(note)
                continue
            kind = classify(url, text, page_url)
            if kind and crawl.in_scope(url, page_url):
                yield kind, url
        except ValueError:            # malformed href
            continue


def fetch(sess, board: dict) -> dict:
    """{"ats", "token", "payload"} when a supported ATS has the jobs, else {"pages", "notes"}."""
    def read_board(found):
        name, token = found
        log.info("careers/%s: reading %s board %s", board.get("token"), name, token)
        return {"ats": name, "token": token, "payload": http.get_json(sess, _ATS[name].url({"token": token}))}

    start = board["url"]
    if found := board_in_url(start):
        return read_board(found)
    check_url(start)
    max_pages = min(int(board.get("max_pages", DEFAULT_MAX_PAGES)), HARD_MAX_PAGES)
    max_postings = int(board.get("max_postings", DEFAULT_MAX_POSTINGS))
    crawl = _Crawl(_session(), start)
    listings, jobs = deque([(start, 0)]), deque()       # listings first: they may lead to an ATS
    seen, pages, notes, bad_boards = {_key(start)}, [], [], set()
    requested = failures = n_jobs = 0

    while (listings or jobs) and n_jobs < max_postings:
        if requested >= max_pages or failures >= MAX_FAILURES or crawl.bytes >= MAX_TOTAL_BYTES:
            notes.append(f"stopped after {requested} pages with {len(listings) + len(jobs)} links unread")
            break
        is_job_link = not listings
        url, depth = (listings or jobs).popleft()
        final = html = page = found = None
        try:
            requested += 1
            final, html, page = crawl.page(url)
            failures = 0
            found = board_in_html(html)
        except FoundBoard as e:
            found = e.args[0]
        except Disallowed as e:
            requested -= 1
            notes.append(str(e))
        except (Refused, requests.RequestException, ValueError) as e:
            failures += 1
            notes.append(str(e))
        if found and found not in bad_boards:
            try:
                return read_board(found)
            except (requests.RequestException, ValueError) as e:     # stale link; read the page instead
                bad_boards.add(found)
                notes.append(f"{found[0]} board {found[1]!r} failed: {e}")
        if page is None:
            if not pages:
                break                # the start page itself failed
            continue

        seen.add(_key(final))
        pages.append({"url": final, "html": html, "job_link": is_job_link})
        nodes = job_nodes(page)
        n_jobs += len(nodes)
        for node in nodes:           # no need to visit jobs this page already describes
            if node.get("description") and (u := _job_url(node, page, final)):
                seen.add(_key(u))
        if not nodes and is_job_link and _page_job(page):
            n_jobs += 1
            continue
        if depth < MAX_DEPTH and not (nodes and is_job_link):
            for kind, link in _links(page, final, crawl, notes):
                if (key := _key(link)) not in seen:
                    seen.add(key)
                    # Paging through a listing doesn't go deeper.
                    same = kind == "listing" and _segments(link) == _segments(final)
                    (listings if kind == "listing" else jobs).append((link, depth + (not same)))

    for note in notes[:20]:
        log.warning("careers/%s: %s", board.get("token"), note)
    if not pages:
        raise CareersError("; ".join(notes[:3]) or "nothing fetched")
    return {"pages": pages, "notes": notes}


# --- parsing -----------------------------------------------------------------

def _str(v) -> str | None:
    if isinstance(v, list):
        v = next((x for x in v if isinstance(x, str)), None)
    return v.strip() or None if isinstance(v, str) else None


def _name(v) -> str | None:
    return _str(v.get("name")) if isinstance(v, dict) else _str(v)


def _as_list(v) -> list:
    return v if isinstance(v, list) else [] if v is None else [v]


def _location(node: dict) -> str | None:
    places = []
    for loc in _as_list(node.get("jobLocation")):
        addr = loc.get("address") if isinstance(loc, dict) else loc
        if isinstance(addr, dict):
            bits = [_name(addr.get(k)) for k in ("addressLocality", "addressRegion", "addressCountry")]
            place = ", ".join(dict.fromkeys(b for b in bits if b))
        else:
            place = _str(addr)
        place = place or _name(loc)
        if place and place not in places:
            places.append(place)
    if "TELECOMMUTE" in _as_list(node.get("jobLocationType")):
        where = [n for r in _as_list(node.get("applicantLocationRequirements")) if (n := _name(r))]
        places.insert(0, f"Remote ({', '.join(where[:5])})" if where else "Remote")
    return "; ".join(places[:10]) or None


def _expired(node: dict, now: datetime) -> bool:
    raw = _str(node.get("validThrough"))
    try:
        until = datetime.fromisoformat((raw or "").replace("Z", "+00:00"))
        if len(raw) <= 10:                      # a bare date is good through that day
            until += timedelta(days=1)
    except (ValueError, OverflowError):
        return False                            # missing or unreadable: keep the job
    return (until if until.tzinfo else until.replace(tzinfo=timezone.utc)) < now


def _job_title(node: dict) -> str | None:
    title = _str(node.get("title")) or _str(node.get("name"))
    return " ".join(htmllib.unescape(title).split()) if title else None


def _job_url(node: dict, page: Page, page_url: str) -> str | None:
    """The node's own url, else the link on the page whose text is the job title."""
    title = (_job_title(node) or "").lower()
    for href in (_str(node.get("url")), next((h for h, t in page.links if t.lower() == title), None)):
        try:
            url = urljoin(page_url, href) if href else ""
            parts = urlsplit(url)
            if parts.scheme in ("http", "https") and parts.hostname and (parts.path.strip("/") or parts.query):
                return url                      # some sites put their home page here; ignore that
        except ValueError:
            pass
    return None


def _page_job(page: Page) -> tuple[str, str] | None:
    """(title, text) of a job page without JSON-LD: a job-like heading, real text, and a way to apply."""
    if (page.h1 and len(page.h1) <= 150 and _ROLE.search(page.h1)
            and len(page.text) >= MIN_TEXT_CHARS and re.search(r"\bapply\b", page.text, re.I)):
        return page.h1, page.text[:MAX_TEXT_CHARS]
    return None


def parse(payload: dict, board: dict, now: datetime | None = None) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    cap = int(board.get("max_postings", DEFAULT_MAX_POSTINGS))
    if "ats" in payload:
        name = payload["ats"]
        out = _ATS[name].parse(payload["payload"], {**board, "token": payload["token"]})
        for p in out:
            p["source"] = f"{NAME}/{name}"      # as carpet does: keep the upstream ATS
        if not out:
            raise CareersError(f"{name} board {payload['token']!r} has no jobs")
        # One request returned everything, so only a limit someone asked for applies.
        return out[:cap] if "max_postings" in board else out

    def build(item):
        node, page, url = item
        if node is None:
            title, text = page
            return posting(NAME, board["company"], title, None, url, text)
        title = _job_title(node)
        if not title or _expired(node, now):
            return None
        return posting(NAME, board["company"], title, _location(node), _job_url(node, page, url) or url,
                       _html_text(node.get("description")))

    items = []
    for raw in payload["pages"]:
        page = Page(raw["html"])
        if nodes := job_nodes(page):
            items += [(n, page, raw["url"]) for n in nodes]
        elif raw["job_link"] and (job := _page_job(page)):
            items.append((None, job, raw["url"]))
    unique = {(p["url"], p["title"]): p for p in each(NAME, items, build)}
    if not unique:
        why = "; ".join(payload.get("notes", [])[:3]) or "the page may need JavaScript"
        raise CareersError(f"no jobs found on {len(payload['pages'])} page(s) of {board['url']} "
                           f"({len(items)} unusable or expired): {why}")
    return list(unique.values())[:cap]
