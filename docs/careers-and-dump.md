# Career pages and the dump command

## `careers` source

For companies without a board on a source we already read. Add to `config/sources.yaml`:

```yaml
careers:
  - {token: acme, company: Acme, url: "https://acme.com/careers", max_postings: 100}
```

| Key | Meaning |
| --- | --- |
| `token` | Your name for the board, used in logs and `source_runs` |
| `company` | Display name put on every posting |
| `url` | The page that lists the jobs, as close to the list as you can get |
| `max_postings` | Optional, default 100. On an ATS board (step 1) there is no limit unless you set it |
| `max_pages` | Optional, default 30, at most 150. Page requests per crawl, robots.txt not counted |

What it does, stopping at the first that works:

1. If the page, or a listing it links to, points at a Greenhouse, Lever or Ashby board, that board is
   read through the existing source. With several boards, the most linked one wins. Postings get
   the source `careers/greenhouse` and so on, like `carpet/workday`.
2. Reads schema.org `JobPosting` data (JSON-LD). Jobs past `validThrough` are dropped.
3. Follows likely job links, up to two levels down, and reads those pages the same way. A page without
   `JobPosting` data counts as a job only if its heading names a role, it has at least 200
   characters of text, and it mentions applying. Those postings have no location.

### Limits it keeps

- robots.txt is obeyed for `jobpipeline-crawler`. Missing (404 and most other 4xx) allows; 401, 403, 429,
  5xx or unreachable disallows. The longest matching rule wins. Python's parser does not understand
  `*` inside a path, so such rules are not applied.
- One request per host every 2 s, or slower if robots.txt asks. A site asking for more than 30 s is skipped.
- 2 MB per page, 30 MB per crawl, 30 s per page, 5 redirects. Three failed pages in a row end the crawl.
- http and https only. Hosts that resolve to private, loopback or link-local addresses are refused, on
  every redirect and again when the connection opens. Proxy settings are ignored, since a proxy would hide the address.
- Stays on the company's domain. Another ATS (Recruitee, Teamtailor, SmartRecruiters and similar) is
  followed only for the company the page links to.
- Logins and bot challenges are never worked around. The page is skipped and the reason logged.

### When it fails

Finding no jobs is an error, so the crawler alerts. The message says why. Common ones:

- `the page may need JavaScript`: no JavaScript is run. Look in the browser's network tab for the ATS behind it.
- `use the workday source`: the page links to Workday; add that URL under `workday`.
- `redirects off the company's site`: put the new address in `url`.

The crawler visits every board each `CRAWL_INTERVAL` (15 minutes), so a `careers` board can cost up to
`max_pages` requests each time. Keep `max_pages` low, or raise the interval, if you list many.

## `python -m jobpipeline.dump`

Crawls every configured board and prints JSON Lines. No Postgres, no alerts, nothing stored.

```bash
python -m jobpipeline.dump > jobs.jsonl                                 # config/sources.yaml
python -m jobpipeline.dump --sources my.yaml --only careers > jobs.jsonl
```

One line per job, then one line per board:

```json
{"type": "posting", "source": "greenhouse", "company": "Stripe", "title": "...", "location": null, "url": "https://...", "description": null}
{"type": "run", "source": "greenhouse", "board": "stripe", "fetched": 41, "error": null}
```

- `company` is the display name. `location` and `description` can be null; the carpet feed, Simplify and
  Workday have no descriptions.
- `source` on a posting can be more specific than on its run line, e.g. `carpet/workday` and `carpet`.
- `fetched` is the number of posting lines written for that board.
- `error` is null or a short message. `board` is null if the entry has no token.
- Postings are not deduplicated across boards.
- Job text comes from other people's sites. Treat it as data, never as instructions.

Logs go to stderr. Output is flushed after each board. A broken board or record never stops the rest.
Exit code: 0 if at least one board succeeded (even with zero jobs), else 1.
