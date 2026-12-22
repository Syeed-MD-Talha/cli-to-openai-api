"""OpenAI-compatible gateway backed by the Claude Code CLI (no Anthropic API key needed).

Your agent  --Bearer <gateway key>-->  POST /v1/chat/completions  (this file, port 8002)
            --> `claude -p ...` (one throwaway headless run per request, nothing saved)

Every request runs Claude Code in a locked-down, no-trace mode:
  --no-session-persistence   the session is never written to disk (nothing to delete afterwards)
  --restricted + --tools ""  no tools at all, and your settings/hooks files are ignored
  --strict-mcp-config        none of your MCP servers are loaded
  fresh empty temp folder as the working directory, removed after the call

Images (OpenAI `image_url` content parts: base64 data URLs or http(s) URLs) are passed to Claude as
image blocks. Function calling (OpenAI `tools`) is emulated: the functions are described to Claude, which must
answer with a JSON object (enforced with --json-schema) that is either a list of function calls or
a text reply. The gateway turns that into standard `tool_calls`. It never runs your functions.

The "gateway key" is a token this server makes up to guard itself. It is NOT an Anthropic key.
It is saved in gateway_key.txt so it stays the same between restarts.

Run:  python gateway.py            (http://127.0.0.1:8002/v1)
      python gateway.py --new-key  (rotate the gateway key)

Uses your own Claude plan through your own `claude` login, so keep this on your machine for your
own testing: don't expose it to the internet or hand the key to other people.
"""
import argparse
import base64
import binascii
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import Body, FastAPI, Header
from dotenv import load_dotenv
from fastapi.responses import JSONResponse, StreamingResponse


def find_cli() -> str | None:
    """The Claude Code program to run: CLAUDE_BIN, else `claude` on PATH, else the native installer's folder.

    On Windows this is always a real .exe. npm puts a claude.cmd on PATH, and Windows runs .cmd files through cmd.exe,
    where text from a request (model, system prompt) could run as a command. So the claude.exe behind it is used instead.
    """
    asked = os.getenv("CLAUDE_BIN")
    path = (shutil.which(asked) or asked) if asked else shutil.which("claude")
    if os.name != "nt":
        return path
    options = [Path.home() / ".local" / "bin" / "claude.exe"] if not asked else []
    if path:
        behind_npm = Path(path).parent / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
        options = [Path(path), behind_npm, *options]
    return next((str(p) for p in options if p.suffix.lower() == ".exe" and p.is_file()), None)


load_dotenv(Path(__file__).parent / ".env")  # settings can live in .env; real environment variables win
KEY_FILE = Path(__file__).parent / "gateway_key.txt"
DEFAULT_MODEL = os.getenv("GATEWAY_MODEL", "haiku")  # alias (haiku/sonnet/opus) or full model id
TIMEOUT_S = int(os.getenv("GATEWAY_TIMEOUT", "180"))  # per claude run
MAX_PARALLEL = int(os.getenv("GATEWAY_MAX_PARALLEL", "2"))  # simultaneous claude processes
CLAUDE_BIN = find_cli()
MODEL_ALIASES = {"haiku", "sonnet", "opus", "fable"}
# /v1/models asks the CLI what it offers (see model_catalog). This is only used when the CLI can't say.
FALLBACK_MODELS = {"haiku": "claude-haiku-5-5", "sonnet": "claude-sonnet-5-5", "opus": "claude-opus-5-5"}
MODELS_TTL_S = 3600  # ask the CLI again after this long, so a `claude update` shows up without a restart
MODELS_RETRY_S = 60  # ... or this long, if asking failed
MODELS_TIMEOUT_S = 20
EFFORTS = ("low", "medium", "high", "xhigh", "max")  # what `claude --effort` accepts
EFFORT_ALIASES = {"none": "low", "minimal": "low"}  # OpenAI's lowest settings -> the CLI's lowest
DEFAULT_EFFORT = os.getenv("GATEWAY_EFFORT", "").strip().lower() or None  # unset = the CLI's own default
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # no console flashing up when run from a windowed app
MAX_ATTEMPTS = 2  # function-calling replies are validated; one retry if Claude gets it wrong
IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
MAX_IMAGES = 8  # per request
MAX_IMAGE_BYTES = 5 * 1024 * 1024  # the API's limit for one image

