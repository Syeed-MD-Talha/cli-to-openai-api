"""Offline: nothing here starts the real CLI, contacts Anthropic or touches the real settings."""
import json
import subprocess
import sys
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import core  # noqa: E402
import gateway  # noqa: E402


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_GATEWAY_HOME", str(tmp_path))
    monkeypatch.setattr(gateway, "_key", None)
    # configure() changes the shared gateway module: have monkeypatch put every value back for the other tests
    for name in ("KEY_FILE", "CLAUDE_BIN", "DEFAULT_MODEL", "DEFAULT_EFFORT"):
        monkeypatch.setattr(gateway, name, getattr(gateway, name))
    monkeypatch.setattr(gateway.app, "title", gateway.app.title)
    monkeypatch.setenv("GATEWAY_API_KEY", "")
    core.configure(core.Settings())
    monkeypatch.setattr(gateway, "CLAUDE_BIN", "claude")
    return tmp_path


def test_settings_round_trip_and_bad_files(home):
    core.Settings(gateway_port=9000, effort="high", color="teal").save()
    assert core.Settings.load() == core.Settings(gateway_port=9000, effort="high", color="teal")
    (home / "settings.json").write_text('{"gateway_port": "x", "start_mock": true, "other": 1}')
    assert core.Settings.load() == core.Settings(start_mock=True)
    for bad in ("not json", "[]"):
        (home / "settings.json").write_text(bad)
        assert core.Settings.load() == core.Settings()


@pytest.mark.parametrize("text", ["", "abc", "80", "70000", "-1"])
def test_bad_ports(text):
    with pytest.raises(ValueError):
        core.parse_port(text)


def test_replies_use_claude_codes_own_sign_in(monkeypatch):
    calls = []

    def run(cmd, **kw):
        calls.append((cmd, kw))
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": "hi"}), "")

    monkeypatch.setattr(gateway.subprocess, "run", run)
    gateway.run_claude("x", "", "haiku")
    cmd, kw = calls[0]
    assert "--bare" not in cmd and kw.get("env") is None  # nothing restricts or replaces the user's sign-in


@pytest.mark.parametrize(
    "stdout, ready, words",
    [
        ('{"loggedIn": true, "subscriptionType": "pro", "email": "me@example.com"}', True, "pro plan"),
        ('{"loggedIn": true}', True, "Signed in."),
        ('{"loggedIn": false}', False, "not signed in"),
        ("unknown command", False, "Could not ask"),
        ("[]", False, "Could not ask"),
    ],
)
def test_sign_in_status(monkeypatch, stdout, ready, words):
    monkeypatch.setattr(core.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout, ""))
    ok, text = core.sign_in_status()
    assert ok is ready and words in text and "example.com" not in text


def test_sign_in_status_without_claude_code(monkeypatch):
    monkeypatch.setattr(gateway, "CLAUDE_BIN", None)
    assert core.sign_in_status() == (False, "Claude Code is not installed on this PC. Install it, then press Check again.")


def test_model_rows_show_efforts():
    catalog = gateway.Catalog(("claude-a", "claude-b", "claude-c"), {"opus": "claude-a"}, "1", {"claude-a": "A"}, {"claude-a": ("low", "max"), "claude-b": ()})
    assert core.model_rows(catalog) == [
        {"id": "claude-a", "name": "A", "efforts": ["low", "max"], "alias": "opus"},
        {"id": "claude-b", "name": "claude-b", "efforts": [], "alias": None},
        {"id": "claude-c", "name": "claude-c", "efforts": list(gateway.EFFORTS), "alias": None},
    ]


def test_autostart_entry():
    name = "AgentGatewayTest"
    try:
        core.set_autostart(True, name)
        assert core.autostart_command(name) == core.launch_command() and "--hidden" in core.launch_command()
    finally:
        core.set_autostart(False, name)
    assert core.autostart_command(name) is None
    core.set_autostart(False, name)  # already off: fine


def test_server_start_stop_and_busy_port():
    with core.socket.socket() as s:
        s.bind((core.HOST, 0))
        port = s.getsockname()[1]
    first, second = core.LocalServer(gateway.app), core.LocalServer(core.mock_api.app)
    assert first.start(port)
    with urllib.request.urlopen(f"http://{core.HOST}:{port}/health") as r:
        assert r.status == 200
    assert not second.start(port) and "already used" in second.error
    first.stop()
    assert not first.running and second.start(port)  # the port is free again
    second.stop()


def test_activity_log_keeps_no_messages(monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setattr(gateway, "run_claude", lambda *a, **k: {"result": "secret answer"})
    log = core.ActivityLog(gateway.app, keep=2)
    client, good = TestClient(log), {"Authorization": f"Bearer {gateway.api_key()}"}
    body = {"model": "opus:high", "messages": [{"role": "user", "content": "secret question"}]}
    client.get("/health")
    assert client.post("/v1/chat/completions", json=body, headers=good).status_code == 200
    first = log.items[0]
    assert (first["model"], first["effort"], first["status"]) == ("opus", "high", 200)
    assert client.post("/v1/chat/completions", json=body).status_code == 401
    client.post("/v1/chat/completions", content=b"not json", headers=good)
    assert log.total == 3 and log.active == 0 and [i["status"] for i in log.items] == [422, 401]
    assert "secret" not in str(first) + str(log.items)


def test_same_build_shows_and_other_build_is_replaced(home):
    first = core.claim_instance("build 1")
    assert first and core.claim_instance("build 1") is None and first.requested() == "show"

    def old_copy():
        while first.requested() != "quit":
            core.time.sleep(0.05)
        first.close()

    thread = core.threading.Thread(target=old_copy)
    thread.start()
    second = core.claim_instance("build 2")
    thread.join(5)
    assert second and second.first and (home / "running.txt").read_text() == "build 2"
    assert core.claim_instance("build 3", wait_s=0.5) is None  # never closed: ask it to show instead
    second.close()
