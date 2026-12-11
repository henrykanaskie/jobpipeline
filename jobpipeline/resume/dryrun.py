"""Try the resume service's model calls on real postings, outside the queue. Uses your AI CLI's quota.

    python -m jobpipeline.resume.dryrun score  <posting_id> [<posting_id> ...]
    python -m jobpipeline.resume.dryrun tailor <posting_id>

`score` prints score and reasons (use it to hand-check scores against the 75 cut).
`tailor` writes resumes/dry-run/<...>.pdf and .md, or prints the fact-check failures.
Nothing in `postings` or `tailor_jobs` is changed. Every call is logged in llm_calls.
"""
import sys

from .. import db
from . import llm, profile, render, service, tailor


def _job(conn, pid: str) -> dict:
    p = conn.execute("SELECT * FROM postings WHERE id = %s", (pid,)).fetchone()
    if p is None:
        sys.exit(f"no posting {pid}")
    return {"job_id": str(p["id"]), "company": p["company_display"], "title": p["title"],
            "location": p["location"], "url": p["url"], "posting_text": p["full_text"] or ""}


def main(argv: list[str]) -> None:
    if len(argv) < 2 or argv[0] not in ("score", "tailor"):
        sys.exit(__doc__)
    prof = profile.load()
    if prof.empty:
        sys.exit("data/profile.md has no facts yet")
    with db.connect() as conn:
        before = llm.calls_today(conn)
        for pid in argv[1:]:
            job = _job(conn, pid)
            if argv[0] == "score":
                s, reasons = tailor.score(conn, prof, job)
                print(f"{s:>3}  {job['company']} · {job['title']}\n     {reasons}\n")
                continue
            try:
                resume = tailor.tailor(conn, prof, job)
            except tailor.Unverifiable as e:
                print(f"fact check failed: {e}")
                continue
            _, path = service.output_path(job)
            path = service.RESUMES_DIR / "dry-run" / path.name
            render.pdf(resume, prof.contact, path)
            path.with_suffix(".md").write_text(render.markdown(resume, prof.contact))
            print(f"wrote {path}\n\n{resume['summary']}")
        print(f"AI calls used: {llm.calls_today(conn) - before}")


if __name__ == "__main__":
    main(sys.argv[1:])
