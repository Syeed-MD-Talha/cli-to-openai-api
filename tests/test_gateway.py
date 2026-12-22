"""Offline tests: the `claude` process is replaced by a scripted fake. No plan usage, no network."""
import asyncio
import json
import subprocess
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from openai import AsyncOpenAI

import gateway

HEADERS = {"Authorization": "Bearer gw-test"}
OK = json.dumps(
    {
        "type": "result",
        "is_error": False,
        "result": "Hello!",
        "total_cost_usd": 0.001,
        "usage": {"input_tokens": 5, "cache_read_input_tokens": 3, "output_tokens": 2},
    }
)


def structured(content="", calls=()):
    """What `claude -p --json-schema` returns for a function-calling request."""
    return json.dumps(
        {
            "type": "result",
            "is_error": False,
            "result": "",
            "structured_output": {"content": content, "tool_calls": list(calls)},
            "total_cost_usd": 0.001,
            "usage": {"input_tokens": 5, "cache_read_input_tokens": 3, "output_tokens": 2},
        }
    )


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Get weather for a city",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
        },
    }
]
WEATHER_CALL = {"name": "get_weather", "arguments": {"city": "Paris"}}


class FakeRun:
    """Stands in for subprocess.run; records every call. `stdout` may be a list: one item per call."""

    def __init__(self, stdout=OK, returncode=0, stderr="", raises=None):
        self.stdout, self.returncode, self.stderr, self.raises = stdout, returncode, stderr, raises
        self.calls = []

    def __call__(self, cmd, **kw):
        self.calls.append({"cmd": cmd, "cwd_existed": Path(kw["cwd"]).is_dir(), **kw})
        if self.raises:
            raise self.raises
        out = self.stdout.pop(0) if isinstance(self.stdout, list) else self.stdout
        return subprocess.CompletedProcess(cmd, self.returncode, out, self.stderr)


@pytest.fixture()
def fake(monkeypatch):
    monkeypatch.setenv("GATEWAY_API_KEY", "gw-test")
    monkeypatch.setattr(gateway, "CLAUDE_BIN", "claude")
    run = FakeRun()
    monkeypatch.setattr(gateway.subprocess, "run", run)
    return run


@pytest.fixture()
def client(fake):
    return TestClient(gateway.app)


def post(client, body, headers=HEADERS):
    return client.post("/v1/chat/completions", json=body, headers=headers)


def msgs(*pairs):
    return {"messages": [{"role": r, "content": c} for r, c in pairs]}


def arg(cmd, flag):
    return cmd[cmd.index(flag) + 1]


def test_success_shape_and_locked_down_flags(client, fake):
    r = post(client, msgs(("user", "hi")))
    body = r.json()
    assert r.status_code == 200 and body["object"] == "chat.completion"
    assert body["choices"][0]["message"] == {"role": "assistant", "content": "Hello!"}
    assert body["usage"] == {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10}
    assert body["x_claude"]["session_persisted"] is False

    call = fake.calls[0]
    cmd = call["cmd"]
    for flag in ("-p", "--no-session-persistence", "--restricted", "--strict-mcp-config", "--disable-slash-commands"):
        assert flag in cmd
    assert arg(cmd, "--tools") == "" and arg(cmd, "--permission-prompts") == "none"
    assert arg(cmd, "--output-format") == "json"
    assert call["input"] == "hi"  # prompt goes over stdin, not the command line
    assert call["cwd_existed"] and not Path(call["cwd"]).exists()  # throwaway folder is removed