SYSTEM = (
    "You are the language model behind a chat completion API. You have no tools and cannot access "
    "files, the web or the machine you run on. Reply with only the answer, in plain text, with no "
    "preamble about being Claude Code."
)
TOOLS_INTRO = (
    "You are the language model behind a chat completion API that supports function calling.\n"
    "Your ONLY output is the required JSON object with two fields:\n"
    "- tool_calls: requests for the API caller's functions (listed below). These are NOT tools in your "
    "own session and you cannot run them. You request one by writing it in tool_calls; the caller runs it "
    "and sends the result back in the next message.\n"
    "- content: your text reply to the user.\n"
    "Rules: if the request needs data or an action that a listed function provides, you MUST request it in "
    "tool_calls (several at once is fine) and leave content empty. Never say a function is unavailable and "
    "never invent a function result. When function results are already in the conversation, use them and "
    "answer in content with tool_calls empty. If no function is needed, answer in content with tool_calls empty."
)
MINIMAL_SYSTEM = "You are the language model behind a chat completion API. Follow the instructions in the user message."
MAX_SYSTEM_ARG = 8000  # longer system text goes through stdin (Windows limits command lines)

_slots = threading.BoundedSemaphore(MAX_PARALLEL)
_key: str | None = None


class GatewayError(Exception):
    def __init__(self, status: int, message: str, kind: str = "api_error"):
        super().__init__(message)
        self.status, self.message, self.kind = status, message, kind


# --------------------------------------------------------------------------- gateway key
def api_key(rotate: bool = False) -> str:
    """The key callers must send. Env GATEWAY_API_KEY wins; else gateway_key.txt (created on first use)."""
    global _key
    if os.getenv("GATEWAY_API_KEY"):
        return os.environ["GATEWAY_API_KEY"]
    if _key is None or rotate:
        if KEY_FILE.exists() and not rotate:
            _key = KEY_FILE.read_text().strip()
        else:
            _key = "gw-" + secrets.token_urlsafe(32)
            KEY_FILE.write_text(_key + "\n")
    return _key


def authorized(authorization: str | None) -> bool:
    token = (authorization or "").removeprefix("Bearer ").strip()
    return secrets.compare_digest(token.encode(), api_key().encode())


# --------------------------------------------------------------------------- messages -> prompt
def _image_block(part: dict) -> dict:
    """One OpenAI `image_url` part -> a Claude image block (base64 data URL, or an http(s) URL Claude fetches)."""
    ref = part.get("image_url")
    url = ref.get("url") if isinstance(ref, dict) else ref
    if not isinstance(url, str) or not url:
        raise GatewayError(400, "An image_url part needs a 'url'.")
    if url.startswith(("http://", "https://")):
        return {"type": "image", "source": {"type": "url", "url": url}}
    header, _, data = url.partition(",")
    if not (url.startswith("data:") and header.endswith(";base64")):
        raise GatewayError(400, "Image URLs must be http(s) links or base64 data URLs (data:image/png;base64,...).")
    media_type = header[len("data:") : -len(";base64")].lower().replace("image/jpg", "image/jpeg")
    if media_type not in IMAGE_TYPES:
        raise GatewayError(400, f"Unsupported image type '{media_type}'. Use JPEG, PNG, GIF or WebP.")
    data = "".join(data.split())
    try:
        size = len(base64.b64decode(data, validate=True))
    except (binascii.Error, ValueError):
        raise GatewayError(400, "The image data is not valid base64.")
    if size > MAX_IMAGE_BYTES:
        raise GatewayError(400, f"An image is {size // 1024 // 1024} MB; the limit is {MAX_IMAGE_BYTES // 1024 // 1024} MB.")
    return {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}}


