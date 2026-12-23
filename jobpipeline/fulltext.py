"""Fetch the description for postings whose source didn't include one (Simplify, carpet,
Workday). Runs only on postings that already passed the pre-filter, so the volume stays small.

- Workday links use Workday's JSON detail endpoint.
- Other pages: the JobPosting description in JSON-LD if present (most ATS pages have it),
  else the page's <main>/<article>, else the body without nav/header/footer.
- Pages behind a login or a bot challenge (CAPTCHA, Cloudflare, DataDome...) are skipped and
  not retried. A CAPTCHA widget on an apply form doesn't count; only a page that gates the
  description does.
- Nothing is stored unless at least MIN_TEXT_CHARS of text came out.
- Links into our own network are refused; so is anything past MAX_HTML_BYTES.
- After an error the page is tried again in 15 minutes, then 2 hours. If no site at all
  can be reached the problem is probably ours, and doesn't count as an attempt on the posting's first day.
- Short timeout, at most one immediate retry, and at least PER_HOST_INTERVAL seconds between requests
  to the same host.
"""
import ipaddress
import json
import logging
import re
import socket
import time
from html.parser import HTMLParser
from urllib.parse import urlsplit

import psycopg
import requests
from requests.adapters import HTTPAdapter
from urllib3 import HTTPConnectionPool, HTTPSConnectionPool

from . import http
from .normalize import collapse_space, html_to_text
from .sources import workday

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 3
MIN_TEXT_CHARS = 200          # less than this usually means a JavaScript-only page
TIMEOUT = 15                  # seconds per request
PER_HOST_INTERVAL = 5.0       # seconds between requests to one host
MIN_INTERVAL = 1.0            # seconds between any two requests
MAX_HTML_BYTES = 3_000_000
READ_DEADLINE = 60.0          # seconds for a whole page body; TIMEOUT only limits each read
RETRY_DELAYS_MINUTES = (15, 120)   # wait after the first and second failed attempt
UNREACHABLE_GRACE_HOURS = 24  # an outage doesn't use up attempts while a posting is newer than this
MAX_UNREACHABLE = 5           # stop the pass after this many sites in a row can't be reached

_LOGIN_PATH = re.compile(r"/(login|log-in|signin|sign-in|sign_in|auth|sso|oauth2?)(\.\w+)?(?=/|$)|/session/new(?=/|$)", re.I)
_LOGIN_HOSTS = {"accounts.google.com", "login.microsoftonline.com"}
_LOGIN_TENANTS = (".auth0.com", ".okta.com")        # <tenant>.okta.com signs people in...
_NOT_TENANTS = {"www", "careers", "jobs"}           # ...but www.okta.com is a company site
# Markers of an interstitial challenge page. Not "/cdn-cgi/challenge-platform" or Turnstile /
# hCaptcha scripts: Cloudflare injects the first into ordinary pages and apply forms embed the rest.
_CHALLENGE = re.compile(
    r"_cf_chl_opt|cf-chl-widget|geo\.captcha-delivery\.com|id=[\"']px-captcha|"
    r"verify (that )?you are (a )?human|are you a robot|unusual traffic from your computer|"
    r"request unsuccessful\. incapsula", re.I)
_CHALLENGE_TITLE = re.compile(r"\b(just a moment|attention required|captcha|security check|"
                              r"access denied|(sign|log)[ -]?in)\b", re.I)


class Blocked(Exception):
    """The page is behind a login or a bot challenge."""


class RateLimiter:
    def __init__(self, per_host: float = PER_HOST_INTERVAL, overall: float = MIN_INTERVAL,
                 clock=time.monotonic, sleep=time.sleep):
        self.per_host, self.overall, self.clock, self.sleep = per_host, overall, clock, sleep
        self.last_host: dict[str, float] = {}
        self.last_any: float | None = None

    def wait(self, url: str) -> None:
        host = urlsplit(url).netloc.lower()
        now = self.clock()
        due = max(self.last_host.get(host, -1e18) + self.per_host,
                  (self.last_any if self.last_any is not None else -1e18) + self.overall)
        if due > now:
            self.sleep(due - now)
            now = due
        self.last_host[host] = self.last_any = now


