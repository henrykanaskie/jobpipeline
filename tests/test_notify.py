"""Discord posts and heartbeats against a fake `requests`."""
import pytest
import requests

from jobpipeline import notify

URL = "https://discord.example/api/webhooks/1/secret-token"


@pytest.fixture
def discord(monkeypatch):
    """discord(*statuses) queues answers; returns the list of payloads sent. Sleeps go to discord.slept."""
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", URL)
    monkeypatch.delenv("DISCORD_ALERT_WEBHOOK_URL", raising=False)
    sent, slept, queue = [], [], []

    def post(url, json, timeout):
        sent.append(json)
        r = requests.Response()
        r.status_code, r.url = queue.pop(0), url
        r.headers["Retry-After"] = "0.5" if r.status_code != 430 else "600"
        if r.status_code == 430:
            r.status_code = 429
        return r
    monkeypatch.setattr(notify.requests, "post", post)
    monkeypatch.setattr(notify.time, "sleep", slept.append)

    def push(*statuses):
        queue.extend(statuses)
        return sent
    push.slept = slept
    return push


def test_sent_and_clipped(discord):
    sent = discord(204)
    assert notify.alert("x" * 5000) is True
    assert len(sent[0]["content"]) == notify.MAX_CONTENT


def test_rate_limit_is_waited_out(discord):
    sent = discord(429, 204)
    assert notify.alert("hi") is True and len(sent) == 2 and discord.slept == [0.5]


def test_long_rate_limit_gives_up(discord):
    sent = discord(430)           # stands for a 429 with Retry-After: 600
    assert notify.alert("hi") is False and len(sent) == 1 and discord.slept == []


def test_failures_are_reported_without_the_secret_url(discord, caplog, monkeypatch):
    discord(404)
    assert notify.alert("hi") is False
    assert "HTTP 404" in caplog.text and "secret-token" not in caplog.text

    def refuse(url, timeout):
        raise requests.ConnectionError(f"failed: {url}")
    monkeypatch.setenv("HEARTBEAT_URL_CRAWLER", URL)
    monkeypatch.setattr(notify.requests, "get", refuse)
    notify.heartbeat("HEARTBEAT_URL_CRAWLER")
    assert "heartbeat failed: ConnectionError" in caplog.text and "secret-token" not in caplog.text


def test_no_webhook_is_not_sent(monkeypatch):
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("DISCORD_ALERT_WEBHOOK_URL", raising=False)
    assert notify.alert("hi") is False