def _content(content, images: list) -> str:
    """Message content -> text. Images are appended to `images` and replaced by an [Image N] marker."""
    if not isinstance(content, list):
        return content or ""
    out = []
    for part in content:
        kind = part.get("type") if isinstance(part, dict) else None
        if kind == "text":
            out.append(part.get("text", ""))
        elif kind == "image_url":
            if len(images) >= MAX_IMAGES:
                raise GatewayError(400, f"At most {MAX_IMAGES} images per request.")
            images.append(_image_block(part))
            out.append(f"[Image {len(images)}]")
        else:
            raise GatewayError(400, f"Content part type '{kind}' is not supported (only text and image_url).")
    return "\n".join(out)


def render(messages: list) -> tuple[str, str, list]:
    """OpenAI messages -> (client system text, prompt for claude -p, images). Tool calls and results become text."""
    system, turns, names, images = [], [], {}, []
    for m in messages:
        role, content = m.get("role"), _content(m.get("content"), images)
        if role in ("system", "developer"):
            system.append(content)
        elif role == "user":
            turns.append(("user", content))
        elif role == "assistant":
            parts = [content] if content else []
            for call in m.get("tool_calls") or []:
                fn = call.get("function") or {}
                names[call.get("id")] = fn.get("name")
                parts.append(f"[requested {fn.get('name')} {fn.get('arguments') or '{}'}]")
            turns.append(("assistant", "\n".join(parts)))
        elif role == "tool":
            name = names.get(m.get("tool_call_id")) or m.get("name") or "unknown"
            turns.append(("tool", f"Function result ({name}): {content}"))
        else:
            raise GatewayError(400, f"Messages with role '{role}' are not supported.")
    if not turns or turns[-1][0] not in ("user", "tool"):
        raise GatewayError(400, "'messages' must end with a user or tool message.")
    if len(turns) == 1 and turns[0][0] == "user":
        prompt = turns[0][1]
    else:
        lines = [f"User: {c}" if r == "user" else f"Assistant: {c}" if r == "assistant" else c for r, c in turns]
        prompt = "Conversation so far:\n\n" + "\n\n".join(lines) + "\n\nWrite only the assistant's next reply."
    return "\n\n".join(system), prompt, images


# --------------------------------------------------------------------------- function calling
def parse_tools(body: dict) -> tuple[list[dict], bool]:
    """Returns (tools to offer, must call at least one)."""
    if body.get("functions"):
        raise GatewayError(400, "'functions' is deprecated; send 'tools' instead.")
    tools = []
    for t in body.get("tools") or []:
        fn = t.get("function") if isinstance(t, dict) and t.get("type") == "function" else None
        if not fn or not fn.get("name"):
            raise GatewayError(400, "Each tool must look like {'type': 'function', 'function': {'name': ...}}.")
        tools.append(
            {
                "name": fn["name"],
                "description": fn.get("description", ""),
                "parameters": fn.get("parameters") or {"type": "object", "properties": {}},
            }
        )
    choice = body.get("tool_choice", "auto")
    if not tools or choice == "none":
        return [], False
    if isinstance(choice, dict):
        name = (choice.get("function") or {}).get("name")
        tools = [t for t in tools if t["name"] == name]
        if not tools:
            raise GatewayError(400, f"tool_choice names an unknown function '{name}'.")
        return tools, True
    return tools, choice == "required"


def tool_prompt(tools: list[dict], force: bool) -> str:
    listing = "\n".join(
        f"- {t['name']}: {t['description']}\n  Parameters (JSON Schema): {json.dumps(t['parameters'])}" for t in tools
    )
    must = "\nYou MUST request at least one function in tool_calls this turn." if force else ""
    return f"{TOOLS_INTRO}{must}\n\nFunctions the caller provides:\n{listing}"


def tool_schema(tools: list[dict], force: bool, single: bool) -> dict:
    calls = {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "enum": [t["name"] for t in tools]},
                "arguments": {"type": "object"},
            },
            "required": ["name", "arguments"],
            "additionalProperties": False,
        },
    }
    if force:
        calls["minItems"] = 1
    if single:
        calls["maxItems"] = 1
    return {
        "type": "object",
        "properties": {"content": {"type": "string"}, "tool_calls": calls},
        "required": ["content", "tool_calls"],
        "additionalProperties": False,
    }


