"""Everything the desktop app does apart from drawing windows: settings, sign-in status, auto-start, the two servers."""
import ctypes
import json
import os
import socket
import subprocess
import sys
import threading
import time
import winreg
import zlib
from collections import deque
from ctypes import wintypes
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from pathlib import Path

FROZEN = getattr(sys, "frozen", False)
if not FROZEN:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # gateway.py and server.py live one folder up

import uvicorn  # noqa: E402

import gateway  # noqa: E402
import server as mock_api  # noqa: E402

APP_NAME = "Agent Gateway"  # rename here (and in build.bat). Must not contain "Claude" or "Anthropic".
VERSION = "1.2.0"
APP_ID = "AgentGateway"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
HOST = "127.0.0.1"  # this PC only


def data_dir() -> Path:
    path = Path(os.getenv("AGENT_GATEWAY_HOME") or Path(os.environ["APPDATA"]) / APP_ID)
    path.mkdir(parents=True, exist_ok=True)
    return path


# --------------------------------------------------------------------------- settings
@dataclass
class Settings:
    gateway_port: int = 8002
    mock_port: int = 8000
    model: str = "haiku"
    effort: str = ""  # "" = the model's own default
    start_mock: bool = False
    hide_on_close: bool = True
    color: str = "blue"  # one of the data-color names in ui.html

    @classmethod
    def load(cls) -> "Settings":
        """Saved settings; anything missing, unknown or of the wrong type falls back to its default."""
        try:
            raw = json.loads((data_dir() / "settings.json").read_text(encoding="utf-8"))
            good = {f.name: raw[f.name] for f in fields(cls) if type(raw.get(f.name)) is type(f.default)}
        except (OSError, ValueError, AttributeError):
            return cls()
        return cls(**good)

    def save(self) -> None:
        target = data_dir() / "settings.json"
        temp = target.with_suffix(".tmp")
        temp.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        temp.replace(target)


def parse_port(text: str) -> int:
    if not text.strip().isdecimal() or not 1024 <= int(text) <= 65535:
        raise ValueError("Ports must be numbers from 1024 to 65535.")
    return int(text)


# --------------------------------------------------------------------------- set-up of the gateway module
def configure(settings: Settings) -> None:
    """Point gateway.py at this app's own files and settings (never the project's .env)."""
    os.environ.pop("GATEWAY_API_KEY", None)
    gateway.KEY_FILE = data_dir() / "gateway_key.txt"
    gateway.CLAUDE_BIN = gateway.find_cli()
    gateway.DEFAULT_MODEL = settings.model
    gateway.DEFAULT_EFFORT = settings.effort or None
    gateway.app.title = APP_NAME


def sign_in_status() -> tuple[bool, str]:
    """(ready, message). Asks Claude Code itself; this app never sees or stores anyone's login."""
    if not gateway.CLAUDE_BIN:
        return False, "Claude Code is not installed on this PC. Install it, then press Check again."
    try:
        proc = subprocess.run(
            [gateway.CLAUDE_BIN, "auth", "status", "--json"],
            capture_output=True, text=True, encoding="utf-8", timeout=20, creationflags=gateway.NO_WINDOW,
        )  # fmt: skip
        info = json.loads(proc.stdout)
        signed_in = info["loggedIn"]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return False, "Could not ask Claude Code whether you are signed in. Try updating it."
    if not signed_in:
        return False, "Claude Code is installed, but you are not signed in. Press Sign in."
    plan = info.get("subscriptionType")
    return True, f"Signed in ({plan} plan)." if plan else "Signed in."


def open_sign_in() -> None:
    """Claude Code's own sign-in, in its own window."""
    subprocess.Popen([gateway.CLAUDE_BIN, "auth", "login"], creationflags=subprocess.CREATE_NEW_CONSOLE)


def model_rows(catalog) -> list[dict]:
    """The model list for the window. `alias` is set on the current model of each family."""
    alias_of = {model: alias for alias, model in catalog.aliases.items()}
    return [
        {
            "id": model,
            "name": catalog.names.get(model, model),
            "efforts": list(catalog.efforts.get(model, gateway.EFFORTS)),
            "alias": alias_of.get(model),
        }
        for model in catalog.ids
    ]


# --------------------------------------------------------------------------- start with Windows
def launch_command() -> str:
    if FROZEN:
        return f'"{sys.executable}" --hidden'
    return f'"{Path(sys.executable).with_name("pythonw.exe")}" "{Path(__file__).with_name("app.py")}" --hidden'


def autostart_command(value: str = APP_ID) -> str | None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            return winreg.QueryValueEx(key, value)[0]
    except OSError:
        return None


def set_autostart(on: bool, value: str = APP_ID) -> None:
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        if on:
            winreg.SetValueEx(key, value, 0, winreg.REG_SZ, launch_command())
        else:
            try:
                winreg.DeleteValue(key, value)
            except FileNotFoundError:
                pass


