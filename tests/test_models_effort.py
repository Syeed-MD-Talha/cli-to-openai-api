"""Model list and per-request model / reasoning effort. The `claude` process is faked."""
import json

import pytest
from fastapi.testclient import TestClient

import gateway
from tests.test_gateway import HEADERS, OK, TOOLS, WEATHER_CALL, FakeRun, structured


@pytest.fixture()
def fake(monkeypatch):
    monkeypatch.setenv("GATEWAY_API_KEY", "gw-test")
    monkeypatch.setattr(gateway, "CLAUDE_BIN", "claude")
    monkeypatch.setattr(gateway, "DEFAULT_EFFORT", None)
    run = FakeRun(stdout=OK)
    monkeypatch.setattr(gateway.subprocess, "run", run)
    return run


@pytest.fixture()
def client(fake):
    return TestClient(gateway.app)


def post(client, **body):
    return client.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "hi"}], **body}, headers=HEADERS)


def flag(fake, name):
    cmd = fake.calls[-1]["cmd"]
    return cmd[cmd.index(name) + 1] if name in cmd else None


def cli_models(*pairs, version="9.9.9"):
    """What the CLI answers to an `initialize` request."""
    models = [{"value": v, "resolvedModel": i} for v, i in pairs]
    info = {"models": models, "claude_code_version": version}
    return json.dumps({"type": "control_response", "response": {"subtype": "success", "response": info}})


NEW = cli_models(("default", "claude-opus-7"), ("haiku", "claude-haiku-6"), ("opus", "claude-opus-7"), ("claude-opus-5-5", "claude-opus-5-5"))


def listed(client):
    return [m["id"] for m in client.get("/v1/models", headers=HEADERS).json()["data"]]


def test_models_come_from_the_cli_without_a_prompt(client, fake, monkeypatch):
    monkeypatch.setattr(gateway, "_catalog", None)
    fake.stdout = NEW
    assert listed(client) == ["claude-haiku-6", "claude-opus-7", "claude-opus-5-5"]
    assert listed(client) and len(fake.calls) == 1  # cached
    assert json.loads(fake.calls[0]["input"])["type"] == "control_request"  # one line, no user message
    assert "--no-session-persistence" in fake.calls[0]["cmd"]
    current, example, source = gateway.catalog_summary()
    assert current == "claude-haiku-6, claude-opus-7" and example == "claude-opus-7" and "9.9.9" in source


def test_models_refresh_after_the_ttl_and_survive_a_failure(client, fake, monkeypatch):
    monkeypatch.setattr(gateway, "_catalog", (0.0, gateway.FALLBACK_CATALOG))  # expired
    fake.stdout = NEW
    assert "claude-opus-7" in listed(client)
    monkeypatch.setattr(gateway, "_catalog", (0.0, gateway._catalog[1]))
    fake.stdout = "not json"
    assert "claude-opus-7" in listed(client)  # keeps the last good answer
    assert len(fake.calls) == 2


@pytest.mark.parametrize(
    "stdout, raises",
    [("", None), (OK, None), ('[1]\n{"type": "control_response", "response": {}}', None), ("", OSError("gone")),
     ("", gateway.subprocess.TimeoutExpired("claude", 20))],
)  # fmt: skip
def test_models_fall_back_when_the_cli_cannot_say(client, fake, monkeypatch, stdout, raises):
    monkeypatch.setattr(gateway, "_catalog", None)
    fake.stdout, fake.raises = stdout, raises
    assert listed(client) == list(gateway.FALLBACK_MODELS.values())
    assert "out of date" in gateway.catalog_summary()[2]


def test_models_needs_the_key(client):
    assert client.get("/v1/models").status_code == 401