def check_output(out, tools: list[dict], force: bool, single: bool) -> str | None:
    """None if Claude's structured reply is usable, else a short reason."""
    if not isinstance(out, dict) or not isinstance(out.get("tool_calls"), list) or not isinstance(out.get("content"), str):
        return "it was not the required JSON object"
    by_name = {t["name"]: t for t in tools}
    for call in out["tool_calls"]:
        tool = by_name.get(call.get("name"))
        if tool is None:
            return f"unknown function '{call.get('name')}'"
        args = call.get("arguments")
        if not isinstance(args, dict):
            return f"arguments for '{tool['name']}' must be a JSON object"
        missing = [k for k in tool["parameters"].get("required", []) if k not in args]
        if missing:
            return f"'{tool['name']}' is missing required arguments: {', '.join(missing)}"
    if force and not out["tool_calls"]:
        return "you must request at least one function"
    if single and len(out["tool_calls"]) > 1:
        return "only one function call is allowed"
    return None


_NO_SUCH_TOOL = re.compile(r"no such tool available", re.I)


def _native_attempts(data: dict, tools: list[dict]) -> list[str]:
    """Offered function names Claude tried to run as tools of its own session (which has none)."""
    offered = {t["name"] for t in tools}
    tried = list(data.get("native_tool_uses") or [])  # from stream-json events, see _parse_result
    tried += [d.get("tool_name") for d in data.get("permission_denials") or [] if isinstance(d, dict)]
    found = []
    for name in tried:
        # match the bare name and prefixed forms such as "mcp__fusion__run_script"
        hit = next((o for o in offered if isinstance(name, str) and (name == o or name.endswith("__" + o))), None)
        if hit and hit not in found:
            found.append(hit)
    return found


def check_native_tool_use(data: dict, out: dict, tools: list[dict], prompt: str) -> str | None:
    """None unless Claude tried to run the caller's functions itself instead of requesting them in tool_calls.

    Claude Code has no tools here (--tools ""), so such an attempt gets "No such tool available", and Claude
    then tends to tell the user that the functions failed. The caller's functions never ran, so that reply is wrong.
    """
    names = _native_attempts(data, tools)
    said_no_tool = bool(_NO_SUCH_TOOL.search(out.get("content") or "")) and not _NO_SUCH_TOOL.search(prompt)
    if out.get("tool_calls") and not said_no_tool:
        return None  # it may have stumbled first, but it did request the functions properly
    if not names and not said_no_tool:
        return None
    which = ", ".join(names) or "the caller's functions"
    return (
        f"you tried to run {which} as a tool of your own session and got 'No such tool available'. "
        "Those functions belong to the API caller and have NOT failed; they never ran. You cannot run them and "
        "must not report them as unavailable. To use one, request it in tool_calls (name and arguments) and the "
        "caller will run it and send back the result"
    )


def complete_with_tools(prompt, client_system, model, tools, force, single, images=None, effort=None):
    """Run claude with the function-call schema, validating and retrying once. Returns (out, usage, cost, attempts)."""
    schema, base = tool_schema(tools, force, single), tool_prompt(tools, force)
    usage, cost, problem = [0, 0], 0.0, None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        ask = prompt if not problem else f"{prompt}\n\nYour previous reply was rejected ({problem}). Reply again with a valid response."
        data = run_claude(ask, client_system, model, schema, base, images, effort)
        used = _tokens(data)
        usage = [usage[0] + used[0], usage[1] + used[1]]
        cost += data.get("total_cost_usd") or 0
        out = data.get("structured_output")
        if out is None:
            try:
                out = json.loads(data.get("result") or "")
            except ValueError:
                out = None
        problem = check_output(out, tools, force, single) or check_native_tool_use(data, out, tools, prompt)
        if not problem:
            return out, usage, cost, attempt
    raise GatewayError(502, f"Claude returned an invalid function-call reply {MAX_ATTEMPTS} times: {problem}")


