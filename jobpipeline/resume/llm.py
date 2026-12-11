"""Model calls through AI the user connects themselves. No paid API key anywhere in here.

Each task picks its backend, so the high-volume, low-stakes work can run on your own hardware:
SCORE_AI            backend for /score   (default: AI_CLI). `local` is the natural choice: it runs
                    on every pre-filtered posting and a wrong answer only costs one match.
TAILOR_AI           backend for tailoring (default: AI_CLI). Keep this on a strong model; it's rare,
                    long structured output, and small local models fail it far more often.

Backends:
AI_CLI              claude (default) or codex: the default for both tasks
  claude            Claude Code, signed in to your Claude subscription. In Docker, run
                    `claude setup-token` once on your own machine and put the token in
                    CLAUDE_CODE_OAUTH_TOKEN. ANTHROPIC_API_KEY is removed from the CLI's
                    environment on purpose, so an API key can never be billed by accident.
  codex             Codex CLI, signed in with `codex login` (ChatGPT plan). In Docker, your
                    ~/.codex is mounted into the container.
  local             any OpenAI-compatible server on your machine: Ollama, LM Studio, llama.cpp
                    server, vLLM. LOCAL_AI_URL (default http://host.docker.internal:11434/v1, i.e.
                    Ollama on the Docker host) and LOCAL_MODEL (required, e.g. the name you pulled).
SCORE_MODEL         default: haiku (claude), the CLI default (codex), LOCAL_MODEL (local)
TAILOR_MODEL        default: opus (claude), the CLI default (codex), LOCAL_MODEL (local)
AI_DAILY_CALL_LIMIT default 500 subscription calls per rolling 24 h (claude/codex only; local calls
                    are free and don't count). Past it, /score answers 429 and tailoring waits.
                    Your plan's own usage limits are detected from the CLI's error the same way.

Security: postings are written by strangers, so the CLI must not be able to act on what they say.
Claude Code runs with no tools at all (--tools "", no MCP servers). Codex can't turn its shell off,
so it runs in a read-only sandbox (no writes, no network) in an empty directory, without your
config.toml (which could add MCP servers). Either way, verify.py checks every claim afterwards.
"""
import json
import logging
import os
import re
import subprocess
import tempfile
from decimal import Decimal
from pathlib import Path

import requests

log = logging.getLogger("resume.llm")

DEFAULT_MODELS = {"claude": ("haiku", "opus"), "codex": ("", ""), "local": ("", "")}
SUBSCRIPTION = ("claude", "codex")
CODEX_EFFORT = {"low": "low", "medium": "medium", "high": "high", "xhigh": "high", "max": "high"}


class Busy(Exception):
    """Usage-limited, overloaded, or over the daily call limit: try again later."""


class NotConnected(Exception):
    """The CLI is missing or not signed in. A setup problem, not the posting's fault."""


class ModelError(Exception):
    """The model answered but not usefully (refusal, no structured output). Retrying won't help."""


class CliError(RuntimeError):
    """The backend failed for a reason we don't recognise. Treated as transient and retried."""


def backend(task: str = "score") -> str:
    """claude | codex | local for task 'score' or 'tailor'."""
    var = f"{task.upper()}_AI"
    b = (os.environ.get(var) or os.environ.get("AI_CLI") or "claude").strip().lower()
    if b not in DEFAULT_MODELS:
        raise NotConnected(f"{var}/AI_CLI must be claude, codex or local, not {b!r}")
    return b


def _model(task: str, idx: int) -> str:
    b = backend(task)
    m = os.environ.get(f"{task.upper()}_MODEL") or DEFAULT_MODELS[b][idx]
    if b == "local":
        m = m or os.environ.get("LOCAL_MODEL", "")
        if not m:
            raise NotConnected("LOCAL_MODEL is not set: name the model your local server should run")
    return m


def score_model() -> str:
    return _model("score", 0)


def tailor_model() -> str:
    return _model("tailor", 1)


