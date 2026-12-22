"""Start the whole stack with one command and show the base URL and API key.

    run_servers.bat              (or: python launcher.py)
    run_servers.bat --gateway-only

Starts two servers, each in its own process, and waits until they both answer:
  gateway   OpenAI-compatible endpoint backed by your Claude login. This is the one to use from
            other software: it needs the base URL and API key printed below.
  mock API  the fake task backend your agent can call (request log, fault injection)

Press Q (or Ctrl+C) to stop everything. Ports can be changed with GATEWAY_PORT and MOCK_PORT
(environment or .env).
"""
import argparse
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

import gateway  # loads .env too; provides the key, model and effort settings

try:
    import msvcrt  # Windows: lets Q stop everything cleanly
except ImportError:  # pragma: no cover
    msvcrt = None

HERE = Path(__file__).parent
load_dotenv(HERE / ".env")  # before reading the port settings below


@dataclass
class Service:
    name: str
    module: str  # uvicorn "module:app"
    port: int
    health: str  # path that answers 200 without a key
    proc: subprocess.Popen | None = None
    tail: deque = field(default_factory=lambda: deque(maxlen=20))


def build_services(gateway_only: bool = False, gateway_port=None, mock_port=None) -> list[Service]:
    gateway_port = gateway_port or int(os.getenv("GATEWAY_PORT", "8002"))
    mock_port = mock_port or int(os.getenv("MOCK_PORT", "8000"))
    gateway = Service("gateway", "gateway:app", gateway_port, "/health")
    if gateway_only:
        return [gateway]
    return [Service("mock-api", "server:app", mock_port, "/health"), gateway]


def port_in_use(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def banner(services: list[Service], key: str, model: str) -> str:
    by_name = {s.name: s for s in services}
    gw = by_name["gateway"]
    rule = "=" * 66
    current, example, source = gateway.catalog_summary()
    lines = [
        "",
        rule,
        "  READY.  Claude Code gateway (OpenAI-compatible)",
        "",
        f"    Base URL : http://127.0.0.1:{gw.port}/v1",
        f"    API key  : {key}",
        f"    Models   : {current}",
        f"               ({source})",
        f"    Effort   : {', '.join(gateway.EFFORTS)}",
        f"    Default  : {model}, effort {gateway.DEFAULT_EFFORT or 'as the CLI decides'}",
        "",
        "  The agent picks per request: model = any of the models above (older ones: GET /v1/models), and reasoning_effort",
        f"  = one of the efforts, or both in the model name, e.g. {example}:high",
        "",
        "  In any OpenAI-compatible software on this PC, set that base URL and key.",
        "  The key is a local gateway key, not an Anthropic key. Keep it private.",
    ]
    extras = []
    if "mock-api" in by_name:
        extras.append(f"    Mock task API  http://127.0.0.1:{by_name['mock-api'].port}   (docs: /docs, what your agent sent: /admin/requests)")
    if extras:
        lines += ["", "  Also running:", *extras]
    lines += ["", "  Press Q (or Ctrl+C) in this window to stop everything.", rule, ""]
    return "\n".join(lines)


def _pump(svc: Service, lock: threading.Lock) -> None:
    for line in svc.proc.stdout:
        line = line.rstrip()
        svc.tail.append(line)
        with lock:
            print(f"[{svc.name}] {line}", flush=True)


def wait_ready(svc: Service, timeout: float = 45) -> bool:
    url = f"http://127.0.0.1:{svc.port}{svc.health}"
    deadline = time.time() + timeout
    while time.time() < deadline:
        if svc.proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(url, timeout=1) as r:
                if r.status == 200:
                    return True
        except OSError:
            time.sleep(0.3)
    return False


def stop_all(services: list[Service]) -> None:
    for s in services:
        if s.proc and s.proc.poll() is None:
            s.proc.terminate()
    for s in services:
        if s.proc:
            try:
                s.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                s.proc.kill()


def _failure(svc: Service, why: str) -> None:
    print(f"\nERROR: {svc.name} {why}. Its last output:")
    for line in svc.tail:
        print(f"    {line}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--gateway-only", action="store_true", help="start only the gateway")
    args = parser.parse_args(argv)
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass

    if not gateway.CLAUDE_BIN:
        print("ERROR: the `claude` command was not found. Install Claude Code, sign in once by running `claude`, then try again.")
        return 1
    services = build_services(args.gateway_only)
    busy = [s for s in services if port_in_use(s.port)]
    if busy:
        for s in busy:
            print(f"ERROR: port {s.port} ({s.name}) is already in use.")
        print("Close the window that is running it and try again (find the owner with: netstat -ano | findstr :<port>).")
        print("Or pick other ports with GATEWAY_PORT / MOCK_PORT in .env.")
        return 1

    key = gateway.api_key()  # creates gateway_key.txt on first run; the gateway process reads the same
    env = {
        **os.environ,
        "PYTHONUNBUFFERED": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    lock = threading.Lock()
    print("Starting servers...")
    try:
        for s in services:
            s.proc = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", s.module, "--host", "127.0.0.1", "--port", str(s.port)],
                cwd=HERE, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
            )  # fmt: skip
            threading.Thread(target=_pump, args=(s, lock), daemon=True).start()
        for s in services:
            if not wait_ready(s):
                time.sleep(0.5)  # let the last lines arrive
                _failure(s, "did not start")
                return 1
        print(banner(services, key, gateway.DEFAULT_MODEL), flush=True)

        while True:
            time.sleep(0.3)
            for s in services:
                if s.proc.poll() is not None:
                    _failure(s, f"stopped unexpectedly (exit code {s.proc.returncode})")
                    return 1
            if msvcrt and msvcrt.kbhit() and msvcrt.getwch().lower() == "q":
                return 0
    except KeyboardInterrupt:
        return 0
    finally:
        print("\nStopping servers...")
        stop_all(services)
        print("Stopped.")


if __name__ == "__main__":
    sys.exit(main())