# --------------------------------------------------------------------------- Claude Code CLI
def _tokens(data: dict) -> tuple[int, int]:
    usage = data.get("usage") or {}
    prompt = sum(usage.get(k, 0) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    return prompt, usage.get("output_tokens", 0)


def _parse_result(stdout: str, streamed: bool) -> dict:
    """The CLI's final result object: one JSON document, or the last `result` event when streamed."""
    if not streamed:
        try:
            data = json.loads(stdout)
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}
    data, tool_uses = {}, []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "result":
            data = event
        elif event.get("type") == "assistant":  # note tool_use attempts (the session has no tools)
            message = event.get("message")
            for block in (message.get("content") if isinstance(message, dict) else None) or []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    tool_uses.append(block.get("name"))
    if data and tool_uses:
        data["native_tool_uses"] = tool_uses
    return data


@dataclass(frozen=True)
class Catalog:
    ids: tuple[str, ...]  # full model ids, the current model of each family first
    aliases: dict[str, str]  # "opus" -> the id that alias means right now
    cli_version: str | None = None  # None = the built-in fallback list
    names: dict[str, str] = field(default_factory=dict)  # id -> "Opus 5.6"
    efforts: dict[str, tuple[str, ...]] = field(default_factory=dict)  # id -> levels it accepts; () = not adjustable


FALLBACK_CATALOG = Catalog(tuple(FALLBACK_MODELS.values()), FALLBACK_MODELS)
_catalog_lock = threading.Lock()
_catalog: tuple[float, Catalog] | None = None  # (good until, catalog)


def _fetch_catalog() -> Catalog | None:
    """Ask the CLI which models it offers. No prompt is sent, so this uses none of the plan's limits."""
    if not CLAUDE_BIN:
        return None
    cmd = [
        CLAUDE_BIN, "-p",
        "--no-session-persistence",
        "--restricted",
        "--tools", "",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
    ]  # fmt: skip
    ask = json.dumps({"type": "control_request", "request_id": "models", "request": {"subtype": "initialize"}}) + "\n"
    try:
        with tempfile.TemporaryDirectory(prefix="gw-") as cwd:
            proc = subprocess.run(
                cmd, input=ask, capture_output=True, text=True, encoding="utf-8", timeout=MODELS_TIMEOUT_S, cwd=cwd,
                creationflags=NO_WINDOW,
            )  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return None
    for line in proc.stdout.splitlines():
        try:
            event = json.loads(line)
            if event["type"] != "control_response":
                continue
            info = event["response"]["response"]
            # "default" repeats another entry, so it goes last and is dropped as a duplicate
            entries = sorted(info["models"], key=lambda m: m["value"] == "default")
            found = [(m["value"], m.get("resolvedModel") or m["value"]) for m in entries]
            names = {i: m.get("displayName") or i for (v, i), m in zip(found, entries) if v != "default"}
            efforts = {i: tuple(m.get("supportedEffortLevels") or ()) for (_, i), m in zip(found, entries)}
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        ids = tuple(dict.fromkeys(i for _, i in found if i.startswith("claude-")))
        if ids:
            aliases = {v: i for v, i in found if v in MODEL_ALIASES}
            return Catalog(ids, aliases, str(info.get("claude_code_version") or "unknown"), names, efforts)
    return None


def model_catalog(refresh: bool = False) -> Catalog:
    """The models the installed CLI offers, cached (`refresh` asks again now). If asking fails: the last good answer, else the fallback."""
    global _catalog
    with _catalog_lock:
        now = time.monotonic()
        if refresh or _catalog is None or now >= _catalog[0]:
            fresh = _fetch_catalog()
            last = _catalog[1] if _catalog else FALLBACK_CATALOG
            _catalog = (now + (MODELS_TTL_S if fresh else MODELS_RETRY_S), fresh or last)
        return _catalog[1]


def catalog_summary() -> tuple[str, str, str]:
    """For the start-up messages: (current models, an example id, where the list came from)."""
    catalog = model_catalog()
    current = list(catalog.aliases.values()) or list(catalog.ids)
    source = (
        f"from Claude Code {catalog.cli_version}; run `claude update` to get newer ones"
        if catalog.cli_version
        else "built-in list; Claude Code could not be asked, so it may be out of date"
    )
    return ", ".join(current), catalog.aliases.get("opus", current[0]), source


_LABEL = re.compile(r"^(haiku|sonnet|opus|fable)[\s_-]*(\d{1,2})(?:[.-](\d{1,2}))?$")