# --------------------------------------------------------------------------- servers
def port_in_use(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((HOST, port)) == 0


class LocalServer:
    """One FastAPI app served from a background thread of this process."""

    def __init__(self, app):
        self.app, self.port, self.error = app, 0, None
        self._server, self._thread, self._lock = None, None, threading.Lock()

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive() and self._server.started)

    def start(self, port: int) -> bool:
        with self._lock:
            if self.running:
                return True
            self.port, self.error = port, None
            if port_in_use(port):
                self.error = f"Port {port} is already used by another program. Choose another port in Settings."
                return False
            # log_config=None: a windowed app has no console to log to
            config = uvicorn.Config(self.app, host=HOST, port=port, log_config=None, timeout_graceful_shutdown=3)
            self._server = uvicorn.Server(config)
            self._thread = threading.Thread(target=self._server.run, daemon=True)
            self._thread.start()
            deadline = time.monotonic() + 15
            while not self._server.started and self._thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.05)
            if not self.running:
                self._server.should_exit = True
                self.error = f"Could not start on port {port}. Choose another port in Settings."
            return self.running

    def stop(self) -> None:
        with self._lock:
            if self._thread:
                self._server.should_exit = True
                self._thread.join(8)
                self._thread = None


class ActivityLog:
    """Wraps the gateway app and remembers the latest requests: when, model, effort and result. Never the messages."""

    def __init__(self, app, keep: int = 30):
        self.app, self.items, self.active, self.total = app, deque(maxlen=keep), 0, 0

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] != "/v1/chat/completions" or scope["method"] != "POST":
            return await self.app(scope, receive, send)
        chunks, status = [], None

        async def listen():
            message = await receive()
            chunks.append(message.get("body", b""))
            return message

        async def reply(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        self.active += 1
        started, clock = time.perf_counter(), datetime.now().strftime("%H:%M:%S")
        try:
            await self.app(scope, listen, reply)
        finally:
            self.active -= 1
            self.total += 1
            model, effort = self._asked(b"".join(chunks))
            ms = round((time.perf_counter() - started) * 1000)
            self.items.appendleft({"time": clock, "model": model, "effort": effort, "status": status or 0, "ms": ms})

    @staticmethod
    def _asked(raw: bytes) -> tuple[str | None, str | None]:
        try:
            body = json.loads(raw)
            model, suffix = gateway.parse_model(str(body.get("model", "")))
        except (ValueError, AttributeError):
            return None, None
        try:
            return model, gateway.resolve_effort(body, suffix)
        except gateway.GatewayError:
            return model, None


activity = ActivityLog(gateway.app)
gateway_server = LocalServer(activity)
mock_server = LocalServer(mock_api.app)


def new_gateway_key() -> str:
    return gateway.api_key(rotate=True)


# --------------------------------------------------------------------------- one copy at a time
class SingleInstance:
    """Named Windows events: a second launch asks the first copy to show itself (or to quit), then exits."""

    def __init__(self):
        k = self._k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateEventW.restype = wintypes.HANDLE
        k.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
        k.SetEvent.argtypes = k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        home = os.getenv("AGENT_GATEWAY_HOME")  # a separate data folder (testing) is a separate copy
        name = f"Local\\{APP_ID}" + (f".{zlib.crc32(home.encode())}" if home else "")
        self._show = k.CreateEventW(None, False, False, name + ".show")
        self.first = ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS
        self._quit = k.CreateEventW(None, False, False, name + ".quit")

    def close(self) -> None:
        for handle in (self._show, self._quit):
            self._k.CloseHandle(handle)

    def signal(self, quit_: bool = False) -> None:
        self._k.SetEvent(self._quit if quit_ else self._show)

    def requested(self) -> str | None:
        if self._k.WaitForSingleObject(self._quit, 0) == 0:
            return "quit"
        return "show" if self._k.WaitForSingleObject(self._show, 0) == 0 else None


def build_stamp() -> str:
    """Changes with every build, so a newer copy can tell that an older one is still running."""
    return f"{VERSION} {int(Path(sys.executable if FROZEN else __file__).stat().st_mtime)}"


def claim_instance(stamp: str, wait_s: float = 20) -> SingleInstance | None:
    """The right to run, or None if this same build is already running (it is asked to show itself).

    A different build that is still in the tray is closed first, so opening a new version always shows the new version.
    """
    instance, marker = SingleInstance(), data_dir() / "running.txt"
    if not instance.first:
        running = marker.read_text(encoding="utf-8") if marker.exists() else ""
        if running == stamp:
            instance.signal()
            instance.close()
            return None
        instance.signal(quit_=True)
        deadline = time.monotonic() + wait_s
        while not instance.first and time.monotonic() < deadline:
            instance.close()
            time.sleep(0.3)
            instance = SingleInstance()
        if not instance.first:
            instance.signal()
            instance.close()
            return None
    marker.write_text(stamp, encoding="utf-8")
    return instance
