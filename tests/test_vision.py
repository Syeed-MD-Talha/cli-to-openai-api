"""Image (vision) support. The `claude` process is faked; nothing here uses plan usage."""
import base64
import json

import pytest
from fastapi.testclient import TestClient

import gateway
from tests.test_gateway import HEADERS, OK, TOOLS, WEATHER_CALL, FakeRun, structured

PNG = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode()
DATA_URL = f"data:image/png;base64,{PNG}"


def stream_result(result: dict) -> str:
    """What `claude -p --output-format stream-json --verbose` prints: events, the last one is the result."""
    return "\n".join([json.dumps({"type": "system", "subtype": "init"}), json.dumps({"type": "assistant"}), json.dumps(result)])


def stream_ok(text="Red"):
    return stream_result({**json.loads(OK), "result": text})


def ask(parts, **extra):
    return {"model": "haiku", "messages": [{"role": "user", "content": parts}], **extra}


IMAGE_PARTS = [
    {"type": "text", "text": "What color is this?"},
    {"type": "image_url", "image_url": {"url": DATA_URL}},
]


@pytest.fixture()
def fake(monkeypatch):
    monkeypatch.setenv("GATEWAY_API_KEY", "gw-test")
    monkeypatch.setattr(gateway, "CLAUDE_BIN", "claude")
    run = FakeRun(stdout=stream_ok())
    monkeypatch.setattr(gateway.subprocess, "run", run)
    return run


@pytest.fixture()
def client(fake):
    return TestClient(gateway.app)


def sent_message(fake) -> dict:
    return json.loads(fake.calls[0]["input"])["message"]


def test_image_request_uses_stream_json_and_sends_an_image_block(client, fake):
    r = client.post("/v1/chat/completions", json=ask(IMAGE_PARTS), headers=HEADERS)
    assert r.status_code == 200
    assert r.json()["choices"][0]["message"]["content"] == "Red"
    assert r.json()["x_claude"]["images"] == 1
    cmd = fake.calls[0]["cmd"]
    assert cmd[cmd.index("--input-format") + 1] == "stream-json"
    assert cmd[cmd.index("--output-format") + 1] == "stream-json" and "--verbose" in cmd
    assert "--no-session-persistence" in cmd and "--restricted" in cmd  # still locked down
    blocks = sent_message(fake)["content"]
    image = next(b for b in blocks if b["type"] == "image")
    assert image["source"] == {"type": "base64", "media_type": "image/png", "data": PNG}
    assert "What color is this?" in blocks[-1]["text"]  # the conversation text still goes along


def test_text_only_requests_keep_the_plain_json_path(client, fake):
    fake.stdout = OK
    client.post("/v1/chat/completions", json=ask("hi"), headers=HEADERS)
    cmd = fake.calls[0]["cmd"]
    assert cmd[cmd.index("--output-format") + 1] == "json" and "--input-format" not in cmd
    assert fake.calls[0]["input"].endswith("hi")  # plain prompt on stdin, not a JSON message


def test_http_image_url_is_passed_as_a_url_source(client, fake):
    parts = [{"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}]
    assert client.post("/v1/chat/completions", json=ask(parts), headers=HEADERS).status_code == 200
    image = next(b for b in sent_message(fake)["content"] if b["type"] == "image")
    assert image["source"] == {"type": "url", "url": "https://example.com/a.png"}


def test_image_url_as_plain_string_and_jpg_alias(client, fake):
    parts = [{"type": "image_url", "image_url": f"data:image/jpg;base64,{PNG}"}]
    assert client.post("/v1/chat/completions", json=ask(parts), headers=HEADERS).status_code == 200
    image = next(b for b in sent_message(fake)["content"] if b["type"] == "image")
    assert image["source"]["media_type"] == "image/jpeg"


def test_images_are_numbered_across_messages(client, fake):
    msgs = [
        {"role": "user", "content": [IMAGE_PARTS[1]]},
        {"role": "assistant", "content": "Got it."},
        {"role": "user", "content": [{"type": "text", "text": "Compare with this"}, IMAGE_PARTS[1]]},
    ]
    r = client.post("/v1/chat/completions", json={"model": "haiku", "messages": msgs}, headers=HEADERS)
    assert r.json()["x_claude"]["images"] == 2
    prompt = sent_message(fake)["content"][-1]["text"]
    assert "[Image 1]" in prompt and "[Image 2]" in prompt


@pytest.mark.parametrize(
    "url, expect",
    [
        ("data:image/svg+xml;base64,AAAA", "Unsupported image type"),
        ("data:image/png;base64,@@@not-base64@@@", "not valid base64"),
        ("data:image/png,rawtext", "http(s) links or base64"),
        ("file:///etc/passwd", "http(s) links or base64"),
        ("", "needs a 'url'"),
    ],
)
def test_bad_images_are_rejected_without_running_claude(client, fake, url, expect):
    parts = [{"type": "image_url", "image_url": {"url": url}}]
    r = client.post("/v1/chat/completions", json=ask(parts), headers=HEADERS)
    assert r.status_code == 400 and expect in r.json()["error"]["message"]
    assert fake.calls == []


def test_too_large_and_too_many_images(client, fake, monkeypatch):
    monkeypatch.setattr(gateway, "MAX_IMAGE_BYTES", 4)
    r = client.post("/v1/chat/completions", json=ask(IMAGE_PARTS), headers=HEADERS)
    assert r.status_code == 400 and "limit" in r.json()["error"]["message"]
    monkeypatch.setattr(gateway, "MAX_IMAGE_BYTES", 5 * 1024 * 1024)
    monkeypatch.setattr(gateway, "MAX_IMAGES", 1)
    two = [IMAGE_PARTS[1], IMAGE_PARTS[1]]
    r = client.post("/v1/chat/completions", json=ask(two), headers=HEADERS)
    assert r.status_code == 400 and "At most 1" in r.json()["error"]["message"]
    assert fake.calls == []


def test_unknown_content_part_is_rejected(client, fake):
    r = client.post("/v1/chat/completions", json=ask([{"type": "input_audio", "input_audio": {}}]), headers=HEADERS)
    assert r.status_code == 400 and "input_audio" in r.json()["error"]["message"]


def test_images_work_with_function_calling(client, fake):
    fake.stdout = [stream_result(json.loads(structured(calls=[WEATHER_CALL])))]
    r = client.post("/v1/chat/completions", json=ask(IMAGE_PARTS, tools=TOOLS), headers=HEADERS)
    assert r.status_code == 200
    call = r.json()["choices"][0]["message"]["tool_calls"][0]["function"]
    assert call["name"] == "get_weather" and json.loads(call["arguments"]) == {"city": "Paris"}
    cmd = fake.calls[0]["cmd"]
    assert "--json-schema" in cmd and "--input-format" in cmd
    assert any(b["type"] == "image" for b in sent_message(fake)["content"])


def test_streaming_with_an_image(client, fake):
    r = client.post("/v1/chat/completions", json=ask(IMAGE_PARTS, stream=True), headers=HEADERS)
    assert r.status_code == 200 and "Red" in r.text and r.text.strip().endswith("[DONE]")


def test_cli_failure_with_an_image_is_a_clean_error(client, fake):
    fake.stdout, fake.returncode, fake.stderr = "", 1, "boom"
    r = client.post("/v1/chat/completions", json=ask(IMAGE_PARTS), headers=HEADERS)
    assert r.status_code == 502