def parse_model(requested: str) -> tuple[str, str | None]:
    """The request's `model` -> (model for the CLI, effort written after a colon, e.g. "opus:high").

    Aliases and `claude-*` ids pass through; "opus5.5" style labels (any version) become the full id; anything else
    (like "gpt-4o") falls back to the default model.
    """
    name, _, suffix = requested.strip().lower().partition(":")
    label = _LABEL.match(name)
    if label:
        name = "-".join(["claude", *filter(None, label.groups())])
    return (name if name in MODEL_ALIASES or name.startswith("claude-") else DEFAULT_MODEL), suffix or None


def resolve_effort(body: dict, suffix: str | None) -> str | None:
    """Reasoning effort for this request: `reasoning_effort` (or `reasoning.effort`), else the model suffix, else GATEWAY_EFFORT."""
    reasoning = body.get("reasoning")
    asked = body.get("reasoning_effort") or (reasoning.get("effort") if isinstance(reasoning, dict) else None)
    effort = str(asked or suffix or DEFAULT_EFFORT or "").strip().lower()
    if not effort:
        return None
    effort = EFFORT_ALIASES.get(effort, effort)
    if effort not in EFFORTS:
        raise GatewayError(400, f"Unknown reasoning effort '{effort}'. Use one of: {', '.join(EFFORTS)}.")
    return effort