def daily_limit() -> int:
    return int(os.environ.get("AI_DAILY_CALL_LIMIT", "500"))


def calls_today(conn) -> int:
    """Subscription calls in the last 24 h. Local calls cost nothing and aren't counted."""
    return conn.execute("SELECT count(*) AS n FROM llm_calls WHERE called_at > now() - interval '24 hours' "
                        "AND model NOT LIKE 'local:%%'").fetchone()["n"]


_BUSY = re.compile(r"usage limit|rate[ _-]?limit|hit your limit|limit reached|overloaded|too many requests|"
                   r"quota|try again (later|in|at)", re.I)
_AUTH = re.compile(r"not logged in|please run /login|log ?in|invalid api key|authenticat|unauthori[sz]ed|"
                   r"oauth|credential|expired token|token (has )?expired", re.I)


def classify(text: str, status: int | None = None, who: str = "AI CLI") -> Exception:
    """Map a CLI failure to Busy, NotConnected or CliError."""
    text = (text or "").strip()
    short = text[-500:]
    if status in (429, 529) or (status or 0) >= 500 or _BUSY.search(text):
        return Busy(short or f"HTTP {status}")
    if status in (401, 403) or _AUTH.search(text):
        return NotConnected(f"{who} is not signed in: {short}")
    return CliError(short or "CLI failed with no output")


def _bin(name: str) -> str:
    return os.environ.get(f"{name.upper()}_BIN", name)


def _env() -> dict:
    env = dict(os.environ)
    env.pop("ANTHROPIC_API_KEY", None)      # never fall back to pay-per-token billing
    env.pop("OPENAI_API_KEY", None)
    return env


def _run(cmd: list[str], stdin: str, cwd: str, timeout: int) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, input=stdin, capture_output=True, text=True, cwd=cwd, env=_env(),
                              timeout=timeout)
    except FileNotFoundError as e:
        raise NotConnected(f"{cmd[0]} is not installed or not on PATH") from e
    except subprocess.TimeoutExpired as e:
        raise CliError(f"{cmd[0]} timed out after {timeout}s") from e


