# cli-to-openai-api

Turns your own Claude Code CLI into a local OpenAI-compatible API. Point any OpenAI-compatible software on your PC at it, with no Anthropic API key needed. It comes as a Windows desktop app, **Agent Gateway**, and includes a mock API for testing agents.

This is an independent project, not made or endorsed by Anthropic or OpenAI.

![Agent Gateway home page: status, base URL, gateway key and recent requests](docs/screenshots/home.png)

| Models | Settings |
|---|---|
| ![Models page with the effort levels each model accepts](docs/screenshots/models.png) | ![Settings page](docs/screenshots/settings.png) |

<details>
<summary>Dark mode</summary>

![Home page in dark mode](docs/screenshots/home-dark.png)

</details>

Screenshots use sample data.

## Just want the app?

Download [`desktop_app/dist/AgentGateway.exe`](desktop_app/dist/AgentGateway.exe) and open it. It needs Windows 10 or 11 and [Claude Code](https://code.claude.com/docs/en/setup), signed in with your own account. Details and build steps: [desktop_app/README.md](desktop_app/README.md).

The rest of this page is for running the servers from source.

## Quick start: one click

Double-click **`run_servers.bat`** (or run it in a terminal). It sets up Python on the first run, starts everything, and prints:

```
  READY.  Claude Code gateway (OpenAI-compatible)

    Base URL : http://127.0.0.1:8002/v1
    API key  : gw-...
    Models   : claude-fable-5-2, claude-haiku-5-5, claude-opus-5-5, claude-sonnet-5-5
               (from Claude Code 2.1.352; run `claude update` to get newer ones)
    Effort   : low, medium, high, xhigh, max
```
Put that base URL and API key into any OpenAI-compatible software on this PC (an agent, a chat UI, a script using the `openai` package). Press **Q** in the window to stop everything. `run_servers.bat --gateway-only` starts just the gateway.

It starts two servers: the **gateway** (the part you use from other software) and the **mock task API** on port 8000. If a port is busy it tells you which one; change ports with `GATEWAY_PORT` and `MOCK_PORT` in `.env` (copy `.env.example` to `.env`). It needs the `claude` command installed and signed in. The API key is a local gateway key (kept in `gateway_key.txt`), not an Anthropic key. It only works on this PC, and you should keep it private.

---

A deterministic mock REST API with a request log and fault injection, for testing an agent.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m uvicorn server:app --port 8000
```

Interactive docs: http://127.0.0.1:8000/docs

## API under test (`/api`)
| Method | Path | Notes |
|---|---|---|
| GET | `/api/tasks` | `?done=true&limit=50&offset=0` |
| POST | `/api/tasks` | body `{"title": "...", "done": false}` -> 201 |
| GET / PATCH / DELETE | `/api/tasks/{id}` | 404 if missing, 422 on bad input |

Three tasks are seeded (ids 1-3). Timestamps are fixed so output is reproducible.

## Control plane (`/admin`)
| Method | Path | Purpose |
|---|---|---|
| GET | `/admin/requests` | What the agent sent (method, path, headers, body, status, duration). Filters: `path_prefix`, `method`, `limit` |
| DELETE | `/admin/requests` | Clear the log |
| POST | `/admin/scenarios/{name}` | Presets: `down`, `slow`, `rate_limited`, `fail_once`, `fail_twice_then_ok` |
| POST | `/admin/faults` | Custom rule: `{method, path_prefix, status, latency_ms, times, body, headers}` |
| GET / DELETE | `/admin/faults` | List / clear active rules |
| POST | `/admin/reset` | Seed data back, log and faults cleared |

Example: make the next two calls fail, then check that the agent retried.

```powershell
curl.exe -X POST http://127.0.0.1:8000/admin/scenarios/fail_twice_then_ok
# ...run your agent...
curl.exe http://127.0.0.1:8000/admin/requests
```

## Tests
```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

## The Claude Code gateway (`gateway.py`): no Anthropic API key needed
An OpenAI-compatible server on port 8002 that answers by running your own `claude` CLI login, one throwaway run per request. Your agent only needs the base URL and a **gateway key** that the server makes up for itself (it is not an Anthropic key).

```
your agent --Bearer gateway key--> gateway :8002 /v1/chat/completions --> claude -p (no-trace run)
```

```powershell
.\.venv\Scripts\python.exe gateway.py
```
It prints the base URL and the key (also saved in `gateway_key.txt`, so it stays the same between restarts; `--new-key` rotates it). Then point any OpenAI client at it:
```python
OpenAI(base_url="http://127.0.0.1:8002/v1", api_key="<gateway key>")
```

**Every request runs with:**
- `--no-session-persistence`: the session is never written to disk, so there is nothing to delete afterwards
- `--restricted` + `--tools ""`: no tools at all, and your settings and hooks files are ignored
- `--strict-mcp-config`: none of your MCP servers load
- an empty temp folder as the working directory, removed after the call

**Choosing the model and reasoning effort (from the agent's side).** `GET /v1/models` lists the models your installed Claude Code offers; the agent picks one with the normal `model` field. Short names (`haiku`, `sonnet`, `opus`, `fable`) always mean the newest model of that family that your Claude Code knows, and labels like `opus5.5` work too. Reasoning effort is `low`, `medium`, `high`, `xhigh` or `max`, and can be sent three ways (first match wins):
1. `reasoning_effort` in the request (the standard OpenAI field; `reasoning: {"effort": ...}` also works; `minimal` and `none` become `low`)
2. a suffix on the model name, for apps that only have a model box: `claude-opus-5-5:high`
3. `GATEWAY_EFFORT` in `.env`, as the default for requests that say nothing

With none of these, Claude Code uses its own default. An unknown effort gets a 400. The reply's `x_claude.effort` shows what was used.
```python
client.chat.completions.create(model="claude-opus-5-5", reasoning_effort="high", messages=[...])
```

**Keeping the model list up to date.** There is no list to edit here. The gateway asks the `claude` command which models it offers (no prompt is sent, so it costs nothing) and asks again every hour. When a new model comes out, update Claude Code and the gateway picks it up within the hour, or at once if you restart it:
```powershell
claude update
```
If a new model is still missing, your Claude Code may be on the `stable` channel, which gets releases later; `claude install latest` gets the newest version. Your plan or organization may also not have the model yet. If the gateway can't ask the CLI, it shows a short built-in list and says so at start-up.

**Images (vision)** work through the standard OpenAI format: put `{"type": "image_url", "image_url": {"url": ...}}` parts in a user message, next to the text part. The URL can be a base64 data URL (`data:image/png;base64,...`) or a public `http(s)` link. JPEG, PNG, GIF and WebP are accepted, up to 5 MB each and 8 per request; anything else gets a clear 400 before Claude is started. Images also work together with function calling and streaming. Under the hood the gateway sends the image to `claude -p` as a streamed message instead of plain text, with the same no-trace flags as every other request.
```python
client.chat.completions.create(model="haiku", messages=[{"role": "user", "content": [
    {"type": "text", "text": "What is in this picture?"},
    {"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}},
]}])
```

**Function calling (OpenAI `tools`)** works, including `tool_choice` (`auto`, `none`, `required`, or a named function), `parallel_tool_calls: false`, and `role: "tool"` results. It is emulated: the gateway describes your functions to Claude, forces a JSON reply with `--json-schema` (either function calls or text), and returns standard `tool_calls` with `finish_reason: "tool_calls"`. The gateway never runs your functions; your agent does, exactly as with OpenAI. Replies are checked (known function name, arguments are an object, required arguments present) and retried once if invalid, otherwise you get a 502. The legacy `functions` parameter is rejected with a 400.

**Limits:** streaming is simulated (the finished reply is sent in chunks). Each call carries about 1,000 tokens of Claude Code overhead and takes a few seconds; images add their own tokens. Audio and file parts are not supported (400). Argument types are not checked beyond "required keys present". Requests share your plan's usage limits (`429` if you hit them). At most 2 `claude` processes run at once.

| Env var | Default | Meaning |
|---|---|---|
| `GATEWAY_MODEL` | `haiku` | Default model: `haiku`, `sonnet`, `opus`, or a full `claude-...` id. A request's `model` is used if it is one of those; anything else (like `gpt-4o`) falls back to the default |
| `GATEWAY_EFFORT` | unset | Default reasoning effort (`low`, `medium`, `high`, `xhigh`, `max`) for requests that don't set one. Unset = Claude Code's own default |
| `GATEWAY_TIMEOUT` | `180` | Seconds before a run is cancelled (HTTP 504) |
| `GATEWAY_MAX_PARALLEL` | `2` | Simultaneous `claude` processes |
| `GATEWAY_API_KEY` | from `gateway_key.txt` | Set (in the environment or `.env`) to choose the key yourself. While it is set, `--new-key` is refused: edit the value instead |
| `CLAUDE_BIN` | found on PATH | Path to the `claude` executable. On Windows it must be the `.exe`, not a `.cmd` script |

**Keep it personal.** It uses your own Claude login, so run it on your machine for your own testing. Don't expose it to the internet or give the key to other people; plan terms are per person, so check them if you plan anything wider.

## Using it with Claude Code CLI
Open the CLI in this folder; `CLAUDE.md` tells it how to start the server, inject faults, run your agent and read the request log. No MCP needed.

## License
[MIT](LICENSE)