def run_claude(
    prompt: str,
    client_system: str,
    model: str,
    schema: dict | None = None,
    base: str = SYSTEM,
    images: list | None = None,
    effort: str | None = None,
) -> dict:
    """One throwaway headless Claude Code run. Returns the CLI's JSON result."""
    if not CLAUDE_BIN:
        raise GatewayError(500, "The `claude` CLI was not found. Update Claude Code, or set CLAUDE_BIN to claude.exe.", "server_error")
    full = f"{base}\n\n{client_system}" if client_system else base
    if len(full) <= MAX_SYSTEM_ARG:
        system = full
    else:  # too long for a command line: send it with the prompt instead
        system, prompt = MINIMAL_SYSTEM, f"Instructions:\n{full}\n\n{prompt}"
    cmd = [
        CLAUDE_BIN, "-p",
        "--no-session-persistence",
        "--restricted",
        "--tools", "",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--permission-prompts", "none",
        "--model", model,
        "--system-prompt", system,
    ]  # fmt: skip
    if effort:
        cmd += ["--effort", effort]
    if schema:
        cmd += ["--json-schema", json.dumps(schema)]
    if images:  # the CLI only takes images inside a streamed message, which needs stream-json both ways
        cmd += ["--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]
        blocks = []
        for i, image in enumerate(images, 1):
            blocks += [{"type": "text", "text": f"[Image {i}]"}, image]
        blocks.append({"type": "text", "text": prompt})
        stdin = json.dumps({"type": "user", "message": {"role": "user", "content": blocks}}) + "\n"
    else:
        cmd += ["--output-format", "json"]
        stdin = prompt
    try:
        with _slots, tempfile.TemporaryDirectory(prefix="gw-") as cwd:
            proc = subprocess.run(
                cmd, input=stdin, capture_output=True, text=True, encoding="utf-8", timeout=TIMEOUT_S, cwd=cwd,
                creationflags=NO_WINDOW,
            )  # fmt: skip
    except subprocess.TimeoutExpired:
        raise GatewayError(504, f"claude did not finish within {TIMEOUT_S}s.", "timeout")

    data = _parse_result(proc.stdout, streamed=bool(images))
    if proc.returncode != 0 or data.get("is_error") or "result" not in data:
        detail = (data.get("result") or proc.stderr or proc.stdout or "no output").strip()[-500:]
        if re.search(r"rate limit|usage limit|limit reached|overloaded", detail, re.I):
            raise GatewayError(429, detail, "rate_limit_error")
        raise GatewayError(502, f"claude failed: {detail}")
    return data


# --------------------------------------------------------------------------- OpenAI-compatible API
app = FastAPI(title="Claude Code gateway (OpenAI-compatible)")


def _error(status: int, message: str, kind: str = "invalid_request_error") -> JSONResponse:
    return JSONResponse({"error": {"message": message, "type": kind}}, status_code=status)


def _sse(message: dict, finish: str, model: str):
    cid, created = f"chatcmpl-{uuid.uuid4().hex[:24]}", int(time.time())

    def chunk(delta: dict, reason=None) -> str:
        body = {
            "id": cid,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": reason}],
        }
        return f"data: {json.dumps(body)}\n\n"

    yield chunk({"role": "assistant", "content": ""})
    if message.get("content"):
        yield chunk({"content": message["content"]})
    for i, call in enumerate(message.get("tool_calls") or []):
        yield chunk({"tool_calls": [{"index": i, **call}]})
    yield chunk({}, finish)
    yield "data: [DONE]\n\n"


@app.get("/health")
def health():
    return {"status": "ok", "claude_cli": bool(CLAUDE_BIN)}


@app.get("/v1/models")
def list_models(authorization: str | None = Header(None)):
    if not authorized(authorization):
        return _error(401, "Invalid or missing gateway key.", "authentication_error")
    return {"object": "list", "data": [{"id": m, "object": "model", "created": 0, "owned_by": "claude-code"} for m in model_catalog().ids]}


@app.post("/v1/chat/completions")
def chat_completions(body: dict = Body(...), authorization: str | None = Header(None)):
    if not authorized(authorization):
        return _error(401, "Invalid or missing gateway key.", "authentication_error")

    model, suffix = parse_model(str(body.get("model", "")))
    started = time.perf_counter()
    try:
        effort = resolve_effort(body, suffix)
        tools, force = parse_tools(body)
        client_system, prompt, images = render(body.get("messages") or [])
        if tools:
            single = body.get("parallel_tool_calls") is False
            out, (prompt_tokens, completion_tokens), cost, attempts = complete_with_tools(
                prompt, client_system, model, tools, force, single, images, effort
            )
            message, finish = {"role": "assistant", "content": out["content"] or None}, "stop"
            if out["tool_calls"]:
                message["tool_calls"] = [
                    {
                        "id": f"call_{uuid.uuid4().hex[:24]}",
                        "type": "function",
                        "function": {"name": c["name"], "arguments": json.dumps(c["arguments"])},
                    }
                    for c in out["tool_calls"]
                ]
                finish = "tool_calls"
        else:
            data = run_claude(prompt, client_system, model, images=images, effort=effort)
            prompt_tokens, completion_tokens = _tokens(data)
            cost, attempts = data.get("total_cost_usd"), 1
            message, finish = {"role": "assistant", "content": data["result"]}, "stop"
    except GatewayError as e:
        return _error(e.status, e.message, e.kind)

    if body.get("stream"):
        return StreamingResponse(_sse(message, finish, model), media_type="text/event-stream")
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
        "x_claude": {  # extra debugging field; OpenAI clients ignore it
            "session_persisted": False,
            "attempts": attempts,
            "images": len(images),
            "effort": effort or "default",
            "duration_ms": round((time.perf_counter() - started) * 1000),
            "cost_usd_notional": cost,
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8002)
    parser.add_argument("--new-key", action="store_true", help="rotate the gateway key")
    args = parser.parse_args()
    if not CLAUDE_BIN:
        raise SystemExit("The `claude` CLI was not found. Install or update Claude Code, or set CLAUDE_BIN to claude.exe.")
    if args.new_key and os.getenv("GATEWAY_API_KEY"):
        raise SystemExit("GATEWAY_API_KEY is set (probably in .env), so it decides the key. Change it there instead.")
    key = api_key(rotate=args.new_key)
    current, example, source = catalog_summary()
    print(f"\n  Gateway:  http://127.0.0.1:{args.port}/v1   (default model: {DEFAULT_MODEL})")
    print(f"  Models:   {current}")
    print(f"            ({source})")
    print(f"  Effort:   {', '.join(EFFORTS)}  (send reasoning_effort, or name it: {example}:high)")
    print(f"  Key:      {key}")
    print("  Give your agent that base URL and key. It is a local gateway key, not an Anthropic key.\n")

    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=args.port)
