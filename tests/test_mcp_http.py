"""The MCP server's HTTP checks, against a real server on localhost."""
import socket
import threading
import time

import pytest
import requests
import uvicorn

from jobpipeline import mcp_server

INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}}}
ACCEPT = {"Accept": "application/json, text/event-stream"}


@pytest.fixture(scope="module")
def url():
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("MCP_TOKEN", "test-token")
        mp.setenv("MCP_ALLOWED_HOSTS", "myhost.example, 100.64.0.7")
        app = mcp_server.http_app("0.0.0.0")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.1)
    yield f"http://127.0.0.1:{port}/mcp"
    srv.should_exit = True
    t.join(10)


def _post(url, **headers):
    return requests.post(url, json=INIT, headers={**ACCEPT, **headers}, timeout=10).status_code


@pytest.mark.parametrize("auth", [None, "Bearer wrong", "test-token", "Bearer "])
def test_wrong_or_missing_token(url, auth):
    assert _post(url, **({"Authorization": auth} if auth else {})) == 401


@pytest.mark.parametrize("host", [None, "myhost.example:8765", "myhost.example", "100.64.0.7:8765"])
def test_right_token_and_known_host(url, host):
    assert _post(url, Authorization="Bearer test-token", **({"Host": host} if host else {})) == 200


def test_unknown_host_or_origin(url):
    assert _post(url, Authorization="Bearer test-token", Host="evil.example:8765") == 421
    assert _post(url, Authorization="Bearer test-token", Origin="https://evil.example") == 403


def test_refuses_to_listen_beyond_localhost_without_a_token(monkeypatch):
    monkeypatch.delenv("MCP_TOKEN", raising=False)
    with pytest.raises(SystemExit, match="MCP_TOKEN"):
        mcp_server.http_app("0.0.0.0")
