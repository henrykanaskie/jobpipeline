# jobpipeline

Job crawler → Postings DB → screening → your resume service → Codex in a live browser.
This repo holds everything except the resume service (scoring + tailoring), which is yours;
its contract is in [`docs/resume-service.md`](docs/resume-service.md). What's left to do is in
[`docs/TODO.md`](docs/TODO.md).

## Services (`docker compose up -d --build`)

| Service | What it does |
| --- | --- |
| `postgres` | Postings DB. Schema in `db/schema.sql`, applied/upgraded automatically on start |
| `crawler` | Every 15 min: reads [carpet-crawler](https://crawler.carsonsecrest.me/)'s `data.json` (~4,300 ATS boards plus Simplify, newgrad-jobs.com and Hacker News) → `postings`. Optional direct crawls of Greenhouse, Lever, Ashby, Workday, Simplify and HN for companies it misses. URL dedupe + cross-source dedupe (same company, title and location from another source within 45 days). Alerts when a source breaks, recovers, or the feed goes stale |
| `screening` | Every 60 s: CAPTCHA timeout → skip companies with a recent application → keyword pre-filter → fetch missing descriptions (rate-limited; skips login walls and CAPTCHA pages) → `/score` → `/tailor` for matches → poll until tailored |
| `mcp` | MCP server for Claude Code and Codex (tools below) |
| `browser` | Chromium + noVNC. You watch/solve CAPTCHAs from your phone; Codex drives it over CDP |
| `backup` | Nightly `pg_dump` to `./backups`, keeps 14 days. Screening alerts if the newest is over 36 hours old |

Posting status flow:

```
new ─┬─> skipped_applied
     ├─> filtered_out
     └─> pending_score ─┬─> screened                  (score < MATCH_THRESHOLD)
                        └─> tailoring ─┬─> tailored    (resume_path set)
                                       └─> tailor_failed
```

MCP tools: `search_jobs`, `get_posting`, `record_application`, `report_captcha`, `ask_human`,
`list_applications`, `get_standard_answers`, `get_profile`. Text scraped from postings is marked as
untrusted, so an agent doesn't take instructions from it.

Notifications (Discord webhooks): new postings go to the feed channel; matches, CAPTCHAs, tailored resumes,
source breakage and resume-service outages go to the alert channel.

## Setup

```bash
cp .env.example .env          # fill it in; comments explain each value
docker compose up -d --build
docker compose logs -f crawler screening
```

Expose to your tailnet (all ports bind to localhost on the host):

```bash
tailscale serve --bg --tcp 8765 tcp://localhost:8765
tailscale serve --bg --https 6080 http://localhost:6080
tailscale serve --bg --tcp 9222 tcp://localhost:9222
```

- Claude Code (Mac): `claude mcp add --transport http jobs http://<host>:8765/mcp --header "Authorization: Bearer <MCP_TOKEN>"`.
  `<host>` must be listed in `MCP_ALLOWED_HOSTS`
- Codex: same MCP URL and token, plus a Playwright/CDP connection to `http://<host tailscale IP>:9222`; runbook in [`AGENTS.md`](AGENTS.md)
- Phone: open `LIVE_BROWSER_URL` and log in with `VNC_PASSWORD`
- Web UI: `scripts/publish_web.sh` every 2 h from cron (see the script header)
- Threshold review: `python -m jobpipeline.report` monthly

Config files are mounted read-only and re-read on every loop: `config/sources.yaml` (boards),
`config/preferences.yaml` (pre-filter). Editing the preferences also re-checks postings filtered out
in the last 30 days.

## Tests

```bash
pip install -e '.[dev]'
TEST_DATABASE_URL=postgresql://... pytest      # DB tests drop and recreate tables in that database
```

CI installs the exact versions in `requirements.lock`, as the Docker image does. After changing a
dependency in `pyproject.toml`, or to update them all:

```bash
uv pip compile pyproject.toml --universal --python-version 3.11 --generate-hashes --no-annotate --upgrade -o requirements.lock
```

CI runs the same tests against Postgres 16 on every push (`.github/workflows/test.yml`).

## Security notes

- CDP on port 9222 gives full control of the browser and every account logged into it. Keep it on Tailscale only.
- The repo holds `data/standard_answers.yaml` and `data/profile.md`: keep it private.
- The Vercel site is public by default. It lists postings only; fit scores and application statuses are
  added when you set `PUBLISH_PRIVATE=1`, so turn on Deployment Protection first.
- The MCP server needs `MCP_TOKEN` from every client and refuses host names it wasn't told about.