def _workday_api_url(url: str) -> str | None:
    parts = urlsplit(url)
    if not parts.netloc.endswith(("myworkdayjobs.com", "myworkdaysite.com")) or "/job/" not in parts.path:
        return None
    site_path, job_path = parts.path.split("/job/", 1)
    base = workday.api_base(f"https://{parts.netloc}{site_path}")
    return f"{base}/job/{job_path}"


def page_url(url: str) -> str:
    """Simplify often links to an ATS's apply form; the description is on the posting page."""
    parts = urlsplit(url)
    if parts.netloc.lower() in ("jobs.lever.co", "jobs.eu.lever.co") and parts.path.endswith("/apply"):
        return parts._replace(path=parts.path[: -len("/apply")]).geturl()
    return url


class _Page(HTMLParser):
    """One linear pass over a page: title, JSON-LD blocks, password fields and the visible text.
    A parser rather than regexes, which take quadratic time on a page full of unclosed tags."""
    BREAKS = {"br", "p", "li", "div", "h1", "h2", "h3", "h4", "h5", "h6"}
    HIDDEN = {"noscript", "svg", "template"}
    CHROME = {"nav", "header", "footer", "form"}
    TRACKED = HIDDEN | CHROME | {"main", "article", "title"}

    def __init__(self, html: str):
        super().__init__(convert_charrefs=True)
        self.depth = dict.fromkeys(self.TRACKED, 0)
        self.chunks: list[tuple[str, frozenset[str]]] = []     # text and the tracked tags around it
        self.inside: frozenset[str] = frozenset()
        self.ld_json: list[str] = []
        self.raw: str | None = None             # "ld", "skip" while in <script>/<style>
        self.has_password = False
        self.first_title: str | None = None
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            is_ld = tag == "script" and (dict(attrs).get("type") or "").strip().lower() == "application/ld+json"
            self.raw = "ld" if is_ld else "skip"
            if is_ld:
                self.ld_json.append("")
        elif tag == "input" and (dict(attrs).get("type") or "").strip().lower() == "password":
            self.has_password = True
        self._move(tag, 1)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.raw = None
        self._move(tag, -1)

    def _move(self, tag, step):
        if tag in self.BREAKS:
            self.chunks.append(("\n", self.inside))
        if tag == "title" and step < 0 and self.first_title is None and not self.inside & self.HIDDEN:
            self.first_title = collapse_space("".join(t for t, inside in self.chunks if "title" in inside
                                                      and not inside & self.HIDDEN))
        if tag in self.depth:
            self.depth[tag] = max(0, self.depth[tag] + step)
            self.inside = frozenset(t for t, n in self.depth.items() if n)

    def handle_data(self, data):
        if self.raw == "ld":
            self.ld_json[-1] += data
        elif self.raw is None:
            self.chunks.append((data, self.inside))

    def title(self) -> str:
        """The page's own title, not that of an icon (<svg> has <title> too)."""
        return self.first_title or ""

    def text(self) -> str:
        """The page's <main>, else its <article>s, else the body without navigation and forms."""
        # A tag that is never closed would hide the rest of the page, so ignore those.
        unclosed = {t for t, n in self.depth.items() if n}
        hidden = (self.HIDDEN | {"title"}) - unclosed
        for region, drop in (("main", hidden), ("article", hidden), (None, hidden | self.CHROME - unclosed)):
            text = collapse_space("".join(t for t, inside in self.chunks
                                          if (region is None or region in inside) and not inside & drop))
            if text:
                return text
        return ""

    def jsonld_description(self) -> str | None:
        def walk(node):
            if isinstance(node, list):
                for n in node:
                    yield from walk(n)
            elif isinstance(node, dict):
                types = node.get("@type")
                types = types if isinstance(types, list) else [types]
                if "JobPosting" in types:
                    yield node
                yield from walk(node.get("@graph"))
        for block in self.ld_json:
            try:
                for jp in walk(json.loads(block.strip())):
                    if isinstance(jp.get("description"), str) and jp["description"].strip():
                        return jp["description"]
            except (ValueError, RecursionError):
                continue
        return None


