# Resume service contract

What the Screening service expects from the resume service. Screening is the client; the
service implements these three endpoints. A working implementation ships in `jobpipeline/resume`
(see [Bundled implementation](#bundled-implementation)); you can replace it with your own as long
as it keeps this contract. Base URL comes from `RESUME_SERVICE_URL`; if
`RESUME_SERVICE_TOKEN` is set, every request carries `Authorization: Bearer <token>`.

## Job object (request body for `/score` and `/tailor`)

```json
{
  "job_id": "uuid string, stable; use it as your idempotency key",
  "company": "Stripe",
  "title": "Software Engineer, New Grad",
  "location": "Seattle, WA",
  "url": "https://boards.greenhouse.io/stripe/jobs/123",
  "posting_text": "full description; may be empty if it couldn't be fetched"
}
```

## `POST /score` (synchronous)

Response `200`:

```json
{ "fit_score": 82, "reasons": "one short paragraph, shown in the Discord match alert" }
```

- `fit_score` must be a number from 0 to 100. Anything else is treated as a refusal.
- Postings scoring at least `MATCH_THRESHOLD` (default 75) go to `/tailor`.
- Screening sends at most `SCORE_DAILY_LIMIT` (default 300) calls per 24 hours and at most 20 per minute. Your service should still enforce its own spend cap.

## `POST /tailor` (asynchronous: queue it and return)

Response `202` (or `200`) with any JSON body, e.g. `{"status": "queued"}`.

- Must be idempotent on `job_id`: Screening re-sends it if an earlier attempt got a network error or a 5xx.
- Do the work in the background. Usage-limit waits belong here, not in the request.

## `GET /tailor/{job_id}`

Response `200`:

```json
{ "status": "queued | running | done | failed",
  "resume_path": "resumes/2026-11/stripe-swe-new-grad.pdf",
  "summary": "what changed and why",
  "error": "only when failed" }
```

- `done` requires `resume_path`. A `done` without one is recorded as a failure.
- Screening polls every loop. A job still `queued`/`running` 24 hours after the request is marked `tailor_failed` with an alert.

## Status codes, and how Screening reacts

| Your response | Screening does |
| --- | --- |
| 2xx | uses the result |
| 429 or 5xx, timeout, connection refused | leaves the posting as is and retries next loop; alerts once if this lasts 30+ minutes |
| other 4xx | treats it as a refusal for that job: `/score` → `screened` with no score; `/tailor` → `tailor_failed` plus an alert |

Send `429` while you're waiting out a usage-limit reset; that is exactly what it's for.

## Rules the service must hold to (from the build plan)

- Every claim in a tailored resume traces back to `profile.md` or the base resume.
- It never fails silently: a job it can't finish ends as `failed` with an `error`.

## Bundled implementation

`jobpipeline/resume`, run as the `resume` compose service (`python -m jobpipeline.resume.service`).

| File | Does |
| --- | --- |
| `profile.py` | Parses `data/profile.md` (+ optional `data/base_resume.md`) into numbered facts `P1…`/`B1…`, the contact block, and the never-claim list |
| `tailor.py` | Prompts for scoring (low effort) and tailoring (medium effort), both with JSON-schema structured output. The posting is fenced as untrusted data |
| `verify.py` | The "no invented claims" check, in code: every bullet must cite facts, and every number and named term (tool, company, product) in it must appear in the facts it cites; headings and dates must appear in the profile; nothing on the never-claim list may appear. One repair round with the problems fed back, then `failed` |
| `llm.py` | The AI you connect, chosen per task (`SCORE_AI`, `TAILOR_AI`): `claude` (Claude Code CLI on your subscription), `codex` (Codex CLI on your ChatGPT plan) or `local` (Ollama or any OpenAI-compatible server). No API keys. Every call logged to `llm_calls`; `AI_DAILY_CALL_LIMIT` caps subscription calls per rolling 24 h |
| `render.py` | One-page PDF (reportlab) plus a `.md` copy with each bullet's source ids |
| `service.py` | HTTP API + one background worker over the `tailor_jobs` table |
| `dryrun.py` | `python -m jobpipeline.resume.dryrun score|tailor <posting_id>`: try it on real postings without touching the queue |

Behaviour against the rules above:

- `/score`: `503` while `profile.md` has no facts, or while the AI isn't connected (CLI signed
  out or missing, local server down, model not pulled): Screening retries and alerts, and nothing
  is wrongly scored. `429` on your plan's usage limit or the daily call limit, `422` when the model
  refuses or returns unusable output, `502` on an unrecognised CLI failure (retried).
- `/tailor`: inserts into `tailor_jobs` keyed on `job_id`; a repeat is a no-op.
- Worker: usage limit, daily limit or AI not connected → back on the queue in 5 min, not counted
  as an attempt (Screening's 24 h timeout still surfaces a wait that never ends).
  Refusal, truncation or a failed fact check → `failed` with the reason. Anything unexpected →
  retried with backoff, `failed` after 3 attempts. Jobs left `running` by a restart are re-queued.
- Output: `resumes/YYYY-MM/<company>-<title>-<id8>.pdf` (+ `.md`). The MCP tool `get_resume`
  hands the PDF to Codex as base64.

What the fact check does not catch: a fact reworded into something stronger ("helped with" →
"led"). It catches invented numbers, tools and employers. Read the `.md` before you approve a
submit.

### Connecting the AI

| Backend | Sign-in | Isolation from the posting text |
| --- | --- | --- |
| `claude` | `claude setup-token` on your machine → `CLAUDE_CODE_OAUTH_TOKEN` | No tools at all (`--tools ""`, no MCP). `ANTHROPIC_API_KEY` is stripped so an API key is never billed |
| `codex` | `codex login` on the host → `CODEX_HOME_DIR` | Read-only sandbox (no writes, no network), empty directory, no `config.toml`. Codex can't turn its shell off entirely: weaker than `claude` |
| `local` | none; `LOCAL_MODEL` + `LOCAL_AI_URL` | Plain chat completion, no tools |

Recommended split: `SCORE_AI=local`, `TAILOR_AI=claude`. Scoring runs on every pre-filtered
posting, is two fields of output, and a wrong score costs one match. Tailoring is rare, long and
the part that matters, and small models break long structured output far more often. A local
model's scores are calibrated differently from Claude's: redo the 50-job hand check before you
trust `MATCH_THRESHOLD` with it.

⚠ Using a personal Claude or ChatGPT subscription as an always-on backend may be outside what
the plan's terms allow. Check before you rely on it.
