"""Claude sometimes tries to run the caller's functions as its own tools, gets "No such tool available" and then
tells the user the functions failed. The gateway must reject that reply and retry. `run_claude` is mocked."""
import json

import pytest
from fastapi.testclient import TestClient

import gateway
from tests.test_vision import stream_result
from tests.test_gateway import HEADERS, structured

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "fusion__run_script",
            "description": "Run a Fusion script",
            "parameters": {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]},
        },
    }
]
CALL = {"name": "fusion__run_script", "arguments": {"code": "print(1)"}}
FAILED = "I'm sorry, every Fusion tool call failed with: No such tool available: fusion__run_script."


def result(content="", calls=(), **extra):
    """What run_claude returns for a function-calling request."""
    return {"result": "", "structured_output": {"content": content, "tool_calls": list(calls)}, "usage": {}, **extra}


class FakeClaude:
    """Stands in for gateway.run_claude; returns one scripted result per call and records the prompts."""

    def __init__(self, *results):
        self.results, self.prompts = list(results), []

    def __call__(self, prompt, *args, **kw):
        self.prompts.append(prompt)
        return self.results.pop(0)


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("GATEWAY_API_KEY", "gw-test")
    return TestClient(gateway.app)


def ask(client, text="Build a box in Fusion"):
    body = {"model": "haiku", "messages": [{"role": "user", "content": text}], "tools": TOOLS}
    return client.post("/v1/chat/completions", json=body, headers=HEADERS)


def test_no_such_tool_reply_is_retried_with_a_correction(client, monkeypatch):
    fake = FakeClaude(result(FAILED), result(calls=[CALL]))
    monkeypatch.setattr(gateway, "run_claude", fake)
    r = ask(client)
    assert r.status_code == 200
    body = r.json()
    assert body["x_claude"]["attempts"] == 2
    message = body["choices"][0]["message"]
    assert body["choices"][0]["finish_reason"] == "tool_calls"
    assert message["tool_calls"][0]["function"]["name"] == "fusion__run_script"
    retry = fake.prompts[1]
    assert "rejected" in retry and "belong to the API caller" in retry and "tool_calls" in retry


@pytest.mark.parametrize(
    "extra",
    [
        {"permission_denials": [{"tool_name": "fusion__run_script", "tool_use_id": "x", "tool_input": {}}]},
        {"native_tool_uses": ["mcp__fusion__run_script"]},
    ],
)
def test_native_attempt_without_tool_calls_is_retried(client, monkeypatch, extra):
    fake = FakeClaude(result("The script could not run.", **extra), result(calls=[CALL]))
    monkeypatch.setattr(gateway, "run_claude", fake)
    r = ask(client)
    assert r.status_code == 200 and r.json()["x_claude"]["attempts"] == 2
    assert "fusion__run_script as a tool of your own session" in fake.prompts[1]


def test_native_attempt_followed_by_a_proper_request_is_accepted(client, monkeypatch):
    fake = FakeClaude(result(calls=[CALL], native_tool_uses=["fusion__run_script"]))
    monkeypatch.setattr(gateway, "run_claude", fake)
    r = ask(client)
    assert r.status_code == 200 and r.json()["x_claude"]["attempts"] == 1


def test_persistent_no_such_tool_reply_fails_cleanly(client, monkeypatch):
    monkeypatch.setattr(gateway, "run_claude", FakeClaude(result(FAILED), result(FAILED)))
    r = ask(client)
    assert r.status_code == 502 and "No such tool available" in r.json()["error"]["message"]


def test_quoting_the_phrase_from_the_conversation_is_allowed(client, monkeypatch):
    """If the phrase is already in the conversation (say, a real function result), repeating it is fine."""
    fake = FakeClaude(result("The server said: No such tool available."))
    monkeypatch.setattr(gateway, "run_claude", fake)
    r = ask(client, "My server printed 'No such tool available'. What does that mean?")
    assert r.status_code == 200 and r.json()["x_claude"]["attempts"] == 1


def test_plain_text_replies_are_unaffected(client, monkeypatch):
    monkeypatch.setattr(gateway, "run_claude", FakeClaude(result("Done, the box is 10 mm.")))
    r = ask(client)
    assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "Done, the box is 10 mm."


def test_stream_json_tool_use_events_are_collected():
    """With images the CLI streams events; tool_use blocks in assistant events are kept for the check."""
    events = [
        json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "fusion__run_script"}]}}),
        stream_result(json.loads(structured("Tools failed."))),
    ]
    data = gateway._parse_result("\n".join(events), streamed=True)
    assert data["native_tool_uses"] == ["fusion__run_script"] and data["structured_output"]["content"] == "Tools failed."
    plain = gateway._parse_result(stream_result(json.loads(structured("ok"))), streamed=True)
    assert "native_tool_uses" not in plain