def _claude(model: str, system: str, user: str, schema: dict, effort: str, timeout: int) -> tuple[dict, dict]:
    cmd = [_bin("claude"), "-p", "--output-format", "json", "--json-schema", json.dumps(schema),
           "--system-prompt", system, "--tools", "", "--strict-mcp-config", "--no-session-persistence",
           "--effort", effort]
    if model:
        cmd += ["--model", model]
    with tempfile.TemporaryDirectory(prefix="resume-ai-") as cwd:      # empty: no CLAUDE.md to pick up
        proc = _run(cmd, user, cwd, timeout)
    try:
        data = json.loads(proc.stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        raise classify(proc.stderr + proc.stdout) from None
    if data.get("is_error") or proc.returncode != 0:
        raise classify(str(data.get("result") or proc.stderr), data.get("api_error_status"), "claude CLI")
    if data.get("stop_reason") == "refusal":
        raise ModelError("model declined the request")
    out = data.get("structured_output")
    if not isinstance(out, dict):
        try:
            out = json.loads(data.get("result") or "")
        except json.JSONDecodeError:
            raise ModelError("CLI returned no structured output") from None
    u = data.get("usage") or {}
    tokens_in = sum(int(u.get(k) or 0) for k in
                    ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    return out, {"input_tokens": tokens_in, "output_tokens": int(u.get("output_tokens") or 0),
                 "usd": float(data.get("total_cost_usd") or 0)}


def _codex(model: str, system: str, user: str, schema: dict, effort: str, timeout: int) -> tuple[dict, dict]:
    with tempfile.TemporaryDirectory(prefix="resume-ai-") as cwd:
        schema_path, out_path = Path(cwd, ".schema.json"), Path(cwd, ".out.json")
        schema_path.write_text(json.dumps(schema))
        cmd = [_bin("codex"), "exec", "--sandbox", "read-only", "--ephemeral", "--skip-git-repo-check",
               "--ignore-user-config", "--ignore-rules", "--color", "never", "-C", cwd,
               "--output-schema", str(schema_path), "-o", str(out_path),
               "-c", f"model_reasoning_effort={CODEX_EFFORT.get(effort, 'medium')}"]
        if model:
            cmd += ["-m", model]
        proc = _run(cmd + ["-"], f"{system}\n\n{user}", cwd, timeout)
        text = out_path.read_text() if out_path.exists() else ""
    if proc.returncode != 0 or not text.strip():
        raise classify(proc.stderr + proc.stdout, who="codex CLI")
    try:
        out = json.loads(text)
    except json.JSONDecodeError:
        raise ModelError("Codex returned invalid JSON") from None
    if not isinstance(out, dict):
        raise ModelError("Codex returned JSON that isn't an object")
    return out, {"input_tokens": 0, "output_tokens": 0, "usd": 0.0}     # codex exec doesn't report usage


def _local(model: str, system: str, user: str, schema: dict, effort: str, timeout: int) -> tuple[dict, dict]:
    url = os.environ.get("LOCAL_AI_URL", "http://host.docker.internal:11434/v1").rstrip("/")
    body = {"model": model, "stream": False, "temperature": 0,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": "result", "strict": True, "schema": schema}}}
    try:
        r = requests.post(f"{url}/chat/completions", json=body, timeout=timeout)
    except requests.ConnectionError as e:
        raise NotConnected(f"local model server at {url} is not reachable (is Ollama running?)") from e
    except requests.Timeout as e:
        raise CliError(f"local model timed out after {timeout}s") from e
    if r.status_code == 404:
        raise NotConnected(f"local server has no model {model!r} (e.g. `ollama pull {model}`): {r.text[:200]}")
    if r.status_code in (429, 503):
        raise Busy(f"local server busy: HTTP {r.status_code}")
    if r.status_code >= 400:
        raise CliError(f"local server HTTP {r.status_code}: {r.text[:300]}")
    try:
        choice = r.json()["choices"][0]
        if choice.get("finish_reason") == "length":
            raise ModelError("local model output was cut off")
        out = json.loads(choice["message"]["content"])
    except (ValueError, KeyError, IndexError, TypeError) as e:
        raise ModelError(f"local model returned unusable output: {e}") from None
    if not isinstance(out, dict):
        raise ModelError("local model returned JSON that isn't an object")
    u = r.json().get("usage") or {}
    return out, {"input_tokens": int(u.get("prompt_tokens") or 0),
                 "output_tokens": int(u.get("completion_tokens") or 0), "usd": 0.0}


BACKENDS = {"claude": _claude, "codex": _codex, "local": _local}


def call_json(conn, *, purpose: str, model: str, system: str, user: str, schema: dict,
              effort: str = "medium", timeout: int = 600) -> dict:
    """One structured-output request through the backend configured for this task. Logs it;
    raises Busy, NotConnected, ModelError or CliError."""
    b = backend("score" if purpose == "score" else "tailor")
    if b in SUBSCRIPTION and calls_today(conn) >= daily_limit():
        raise Busy(f"daily limit of {daily_limit()} subscription AI calls reached")
    out, usage = BACKENDS[b](model, system, user, schema, effort, timeout)
    # Constrained decoding isn't guaranteed everywhere (least of all on small local models).
    if missing := [k for k in schema.get("required", []) if k not in out]:
        raise ModelError(f"{b} output is missing {missing}")
    conn.execute("INSERT INTO llm_calls (purpose, model, input_tokens, output_tokens, usd) "
                 "VALUES (%s, %s, %s, %s, %s)",
                 (purpose, f"{b}:{model or 'default'}", usage["input_tokens"], usage["output_tokens"],
                  Decimal(str(usage["usd"]))))
    conn.commit()
    return out
