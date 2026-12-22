"""Deterministic mock API server for testing agents.

Three parts:
  * /api/tasks   - a small CRUD API for your agent to call (the thing under test's "backend")
  * /admin/*     - control plane: request log, fault injection, scenarios, reset
  * middleware   - records every /api request and applies injected faults

Run:  python -m uvicorn server:app --port 8000
Docs: http://127.0.0.1:8000/docs
"""
import asyncio
import json
import time
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

app = FastAPI(title="Agent Test API", version="0.1.0")

FIXED_TS = "2026-01-01T00:00:00Z"  # fixed so responses are deterministic across runs

SEED_TASKS = [
    {"id": 1, "title": "Write release notes", "done": False, "created_at": FIXED_TS},
    {"id": 2, "title": "Review pull request", "done": True, "created_at": FIXED_TS},
    {"id": 3, "title": "Book team offsite", "done": False, "created_at": FIXED_TS},
]


# --------------------------------------------------------------------------- state
class State:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.tasks: dict[int, dict] = {t["id"]: dict(t) for t in SEED_TASKS}
        self.next_id = len(SEED_TASKS) + 1
        self.requests: list[dict] = []
        self.faults: list[dict] = []
        self.seq = 0


state = State()


# --------------------------------------------------------------------------- models
class TaskIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    done: bool = False


class TaskPatch(BaseModel):
    title: Optional[str] = Field(None, min_length=1, max_length=200)
    done: Optional[bool] = None


class FaultRule(BaseModel):
    """A rule applied to matching /api requests.

    status      -> short-circuit with this HTTP status (omit to only add latency)
    latency_ms  -> delay before responding
    times       -> apply this many times then expire (omit = forever)
    """

    method: str = "*"
    path_prefix: str = "/api"
    status: Optional[int] = Field(None, ge=100, le=599)
    latency_ms: int = Field(0, ge=0, le=60000)
    times: Optional[int] = Field(None, ge=1)
    body: Optional[Any] = None
    headers: dict[str, str] = {}


SCENARIOS: dict[str, list[dict]] = {
    "down": [{"status": 503, "body": {"error": "service unavailable"}}],
    "slow": [{"latency_ms": 3000}],
    "rate_limited": [
        {"status": 429, "body": {"error": "rate limited"}, "headers": {"Retry-After": "1"}}
    ],
    "fail_once": [{"status": 500, "body": {"error": "internal error"}, "times": 1}],
    "fail_twice_then_ok": [{"status": 500, "body": {"error": "internal error"}, "times": 2}],
}


# --------------------------------------------------------------------------- middleware
def _take_fault(method: str, path: str) -> Optional[dict]:
    for rule in state.faults:
        if rule["method"] not in ("*", method):
            continue
        if not path.startswith(rule["path_prefix"]):
            continue
        if rule["times"] is not None:
            rule["times"] -= 1
            if rule["times"] <= 0:
                state.faults.remove(rule)
        return rule
    return None


def _parse_body(raw: bytes) -> Any:
    if not raw:
        return None
    text = raw.decode("utf-8", "replace")
    try:
        return json.loads(text)
    except ValueError:
        return text


@app.middleware("http")
async def record_and_inject(request: Request, call_next):
    path = request.url.path
    if not path.startswith("/api"):  # admin, docs, health are never logged or faulted
        return await call_next(request)

    raw = await request.body()
    started = time.perf_counter()
    rule = _take_fault(request.method, path)

    if rule and rule["latency_ms"]:
        await asyncio.sleep(rule["latency_ms"] / 1000)

    if rule and rule["status"] is not None:
        body = rule["body"] if rule["body"] is not None else {"error": "injected fault"}
        response = JSONResponse(body, status_code=rule["status"], headers=rule["headers"])
    else:
        response = await call_next(request)

    state.seq += 1
    state.requests.append(
        {
            "seq": state.seq,
            "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "method": request.method,
            "path": path,
            "query": dict(request.query_params),
            "headers": dict(request.headers),
            "body": _parse_body(raw),
            "status": response.status_code,
            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            "fault_injected": rule is not None,
        }
    )
    return response


# --------------------------------------------------------------------------- /api
@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/api/tasks")
def list_tasks(done: Optional[bool] = None, limit: int = 50, offset: int = 0):
    items = sorted(state.tasks.values(), key=lambda t: t["id"])
    if done is not None:
        items = [t for t in items if t["done"] == done]
    page = items[offset : offset + limit]
    return {"items": page, "total": len(items), "limit": limit, "offset": offset}


@app.post("/api/tasks", status_code=201)
def create_task(payload: TaskIn):
    task = {"id": state.next_id, **payload.model_dump(), "created_at": FIXED_TS}
    state.tasks[task["id"]] = task
    state.next_id += 1
    return task


def _get_or_404(task_id: int) -> dict:
    task = state.tasks.get(task_id)
    if task is None:
        raise HTTPException(404, f"Task {task_id} not found")
    return task


@app.get("/api/tasks/{task_id}")
def get_task(task_id: int):
    return _get_or_404(task_id)


@app.patch("/api/tasks/{task_id}")
def update_task(task_id: int, payload: TaskPatch):
    task = _get_or_404(task_id)
    task.update(payload.model_dump(exclude_unset=True))
    return task


@app.delete("/api/tasks/{task_id}", status_code=204)
def delete_task(task_id: int):
    _get_or_404(task_id)
    del state.tasks[task_id]


# --------------------------------------------------------------------------- /admin
@app.get("/admin/requests")
def get_requests(path_prefix: str = "", method: str = "", limit: int = 100):
    """Requests your agent made, oldest first (last `limit` entries)."""
    items = [
        r
        for r in state.requests
        if r["path"].startswith(path_prefix) and (not method or r["method"] == method.upper())
    ]
    return {"total": len(items), "items": items[-limit:]}


@app.delete("/admin/requests", status_code=204)
def clear_requests():
    state.requests.clear()


@app.get("/admin/faults")
def get_faults():
    return state.faults


@app.post("/admin/faults", status_code=201)
def add_fault(rule: FaultRule):
    state.faults.append(rule.model_dump())
    return state.faults


@app.delete("/admin/faults", status_code=204)
def clear_faults():
    state.faults.clear()


@app.get("/admin/scenarios")
def list_scenarios():
    return SCENARIOS


@app.post("/admin/scenarios/{name}", status_code=201)
def apply_scenario(name: str):
    """Append a preset's fault rules. Clear with DELETE /admin/faults."""
    if name not in SCENARIOS:
        raise HTTPException(404, f"Unknown scenario '{name}'. Options: {sorted(SCENARIOS)}")
    for raw in SCENARIOS[name]:
        state.faults.append(FaultRule(**raw).model_dump())
    return state.faults


@app.post("/admin/reset")
def reset():
    """Restore seed data and clear the request log and all faults."""
    state.reset()
    return {"status": "reset"}
