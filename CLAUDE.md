# Agent test API server

A deterministic mock REST API (`server.py`, FastAPI) used to test an agent under development.
Bound to localhost only. State is in memory and resets on restart or `POST /admin/reset`.

## One-command start
`run_servers.bat` (calls `launcher.py`) starts the gateway (:8002) and mock API (:8000),
waits until they answer, and prints the gateway base URL and key (`--gateway-only` for just the gateway).
It refuses to start if a port is busy, so check for already-running copies first. Never kill processes you
did not start. When running it yourself, run it in the background and mask the key (`gw-...`) if you show output.

## Commands (PowerShell, from this folder)
- Install: `python -m venv .venv; .\.venv\Scripts\python.exe -m pip install -r requirements.txt`
- Run server: `.\.venv\Scripts\python.exe -m uvicorn server:app --port 8000`
- Tests: `.\.venv\Scripts\python.exe -m pytest -q`

## How to test the agent against it
1. Start the server (run it in the background) and wait for `GET /health` to return ok.
2. `POST /admin/reset` for a clean state.
3. Optionally inject trouble: `POST /admin/scenarios/{down|slow|rate_limited|fail_once|fail_twice_then_ok}`
   or `POST /admin/faults` with a custom rule (method, path_prefix, status, latency_ms, times, body, headers).
4. Run the agent with its API base URL set to `http://127.0.0.1:8000`.
5. Inspect what it actually sent: `GET /admin/requests` (supports `path_prefix`, `method`, `limit`).
6. Assert on the log (call order, bodies, retries, headers), then reset and repeat.

## The Claude Code gateway (`gateway.py`)
Settings come from `.env` (template: `.env.example`; real env vars win). The user has no Anthropic API
key. A `gw-...` key is a gateway key, not an Anthropic key; never ask the user to paste a key into chat,
and don't copy `.env` contents into summaries. Live model calls use the user's plan limits: keep prompts
tiny and get the user's OK before sending any to a real model. Offline tests (`pytest`) fake the CLI and are free.
OpenAI-compatible server on `http://127.0.0.1:8002/v1` that answers via `claude -p` (user's own Claude
login, no Anthropic API key). Each request is a throwaway run: `--no-session-persistence --restricted
--tools "" --strict-mcp-config`, empty temp cwd. Callers authenticate with the gateway key in
`gateway_key.txt` (a local token, not an Anthropic key; do not print it into chat summaries or commit it).
Run in background: `.\.venv\Scripts\python.exe gateway.py`. `/v1/models` lists whatever the installed `claude` CLI offers (`model_catalog()`: a stream-json `initialize` request, no prompt, no plan usage, cached 1 hour; `FALLBACK_MODELS` only if that fails). Don't hardcode new model ids: a missing new model means the CLI is old (`claude update`, or `claude install latest` when the stable channel lags). The agent chooses the model and effort per request (`model`, `reasoning_effort`, or `model:effort` suffix; `GATEWAY_EFFORT` is the default; maps to `claude --effort`). Supports images (OpenAI `image_url` parts; sent to the CLI as a stream-json message, since plain stdin text cannot carry images) and OpenAI `tools` (emulated with `--json-schema`; the gateway never runs the functions, the caller does). Live calls use the
user's plan limits, so keep test prompts tiny and use `haiku`. Offline tests (`tests/test_gateway.py`) fake the CLI.

## The desktop app (`desktop_app/`)
Windows app ("Agent Gateway", pywebview + tray, the page is `ui.html`); it runs `gateway.py` and `server.py` in-process.
Own `.venv`. Tests: `desktop_app\.venv\Scripts\python.exe -m pytest -q desktop_app/tests`. Build: `desktop_app\build.bat`.
Each user runs their own installed Claude Code with their own sign-in. Never restrict its sign-in methods, and never read,
store or share a login. The product name must not contain "Claude" or "Anthropic". Set `AGENT_GATEWAY_HOME` to a temp folder when testing.

## Conventions
- Only `/api/*` requests are logged and faultable; `/admin`, `/health` and `/docs` never are.
- Keep responses deterministic: no random values, no real clock in `/api` payloads.
- To simulate a new backend resource, add routes under `/api` in `server.py` and a test in `tests/`.
