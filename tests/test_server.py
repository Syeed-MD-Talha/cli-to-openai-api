import time

import pytest
from fastapi.testclient import TestClient

from server import app


@pytest.fixture()
def client():
    with TestClient(app) as c:
        c.post("/admin/reset")
        yield c


def test_seed_and_crud(client):
    r = client.get("/api/tasks")
    assert r.status_code == 200 and r.json()["total"] == 3

    r = client.post("/api/tasks", json={"title": "New"})
    assert r.status_code == 201 and r.json()["id"] == 4

    r = client.patch("/api/tasks/4", json={"done": True})
    assert r.json()["done"] is True and r.json()["title"] == "New"

    assert client.delete("/api/tasks/4").status_code == 204
    assert client.get("/api/tasks/4").status_code == 404


def test_filter_and_validation(client):
    assert client.get("/api/tasks", params={"done": True}).json()["total"] == 1
    assert client.post("/api/tasks", json={"title": ""}).status_code == 422


def test_request_log_captures_body_and_status(client):
    client.post("/api/tasks", json={"title": "Logged"})
    client.get("/api/tasks/99")
    log = client.get("/admin/requests").json()["items"]
    assert [(r["method"], r["status"]) for r in log] == [("POST", 201), ("GET", 404)]
    assert log[0]["body"] == {"title": "Logged"}
    # admin and health calls are not logged
    assert client.get("/admin/requests").json()["total"] == 2


def test_fault_expires_after_times(client):
    client.post("/admin/scenarios/fail_twice_then_ok")
    assert [client.get("/api/tasks").status_code for _ in range(3)] == [500, 500, 200]
    log = client.get("/admin/requests").json()["items"]
    assert [r["fault_injected"] for r in log] == [True, True, False]


def test_rate_limit_scenario_has_retry_after(client):
    client.post("/admin/scenarios/rate_limited")
    r = client.get("/api/tasks")
    assert r.status_code == 429 and r.headers["retry-after"] == "1"
    client.delete("/admin/faults")
    assert client.get("/api/tasks").status_code == 200


def test_fault_matches_method_and_prefix(client):
    client.post("/admin/faults", json={"method": "POST", "path_prefix": "/api/tasks", "status": 502})
    assert client.get("/api/tasks").status_code == 200
    assert client.post("/api/tasks", json={"title": "x"}).status_code == 502


def test_latency_only_fault_still_serves_real_response(client):
    client.post("/admin/faults", json={"latency_ms": 200, "times": 1})
    start = time.perf_counter()
    r = client.get("/api/tasks")
    assert r.status_code == 200 and time.perf_counter() - start >= 0.2


def test_reset_restores_everything(client):
    client.post("/api/tasks", json={"title": "tmp"})
    client.post("/admin/scenarios/down")
    client.post("/admin/reset")
    assert client.get("/admin/faults").json() == []
    assert client.get("/admin/requests").json()["total"] == 0
    assert client.get("/api/tasks").json()["total"] == 3


def test_unknown_scenario(client):
    assert client.post("/admin/scenarios/nope").status_code == 404
