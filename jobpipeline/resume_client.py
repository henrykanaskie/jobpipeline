"""Client for YOUR resume service. The contract is in docs/resume-service.md.

RESUME_SERVICE_URL   e.g. http://localhost:8800  (unset = scoring/tailoring stages are skipped)
RESUME_SERVICE_TOKEN optional bearer token
"""
import os
import time

import requests

from .normalize import clean_text

STATUS_TIMEOUT = 15       # seconds; GET /tailor only looks something up

# Outage tracking per endpoint, so Screening can alert once when one has been down too long.
# Per endpoint because /tailor can be answering while /score waits out a usage limit.
down_since: dict[str, float] = {}         # first failure since it last answered
last_failure: dict[str, float] = {}
outage_alerted: set[str] = set()
# Endpoints currently answering "wrong token or URL" -> the error. Screening alerts once per entry.
config_errors: dict[str, str] = {}
config_alerted: set[str] = set()


class Unavailable(Exception):
    """Service down, rate-limited or busy: leave the posting where it is and retry later."""


class Misconfigured(Unavailable):
    """Our token or URL is wrong. Says nothing about the job, so it must never count as a refusal."""


class JobError(Unavailable):
    """Timeout, 5xx or unreadable reply: may be caused by this one job, so back it off separately."""


class Rejected(Exception):
    """Service answered but refused this job (400, 422 etc.): don't retry automatically."""


def configured() -> bool:
    return bool(os.environ.get("RESUME_SERVICE_URL"))


def _failed(endpoint: str) -> None:
    last_failure[endpoint] = time.time()
    down_since.setdefault(endpoint, last_failure[endpoint])


def _call(method: str, path: str, body: dict | None = None) -> requests.Response:
    base = os.environ["RESUME_SERVICE_URL"].rstrip("/")
    headers = {}
    if token := os.environ.get("RESUME_SERVICE_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    endpoint = f"{method} /{path.split('/')[1]}"
    try:
        r = requests.request(method, base + path, json=body, headers=headers,
                             timeout=STATUS_TIMEOUT if method == "GET" else 120)
    except requests.RequestException as e:
        _failed(endpoint)
        raise (JobError if isinstance(e, requests.ReadTimeout) else Unavailable)(str(e)) from e
    if r.status_code == 429 or r.status_code >= 500:
        _failed(endpoint)
        raise (Unavailable if r.status_code in (429, 503) else JobError)(f"HTTP {r.status_code}: {r.text[:200]}")
    down_since.pop(endpoint, None)
    outage_alerted.discard(endpoint)
    # A 404 on GET /tailor/{job_id} is about that job; on a POST the endpoint itself is missing.
    if r.status_code in (401, 403, 405) or (r.status_code == 404 and method == "POST"):
        config_errors[endpoint] = f"HTTP {r.status_code}"
        raise Misconfigured(f"HTTP {r.status_code} from {endpoint}")
    config_errors.pop(endpoint, None)
    config_alerted.discard(endpoint)
    if r.status_code >= 400:
        raise Rejected(f"HTTP {r.status_code}: {_text(r.text)[:200]}")
    return r


def _json(r: requests.Response):
    try:
        return r.json()
    except ValueError as e:
        raise JobError(f"reply is not JSON: {r.text[:200]!r}") from e


def _text(v) -> str:
    return clean_text(str(v or ""))


def _job(p: dict) -> dict:
    return {"job_id": str(p["id"]), "company": p["company_display"], "title": p["title"],
            "location": p.get("location"), "url": p["url"], "posting_text": p.get("full_text") or ""}


def score(p: dict) -> tuple[float, str]:
    data = _json(_call("POST", "/score", _job(p)))
    raw = data.get("fit_score") if isinstance(data, dict) else None
    try:
        if isinstance(raw, bool):
            raise TypeError
        s = float(raw)
    except (TypeError, ValueError, OverflowError):
        raise Rejected(f"no usable fit_score in reply: {_text(data)[:200]}") from None
    if not 0 <= s <= 100:
        raise Rejected(f"fit_score out of range: {s}")
    return s, _text(data.get("reasons"))


def request_tailoring(p: dict) -> None:
    _call("POST", "/tailor", _job(p))


def tailoring_status(job_id: str) -> dict:
    """-> {"status": "queued"|"running"|"done"|"failed", "resume_path", "summary", "error"}"""
    r = _call("GET", f"/tailor/{job_id}")
    try:
        data = _json(r)
    except JobError:
        data = None
    if not isinstance(data, dict):
        return {}        # unreadable: not finished; Screening's 24 h timeout surfaces it
    path = data.get("resume_path")
    return {"status": data.get("status"), "resume_path": _text(path) if isinstance(path, str) else None,
            "summary": _text(data.get("summary")) or None, "error": _text(data.get("error")) or None}