def test_auth_required(client, fake):
    assert post(client, msgs(("user", "hi")), headers={}).status_code == 401
    assert post(client, msgs(("user", "hi")), headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get("/v1/models").status_code == 401
    assert client.get("/v1/models", headers=HEADERS).status_code == 200
    assert client.get("/health").json()["status"] == "ok"
    assert fake.calls == []  # unauthenticated requests never start claude


def schema_of(call):
    return json.loads(arg(call["cmd"], "--json-schema"))


def test_function_call_reply(client, fake):
    fake.stdout = structured(calls=[WEATHER_CALL])
    r = post(client, {**msgs(("user", "Weather in Paris?")), "tools": TOOLS})
    body = r.json()
    choice = body["choices"][0]
    assert r.status_code == 200 and choice["finish_reason"] == "tool_calls"
    assert choice["message"]["content"] is None
    (call,) = choice["message"]["tool_calls"]
    assert call["id"].startswith("call_") and call["type"] == "function" and call["function"]["name"] == "get_weather"
    assert json.loads(call["function"]["arguments"]) == {"city": "Paris"}
    assert body["x_claude"]["attempts"] == 1 and body["usage"]["total_tokens"] == 10

    sent = fake.calls[0]
    assert "get_weather" in arg(sent["cmd"], "--system-prompt")
    assert schema_of(sent)["properties"]["tool_calls"]["items"]["properties"]["name"]["enum"] == ["get_weather"]
    assert "--no-session-persistence" in sent["cmd"] and arg(sent["cmd"], "--tools") == ""  # still locked down


def test_function_result_round_trip(client, fake):
    fake.stdout = structured(content="It is 18C in Paris.")
    messages = [
        {"role": "user", "content": "Weather in Paris?"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": '{"city": "Paris"}'}}],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": '{"temp_c": 18}'},
    ]
    choice = post(client, {"messages": messages, "tools": TOOLS}).json()["choices"][0]
    assert choice["finish_reason"] == "stop" and choice["message"]["content"] == "It is 18C in Paris."
    assert "tool_calls" not in choice["message"]
    prompt = fake.calls[0]["input"]
    assert '[requested get_weather {"city": "Paris"}]' in prompt
    assert 'Function result (get_weather): {"temp_c": 18}' in prompt


def test_invalid_reply_is_retried_once(client, fake):
    fake.stdout = [structured(calls=[{"name": "nope", "arguments": {}}]), structured(calls=[WEATHER_CALL])]
    r = post(client, {**msgs(("user", "Weather in Paris?")), "tools": TOOLS})
    assert r.status_code == 200 and r.json()["x_claude"]["attempts"] == 2 and len(fake.calls) == 2
    assert "rejected" in fake.calls[1]["input"] and "unknown function 'nope'" in fake.calls[1]["input"]


def test_missing_required_argument_fails_after_retry(client, fake):
    fake.stdout = [structured(calls=[{"name": "get_weather", "arguments": {}}])] * 2
    r = post(client, {**msgs(("user", "Weather?")), "tools": TOOLS})
    assert r.status_code == 502 and "missing required arguments: city" in r.json()["error"]["message"]
    assert len(fake.calls) == 2


def test_tool_choice_and_parallel_options(client, fake):
    two = TOOLS + [{"type": "function", "function": {"name": "get_time", "parameters": {"type": "object", "properties": {}}}}]
    fake.stdout = structured(calls=[WEATHER_CALL])

    def calls_schema(**extra):
        fake.calls.clear()
        post(client, {**msgs(("user", "hi")), "tools": two, **extra})
        return schema_of(fake.calls[0])["properties"]["tool_calls"]

    assert "minItems" not in calls_schema()
    assert calls_schema(tool_choice="required")["minItems"] == 1
    named = calls_schema(tool_choice={"type": "function", "function": {"name": "get_weather"}})
    assert named["minItems"] == 1 and named["items"]["properties"]["name"]["enum"] == ["get_weather"]
    assert calls_schema(parallel_tool_calls=False)["maxItems"] == 1

    fake.calls.clear()
    fake.stdout = OK
    r = post(client, {**msgs(("user", "hi")), "tools": two, "tool_choice": "none"})
    assert r.status_code == 200 and "--json-schema" not in fake.calls[0]["cmd"]


def test_bad_tool_requests(client, fake):
    base = msgs(("user", "hi"))
    unknown = {"type": "function", "function": {"name": "zzz"}}
    assert post(client, {**base, "tools": TOOLS, "tool_choice": unknown}).status_code == 400
    assert post(client, {**base, "functions": [{"name": "x"}]}).status_code == 400
    assert post(client, {**base, "tools": [{"type": "nope"}]}).status_code == 400
    assert fake.calls == []


def test_multi_turn_and_system(client, fake):
    post(client, msgs(("system", "Answer in French."), ("user", "hi"), ("assistant", "salut"), ("user", "and?")))
    call = fake.calls[0]
    assert "Answer in French." in arg(call["cmd"], "--system-prompt")
    assert "User: hi" in call["input"] and "Assistant: salut" in call["input"] and call["input"].count("User:") == 2


def test_long_system_goes_through_stdin(client, fake):
    long_system = "rule " * 3000
    post(client, msgs(("system", long_system), ("user", "hi")))
    call = fake.calls[0]
    assert long_system not in arg(call["cmd"], "--system-prompt") and long_system in call["input"]


@pytest.mark.parametrize(
    "requested, expected",
    [("gpt-4o", "haiku"), ("sonnet", "sonnet"), ("claude-opus-5-5", "claude-opus-5-5"), ("", "haiku")],
)
def test_model_mapping(client, fake, requested, expected):
    post(client, {**msgs(("user", "hi")), "model": requested})
    assert arg(fake.calls[0]["cmd"], "--model") == expected


def test_bad_messages(client, fake):
    assert post(client, {"messages": []}).status_code == 400
    assert post(client, msgs(("assistant", "x"))).status_code == 400
    assert post(client, msgs(("user", "x"), ("narrator", "y"))).status_code == 400
    assert fake.calls == []


def test_cli_failures_map_to_http_errors(client, monkeypatch):
    def run_with(**kw):
        monkeypatch.setattr(gateway.subprocess, "run", FakeRun(**kw))
        return post(client, msgs(("user", "hi")))

    assert run_with(stdout=json.dumps({"is_error": True, "result": "Something broke"})).status_code == 502
    assert run_with(stdout=json.dumps({"is_error": True, "result": "Claude usage limit reached"})).status_code == 429
    assert run_with(stdout="", returncode=1, stderr="not logged in").status_code == 502
    assert run_with(raises=subprocess.TimeoutExpired("claude", 1)).status_code == 504


def test_gateway_key_is_created_once_and_can_rotate(monkeypatch, tmp_path):
    monkeypatch.delenv("GATEWAY_API_KEY", raising=False)
    monkeypatch.setattr(gateway, "KEY_FILE", tmp_path / "key.txt")
    monkeypatch.setattr(gateway, "_key", None)
    first = gateway.api_key()
    assert first.startswith("gw-") and (tmp_path / "key.txt").read_text().strip() == first
    monkeypatch.setattr(gateway, "_key", None)  # simulate a restart
    assert gateway.api_key() == first
    assert gateway.api_key(rotate=True) != first


def test_official_openai_client_works_including_streaming(fake):
    async def go():
        http = httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway.app), base_url="http://test")
        oa = AsyncOpenAI(base_url="http://test/v1", api_key="gw-test", http_client=http)
        messages = [{"role": "user", "content": "hi"}]
        plain = await oa.chat.completions.create(model="haiku", messages=messages)
        stream = await oa.chat.completions.create(model="haiku", messages=messages, stream=True)
        return plain.choices[0].message.content, "".join([c.choices[0].delta.content or "" async for c in stream])

    assert asyncio.run(go()) == ("Hello!", "Hello!")


def test_official_openai_client_gets_tool_calls_streamed_and_not(fake):
    fake.stdout = structured(calls=[WEATHER_CALL])

    async def go():
        http = httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway.app), base_url="http://test")
        oa = AsyncOpenAI(base_url="http://test/v1", api_key="gw-test", http_client=http)
        messages = [{"role": "user", "content": "Weather in Paris?"}]
        plain = await oa.chat.completions.create(model="haiku", messages=messages, tools=TOOLS)
        stream = await oa.chat.completions.create(model="haiku", messages=messages, tools=TOOLS, stream=True)
        name, args, finish = "", "", None
        async for c in stream:
            choice = c.choices[0]
            for tc in choice.delta.tool_calls or []:
                name += tc.function.name or ""
                args += tc.function.arguments or ""
            finish = choice.finish_reason or finish
        return plain.choices[0].message.tool_calls[0].function.name, name, json.loads(args), finish

    assert asyncio.run(go()) == ("get_weather", "get_weather", {"city": "Paris"}, "tool_calls")