@pytest.mark.parametrize(
    "requested, expected",
    [
        ("claude-opus-5-5", "claude-opus-5-5"),
        ("claude-sonnet-5-5", "claude-sonnet-5-5"),
        ("haiku", "haiku"),
        ("opus", "opus"),
        ("opus5.5", "claude-opus-5-5"),
        ("Sonnet-5.5", "claude-sonnet-5-5"),
        ("haiku5.5", "claude-haiku-5-5"),
        ("haiku 5-5", "claude-haiku-5-5"),
        ("opus5.6", "claude-opus-5-6"),
        ("fable 5.2", "claude-fable-5-2"),
        ("sonnet-7", "claude-sonnet-7"),
        ("gpt-4o", gateway.DEFAULT_MODEL),
        ("", gateway.DEFAULT_MODEL),
    ],
)
def test_model_names_reach_the_cli(client, fake, requested, expected):
    assert post(client, model=requested).status_code == 200
    assert flag(fake, "--model") == expected


def test_no_effort_flag_unless_asked(client, fake):
    post(client, model="haiku")
    assert "--effort" not in fake.calls[-1]["cmd"]


@pytest.mark.parametrize(
    "extra, expected",
    [
        ({"reasoning_effort": "high"}, "high"),
        ({"reasoning_effort": "MAX"}, "max"),
        ({"reasoning": {"effort": "medium"}}, "medium"),
        ({"reasoning_effort": "minimal"}, "low"),
        ({"reasoning_effort": "none"}, "low"),
        ({"reasoning_effort": "xhigh"}, "xhigh"),
    ],
)
def test_effort_from_request_body(client, fake, extra, expected):
    r = post(client, model="opus", **extra)
    assert r.status_code == 200 and flag(fake, "--effort") == expected
    assert r.json()["x_claude"]["effort"] == expected


def test_effort_from_model_suffix(client, fake):
    assert post(client, model="claude-opus-5-5:high").status_code == 200
    assert flag(fake, "--model") == "claude-opus-5-5" and flag(fake, "--effort") == "high"
    post(client, model="opus5.5:low")
    assert flag(fake, "--model") == "claude-opus-5-5" and flag(fake, "--effort") == "low"


def test_body_effort_beats_suffix_and_suffix_beats_default(client, fake, monkeypatch):
    monkeypatch.setattr(gateway, "DEFAULT_EFFORT", "medium")
    post(client, model="opus:low", reasoning_effort="high")
    assert flag(fake, "--effort") == "high"
    post(client, model="opus:low")
    assert flag(fake, "--effort") == "low"
    post(client, model="opus")
    assert flag(fake, "--effort") == "medium"


def test_bad_effort_is_a_400_and_runs_nothing(client, fake):
    r = post(client, model="opus", reasoning_effort="extreme")
    assert r.status_code == 400 and "low, medium, high, xhigh, max" in r.json()["error"]["message"]
    assert post(client, model="opus:turbo").status_code == 400
    assert fake.calls == []


def test_effort_applies_to_function_calling_and_images(client, fake):
    fake.stdout = structured(calls=[WEATHER_CALL])
    r = post(client, model="sonnet", reasoning_effort="high", tools=TOOLS)
    assert r.status_code == 200 and flag(fake, "--effort") == "high" and "--json-schema" in fake.calls[-1]["cmd"]
    png = "data:image/png;base64,iVBORw0KGgo="
    fake.stdout = json.dumps({**json.loads(OK), "result": "x"})
    fake.stdout = "\n".join([json.dumps({"type": "system"}), fake.stdout])
    content = [{"type": "image_url", "image_url": {"url": png}}]
    client.post(
        "/v1/chat/completions",
        json={"model": "opus", "reasoning_effort": "low", "messages": [{"role": "user", "content": content}]},
        headers=HEADERS,
    )
    assert flag(fake, "--effort") == "low" and "--input-format" in fake.calls[-1]["cmd"]


def test_every_retry_keeps_the_effort(client, fake):
    fake.stdout = [structured(calls=[{"name": "nope", "arguments": {}}]), structured(calls=[WEATHER_CALL])]
    r = post(client, model="opus", reasoning_effort="high", tools=TOOLS)
    assert r.status_code == 200 and len(fake.calls) == 2
    assert all(c["cmd"][c["cmd"].index("--effort") + 1] == "high" for c in fake.calls)
