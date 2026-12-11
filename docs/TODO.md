# What's left

Ordered roughly by when it blocks you. ⚠ marks things only you can decide or do.

## 1. Resume service

- [x] `POST /score`, `POST /tailor`, `GET /tailor/{job_id}` (`jobpipeline/resume`, compose service `resume`)
- [x] AI is connected by the user, chosen per task: their Claude Code / Codex sign-in or a local model; no API key
- [x] Scoring can run on a local model; tailoring on its own worker thread and model
- [x] Daily cap on subscription calls (`AI_DAILY_CALL_LIMIT`), every call logged in `llm_calls`
- [x] `429` while rate-limited or over budget; `/tailor` idempotent on `job_id`
- [x] "No invented claims" check in code (`verify.py`); one repair round, then `failed`
- [x] Resumes written to `./resumes`; Codex gets them via the `get_resume` MCP tool
- [ ] ⚠ Connect the AI in `.env`: `CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`) for tailoring; a local model for scoring (`--profile local-ai`, `ollama pull`, `LOCAL_MODEL`)
- [ ] ⚠ Check your Claude/ChatGPT plan's terms on using it as an always-on backend
- [ ] ⚠ Pick the local model by testing it: run `dryrun score` on ~30 postings with local and with claude, and compare
- [ ] `docker compose build resume` once: the image with Node and the CLIs was never built in the sandbox
- [ ] ⚠ Smoke-test for real once `profile.md` is filled (the AI calls were only tested against fake CLIs and a fake server):
      `docker compose exec resume python -m jobpipeline.resume.dryrun score <id>` then `... tailor <id>`
- [ ] Look at the first ~10 tailored `.md` files: the fact check can't catch a fact reworded into a stronger claim
- [ ] Tune the scoring rubric in `jobpipeline/resume/tailor.py` after the 50-job hand check (section 6)

## 1b. carpet-crawler dependency

- [ ] ⚠ Confirm with its owner that polling `data.json` every 15 min from a script is fine (~0.5 MB gzipped per fetch, ~50 MB/day)
- [ ] ⚠ Ask whether there's a lighter endpoint (only postings changed since a timestamp), or ETag support, so you're not downloading 4,600 postings to find a handful of new ones
- [ ] Decide `tracks` / `new_grad_only` / `max_age_days` in `config/sources.yaml`
- [ ] Update the architecture diagram: Sources → carpet-crawler → your Crawling Service, and scoring moved into the resume service

## 2. Accounts and host setup

- [ ] ⚠ Host decision (Linux mini PC vs Mac mini); Docker installed, sleep disabled, starts on boot
- [ ] Tailscale on host, Mac, iPhone; run the `tailscale serve` lines from the README
- [ ] Discord private server with two channels (feed, alerts) and a webhook for each; phone notifications on for alerts
- [ ] healthchecks.io (or similar) checks for crawler and screening; put the ping URLs in `.env`
- [ ] Vercel project for `web/`, `VERCEL_TOKEN` in `.env`, cron for `scripts/publish_web.sh`
- [ ] Dedicated application email; agent-only password-manager vault for ATS logins
- [ ] ⚠ Plan for Workday's one-account-per-company sign-ups
- [ ] Make the GitHub repo private (it holds personal data)

## 3. Content only you can write

- [ ] `data/profile.md`: contact, education, experience, projects, skills, "never claim" list. Until it has facts, `/score` answers 503 and nothing is scored
- [ ] Base resume (optional): `data/base_resume.md`, same format; its lines become facts `B1…`
- [ ] `data/standard_answers.yaml`: every `null` filled or deliberately left unknown
- [ ] `config/preferences.yaml`: real title/location keywords. The example rejects ~96% of Simplify postings; look at 20–30 `filtered_out` rows before trusting it
- [ ] `config/sources.yaml`: carpet-crawler is on by default; add direct boards only for companies it misses

## 4. First-run verification (couldn't be tested from the build sandbox)

- [ ] `docker compose run --rm crawler python -m jobpipeline.crawler --once`: every source shows `fetched > 0` (carpet-crawler, Greenhouse, Lever, Ashby and HN were verified live; Workday live against Salesforce on wd12, while NVIDIA on wd5 was in a Workday maintenance window and correctly raised an error)
- [ ] `docker compose build browser` and open noVNC from your phone; check Codex can connect over CDP (use the host's Tailscale IP, not its name)
- [ ] Run a week of crawls: no duplicates, no crashes (phase 2 "done when")
- [ ] Restore a backup once into a scratch database, so you know the backups work

## 5. Decisions still open (from the build plan)

- [ ] ⚠ Submit step: `AGENTS.md` currently makes Codex stop before Submit and ask. Change it there if you decide otherwise
- [ ] ⚠ CAPTCHA concurrency: one browser now; parallel applications need more `browser` containers
- [ ] ⚠ Workday scope: full auto-apply vs pre-filled drafts
- [ ] ⚠ Web UI: is the 2-hour snapshot enough?
- [ ] ⚠ Check each ATS's terms on automated applications

## 6. Ongoing

- [ ] Hand-check 50 scored jobs against the 75% cut (phase 4 "done when")
- [ ] Record `outcome` for every submitted application (`record_application(..., outcome=...)`)
- [ ] Monthly `python -m jobpipeline.report`; don't move the threshold until each bucket has 20+ outcomes

## Known limitations (acceptable for now)

- The resume fact check is lexical: it catches invented numbers, tools and names, not a true fact inflated ("contributed" → "led"). A wrong citation that happens to contain the same words also passes
- Tailoring runs one job at a time; a burst of matches queues up (fine at a few matches a day)
- Cross-source dedupe matches on company + exact normalized title; a retitled duplicate gets through
- Descriptions for JavaScript-only pages (e.g. Workable, Oracle, BambooHR links from Simplify) can't be fetched; those postings are scored on title and company only
- Description fetch skips pages behind a login or a bot challenge and doesn't retry them. It waits 5 s between requests to the same host, so a batch of 20 postings on one host takes about 100 s
- Hacker News parsing reads the `Company | Role | Location` first line and skips comments where no part reads as a role (about a third of a typical thread, e.g. `Acme | ONSITE | SF` with roles only in the body). The posting URL is the HN comment; the outbound link is parsed but not stored
- Workday reads at most `max_postings` (default 200) postings per board per crawl and logs a warning when it stops early, so set a `search` term. `N Locations` postings show only the first location from the job path
- carpet-crawler is someone else's service: if it changes its `data.json` shape, the crawler errors and alerts rather than failing silently, but you'll need to update `jobpipeline/sources/carpet.py`
- The carpet feed has no descriptions; Screening fetches them only for postings that pass the pre-filter (iCIMS/Oracle pages may be JavaScript-only, in which case they're scored on title and company)
