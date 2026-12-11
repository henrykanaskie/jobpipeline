"""Thin wrapper over the Anthropic Messages API: JSON-schema output, cost logging, a daily cap.

ANTHROPIC_API_KEY       required (an API key, not a Claude subscription: this runs unattended)
SCORE_MODEL             default claude-haiku-5-5 (cheap; it runs on every pre-filtered posting)
TAILOR_MODEL            default claude-opus-5-5  (runs only on matches)
RESUME_DAILY_BUDGET_USD default 5; past it, /score answers 429 and tailoring waits
"""
import json
import logging
import os
from decimal import Decimal

import anthropic


log = logging.getLogger("resume.llm")

SCORE_MODEL = os.environ.get("SCORE_MODEL", "claude-haiku-5-5")
TAILOR_MODEL = os.environ.get("TAILOR_MODEL", "claude-opus-5-5")

# USD per million tokens (input, output). Unknown models are charged at the highest rate here
# so the cap errs on the side of stopping early.
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
}
_FALLBACK_PRICE = (8.00, 40.00)


class Busy(Exception):
    """Rate-limited, overloaded, unreachable, or over the daily budget: try again later."""


class ModelError(Exception):
    """The model answered but not usefully (refusal, truncated, bad JSON). Retrying won't help."""


def daily_budget() -> float:
    return float(os.environ.get("RESUME_DAILY_BUDGET_USD", "5"))


def cost(model: str, input_tokens: int, output_tokens: int) -> float:
    pin, pout = PRICES.get(model, _FALLBACK_PRICE)
    return (input_tokens * pin + output_tokens * pout) / 1_000_000


def spent_today(conn) -> float:
    row = conn.execute("SELECT COALESCE(sum(usd), 0) AS s FROM llm_calls "
                       "WHERE called_at > now() - interval '24 hours'").fetchone()
    return float(row["s"])


_client: anthropic.Anthropic | None = None


def client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        _client = anthropic.Anthropic(max_retries=2, timeout=300)
    return _client


def call_json(conn, *, purpose: str, model: str, system: str, user: str, schema: dict,
              effort: str = "medium", max_tokens: int = 16000) -> dict:
    """One structured-output request. Logs its cost; raises Busy or ModelError."""
    if spent_today(conn) >= daily_budget():
        raise Busy(f"daily budget of ${daily_budget():.2f} reached")
    try:
        resp = client().messages.create(
            model=model,
            max_tokens=max_tokens,
            # The system prompt (rules + your profile) is identical across calls: cache it.
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": user}],
            output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
        )
    except anthropic.RateLimitError as e:
        raise Busy(f"rate limited: {e.message}") from e
    except anthropic.APIConnectionError as e:          # includes timeouts
        raise Busy(f"cannot reach the API: {e}") from e
    except anthropic.APIStatusError as e:
        if e.status_code >= 500:                       # 529 overloaded, 5xx
            raise Busy(f"API error {e.status_code}: {e.message}") from e
        raise                                          # 400/401/403/404: a bug or bad config; surface it

    u = resp.usage
    # Cache writes bill at ~1.25x and reads at ~0.1x; count both as input so the cap stays conservative.
    tokens_in = u.input_tokens + (u.cache_creation_input_tokens or 0) + (u.cache_read_input_tokens or 0)
    usd = cost(model, tokens_in, u.output_tokens)
    conn.execute("INSERT INTO llm_calls (purpose, model, input_tokens, output_tokens, usd) "
                 "VALUES (%s, %s, %s, %s, %s)", (purpose, model, tokens_in, u.output_tokens, Decimal(str(usd))))
    conn.commit()

    if resp.stop_reason == "refusal":
        raise ModelError("model declined the request")
    if resp.stop_reason == "max_tokens":
        raise ModelError("model output was cut off at max_tokens")
    text = next((b.text for b in resp.content if b.type == "text"), "")
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise ModelError(f"model returned invalid JSON: {e}") from e
