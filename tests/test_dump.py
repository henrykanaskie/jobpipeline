import io
import json
import subprocess
import sys

import pytest
import requests

from jobpipeline import dump
from jobpipeline.sources import ashby, greenhouse, lever

GOOD = {"jobs": [
    {"title": "Engineer\x00", "absolute_url": "https://x.com/1", "location": {"name": "NYC"}, "content": "Hi"},
    {"title": "Caf\u00e9 \ud800 Lead", "absolute_url": "https://x.com/2"},
    {"title": None, "absolute_url": "https://x.com/3"},
    {"title": "Bad URL", "absolute_url": "https://[bad/4"},
    {"title": "Script", "absolute_url": "javascript:alert(1)"}, None]}


@pytest.fixture
def run(monkeypatch):
    monkeypatch.setattr(dump.time, "sleep", lambda s: None)

    def fake_fetch(sess, mod, board):
        if board["token"] == "down":
            raise requests.ConnectionError("no route")
        return board.get("payload", GOOD)
    monkeypatch.setattr(dump, "fetch_payload", fake_fetch)

    def go(boards, only=None):
        out = io.StringIO()
        code = dump.dump(boards, out, only)
        return code, [json.loads(line) for line in out.getvalue().splitlines()]
    return go


def test_format_and_bad_records(run):
    code, lines = run({"greenhouse": [{"token": "stripe", "company": "Stripe, Inc."}]})
    assert code == 0
    assert lines[0] == {"type": "posting", "source": "greenhouse", "company": "Stripe, Inc.", "title": "Engineer",
                        "location": "NYC", "url": "https://x.com/1", "description": "Hi"}
    assert lines[1]["location"] is None and lines[1]["description"] is None
    assert lines[2:] == [{"type": "run", "source": "greenhouse", "board": "stripe", "fetched": 2, "error": None}]


def test_broken_boards_do_not_stop_the_rest(run):
    code, lines = run({"lever": [{"token": "down", "company": "D"}, "oops", {"company": "No token"}],
                       "nonsense": [{"token": "x"}], "ashby": None,
                       "greenhouse": [{"token": "ok", "company": "Ok"}]})
    runs = [r for r in lines if r["type"] == "run"]
    assert code == 0 and [(r["source"], r["board"], r["fetched"]) for r in runs] == [
        ("lever", "down", 0), ("lever", None, 0), ("lever", None, 0), ("nonsense", "x", 0), ("greenhouse", "ok", 2)]
    assert runs[0]["error"] == "ConnectionError: no route" and all(r["error"] for r in runs[:4])


def test_exit_codes(run):
    assert run({"lever": [{"token": "down", "company": "D"}]})[0] == 1
    assert run({}) == (1, [])
    both = {"lever": [{"token": "down", "company": "D"}], "greenhouse": [{"token": "ok", "company": "Ok"}]}
    assert run(both, only="lever")[0] == 1
    code, lines = run(both, only="greenhouse")
    assert code == 0 and {r["source"] for r in lines} == {"greenhouse"}


def test_flushes_after_each_board(run, monkeypatch):
    flushed = []

    class Out(io.StringIO):
        def flush(self):
            flushed.append(self.getvalue().count('"type": "run"'))
    dump.dump({"greenhouse": [{"token": "a", "company": "A"}, {"token": "b", "company": "B"}]}, Out())
    assert flushed == [1, 2]


@pytest.mark.parametrize("mod, good, bad", [
    (lever, [{"text": "A", "hostedUrl": "https://x.com/1"}], [{"text": "B"}, None]),
    (greenhouse, {"jobs": [{"title": "A", "absolute_url": "https://x.com/1"}]}, {"jobs": [{"title": 5}]}),
    (ashby, {"jobs": [{"title": "A", "jobUrl": "https://x.com/1"}]}, {"jobs": [{"title": "B"}]})])
def test_sources_skip_bad_records_but_not_whole_failures(mod, good, bad):
    board = {"token": "x", "company": "X"}
    mixed = good + bad if isinstance(good, list) else {"jobs": good["jobs"] + bad["jobs"]}
    assert [p["title"] for p in mod.parse(mixed, board)] == ["A"]
    with pytest.raises(ValueError, match="malformed"):
        mod.parse(bad, board)


def test_command_needs_no_database(tmp_path):
    """Real process: psycopg and db are unimportable, stdout stays empty, errors go to stderr."""
    code = ("import sys; sys.modules['psycopg'] = None; sys.modules['jobpipeline.db'] = None; "
            "from jobpipeline import dump; sys.exit(dump.main(sys.argv[1:]))")

    def go(text):
        path = tmp_path / "s.yaml"
        path.write_text(text)
        return subprocess.run([sys.executable, "-c", code, "--sources", str(path)], capture_output=True, text=True)
    r = go("{}")
    assert r.returncode == 1 and r.stdout == "" and "no boards configured" in r.stderr
    assert go("a: [").returncode == 1
    r = go('careers: [{token: t, company: T, url: "http://127.0.0.1:9/careers"}]')
    [line] = [json.loads(x) for x in r.stdout.splitlines()]
    assert r.returncode == 1 and "not a public address" in line["error"] and "failed" in r.stderr