def _is_login_url(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    tenant = any(host.endswith(t) for t in _LOGIN_TENANTS) and host.split(".")[0] not in _NOT_TENANTS
    return host in _LOGIN_HOSTS or tenant or bool(_LOGIN_PATH.search(parts.path))


def check_blocked(final_url: str, html: str, page: _Page) -> None:
    """Raise Blocked if the response is a login wall or a bot challenge."""
    if page.jsonld_description() is not None:
        return       # the description is in the page; its address or a widget on it doesn't matter
    if _is_login_url(final_url):
        raise Blocked(f"redirected to a login page: {final_url}")
    if _CHALLENGE_TITLE.search(title := page.title()):
        raise Blocked(f"page title looks like a challenge or login: {title[:80]!r}")
    if _CHALLENGE.search(html):
        raise Blocked("bot challenge on page")
    if page.has_password:
        raise Blocked("password field on page")


def extract(html: str, page: _Page | None = None) -> str:
    """Description text from a job page (JSON-LD JobPosting, else main content)."""
    page = page or _Page(html)
    if desc := page.jsonld_description():
        return html_to_text(desc)
    return page.text()


class PrivateAddress(requests.exceptions.InvalidURL):
    """The link points into our own network, e.g. another container or the host."""


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%")[0])
    return (getattr(ip, "ipv4_mapped", None) or ip).is_global


def _checked(connection_cls):
    """The connection class, but refusing a private peer before anything is sent. Catches a host
    whose DNS answer changed since PublicOnlyAdapter looked it up."""
    class Checked(connection_cls):
        def _new_conn(self):
            sock = super()._new_conn()
            if not _is_public(sock.getpeername()[0]):
                sock.close()
                raise PrivateAddress(f"{self.host} is a private address")
            return sock
    return Checked


class _HTTPPool(HTTPConnectionPool):
    ConnectionCls = _checked(HTTPConnectionPool.ConnectionCls)


class _HTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _checked(HTTPSConnectionPool.ConnectionCls)


class PublicOnlyAdapter(HTTPAdapter):
    """Refuses requests to private addresses. Links come from feeds anyone can post to, and
    redirects pass through here too."""
    def init_poolmanager(self, *args, **kw):
        super().init_poolmanager(*args, **kw)
        self.poolmanager.pool_classes_by_scheme = {"http": _HTTPPool, "https": _HTTPSPool}

    def send(self, request, *args, **kw):
        parts = urlsplit(request.url)
        try:
            found = socket.getaddrinfo(parts.hostname, parts.port or 443, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError) as e:
            raise requests.ConnectionError(f"can't resolve {parts.hostname}: {e}", request=request) from e
        for *_, addr in found:
            if not _is_public(addr[0]):
                raise PrivateAddress(f"{parts.hostname} is a private address", request=request)
        return super().send(request, *args, **kw)


def page_session() -> requests.Session:
    s = http.session()
    s.mount("http://", PublicOnlyAdapter())
    s.mount("https://", PublicOnlyAdapter())
    return s


def _read(r) -> str:
    """Body as text, giving up on the rest after MAX_HTML_BYTES or READ_DEADLINE."""
    body, stop = b"", time.monotonic() + READ_DEADLINE
    for chunk in r.iter_content(65536):
        body += chunk
        if len(body) >= MAX_HTML_BYTES or time.monotonic() > stop:
            break
    try:
        return body[:MAX_HTML_BYTES].decode(r.encoding or "utf-8", "replace")
    except LookupError:       # made-up charset
        return body[:MAX_HTML_BYTES].decode("utf-8", "replace")


def fetch_text(sess, url: str, limiter: RateLimiter | None = None) -> str:
    """Description text for `url`, or "" if nothing usable came back.
    Raises Blocked for login walls and challenges; other request errors propagate."""
    url = page_url(url)
    if limiter:
        limiter.wait(url)
    if api := _workday_api_url(url):
        info = http.get_json(sess, api, attempts=2, timeout=TIMEOUT,
                             headers={"Accept": "application/json"}).get("jobPostingInfo") or {}
        return html_to_text(info.get("jobDescription"))
    try:
        r = http.request(sess, "GET", url, attempts=2, timeout=TIMEOUT, stream=True)
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code in (401, 403, 407):
            raise Blocked(f"HTTP {e.response.status_code}") from None
        raise
    except PrivateAddress as e:
        raise Blocked(str(e)) from None
    try:
        if "html" not in r.headers.get("content-type", "").lower():
            return ""     # PDFs, JSON, images: not worth guessing at
        html = _read(r)
    finally:
        r.close()
    page = _Page(html)
    check_blocked(r.url or url, html, page)
    return extract(html, page)


def fill_missing(conn, limit: int = 20, limiter: RateLimiter | None = None) -> int:
    """Try to fetch text for up to `limit` postings. Returns how many got text."""
    rows = conn.execute(
        """SELECT id, url, first_seen_at > now() - make_interval(hours => %s) AS recent FROM postings
           WHERE status = 'pending_score' AND full_text IS NULL AND fulltext_attempts < %s
             AND (fulltext_retry_at IS NULL OR fulltext_retry_at <= now())
           ORDER BY first_seen_at LIMIT %s""", (UNREACHABLE_GRACE_HOURS, MAX_ATTEMPTS, limit)).fetchall()
    conn.commit()             # don't hold a transaction open while fetching
    sess, got = page_session(), 0
    unreachable, in_a_row, reached = [], 0, False
    limiter = limiter or RateLimiter()
    for r in rows:
        attempts, text, failed = "fulltext_attempts + 1", "", False
        try:
            text = fetch_text(sess, r["url"], limiter)
        except Blocked as e:
            log.info("full text skipped for %s: %s", r["url"], e)
            attempts = str(MAX_ATTEMPTS)     # don't retry a login wall or challenge
        except requests.ConnectionError as e:
            log.info("can't reach %s: %s", r["url"], e)
            if isinstance(e, requests.exceptions.SSLError):
                failed = True      # it answered, with a bad certificate
            else:
                unreachable.append(r)
                in_a_row += 1
                if in_a_row >= MAX_UNREACHABLE:
                    break
                continue
        except Exception as e:
            log.info("full text failed for %s: %s", r["url"], e)
            failed = True
        in_a_row, reached = 0, True
        ok = len(text) >= MIN_TEXT_CHARS
        try:
            _store(conn, r["id"], text if ok else None, attempts, failed)
        except psycopg.Error as e:           # text the database refuses: count it, keep the others
            conn.rollback()
            log.warning("can't store the text of %s: %s", r["url"], e)
            _store(conn, r["id"], None, "fulltext_attempts + 1", True)
            ok = False
        got += ok
    for r in unreachable:        # if other sites answered it's the site; if none did, maybe our own network
        free = r["recent"] and not reached
        _store(conn, r["id"], None, "fulltext_attempts" if free else "fulltext_attempts + 1", True)
    return got


def _store(conn, posting_id, text: str | None, attempts: str, failed: bool) -> None:
    conn.execute(
        f"""UPDATE postings SET full_text = %s, fulltext_attempts = {attempts},
              fulltext_retry_at = CASE WHEN %s THEN now() + make_interval(
                  mins => CASE WHEN fulltext_attempts = 0 THEN %s ELSE %s END) END
            WHERE id = %s""", (text, failed, *RETRY_DELAYS_MINUTES, posting_id))
    conn.commit()
