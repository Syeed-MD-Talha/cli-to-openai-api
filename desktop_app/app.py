"""Agent Gateway: the desktop window and tray icon. The window itself is ui.html.

python app.py            open the window
python app.py --hidden   start in the tray (used when Windows starts)
python app.py --quit     close the copy that is running
"""
import ctypes
import sys
import threading
import time
import webbrowser
from pathlib import Path

import pystray
import webview
from PIL import Image

import core
import gateway

FILES = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))
LINKS = {"install": "https://code.claude.com/docs/en/setup"}
CAPTION = {True: 0x1A1410, False: 0xF4F0ED}  # title bar colour (BGR), the same as --bg in ui.html


class Api:
    """What ui.html can call. Names starting with _ are not reachable from the page."""

    def __init__(self):
        self._settings = core.Settings.load()
        core.configure(self._settings)
        if core.autostart_command():
            core.set_autostart(True)  # keeps the path right if the program was moved
        self._servers = {"gateway": core.gateway_server, "mock": core.mock_server}
        self._busy: set[str] = set()
        self._cli = {"ready": None, "text": "Checking"}
        self._catalog, self._loading = None, False
        self._window = None

    # ----------------------------------------------------------------- reading
    def state(self) -> dict:
        s = self._settings
        ports = {"gateway": s.gateway_port, "mock": s.mock_port}
        catalog = self._catalog
        return {
            "app": core.APP_NAME,
            "version": core.VERSION,
            "servers": {
                name: {"running": srv.running, "busy": name in self._busy, "error": srv.error, "port": ports[name]}
                for name, srv in self._servers.items()
            },
            "url": f"http://{core.HOST}:{s.gateway_port}/v1",
            "key": gateway.api_key(),
            "cli": {**self._cli, "installed": bool(gateway.CLAUDE_BIN), "version": catalog and catalog.cli_version},
            "models": core.model_rows(catalog) if catalog else [],
            "aliases": catalog.aliases if catalog else {},
            "loading": self._loading,
            "efforts": gateway.EFFORTS,
            "settings": {
                "model": s.model, "effort": s.effort, "start_mock": s.start_mock, "hide_on_close": s.hide_on_close,
                "autostart": bool(core.autostart_command()), "color": s.color,
            },
            "activity": {"active": core.activity.active, "total": core.activity.total, "items": list(core.activity.items)},
        }  # fmt: skip

    # ----------------------------------------------------------------- actions (each returns the new state)
    def toggle(self, name: str) -> dict:
        srv = self._servers[name]
        self._run(name, srv.stop if srv.running else lambda: srv.start(self._port(name)))
        return self.state()

    def refresh(self) -> dict:
        """Look for Claude Code again, then ask it about sign-in and models."""
        self._loading = True
        try:
            gateway.CLAUDE_BIN = gateway.find_cli()
            self._check_sign_in()
            self._catalog = gateway.model_catalog(refresh=True)
        finally:
            self._loading = False
        return self.state()

    def sign_in(self) -> dict:
        core.open_sign_in()
        self._cli = {"ready": False, "text": "Finish signing in in the window that opened."}
        threading.Thread(target=self._wait_for_sign_in, daemon=True).start()
        return self.state()

    def set_option(self, name: str, value) -> dict:
        if name == "autostart":
            try:
                core.set_autostart(bool(value))
            except OSError:
                return {**self.state(), "problem": "Windows did not allow the start-up setting to change."}
        elif name in ("model", "effort", "start_mock", "hide_on_close", "color") and type(value) is type(getattr(self._settings, name)):
            setattr(self._settings, name, value)
            self._settings.save()
            gateway.DEFAULT_MODEL, gateway.DEFAULT_EFFORT = self._settings.model, self._settings.effort or None
        return self.state()

    def set_ports(self, gateway_port: str, mock_port: str) -> dict:
        try:
            ports = core.parse_port(str(gateway_port)), core.parse_port(str(mock_port))
            if ports[0] == ports[1]:
                raise ValueError("The two ports must be different.")
        except ValueError as e:
            return {**self.state(), "problem": str(e)}
        running = [name for name, srv in self._servers.items() if srv.running]
        for name in running:
            self._run(name, self._servers[name].stop)
        self._settings.gateway_port, self._settings.mock_port = ports
        self._settings.save()
        for name in {"gateway", *running}:
            self._run(name, lambda n=name: self._servers[n].start(self._port(n)))
        return self.state()

    def new_key(self) -> dict:
        core.new_gateway_key()
        return self.state()

    def open_link(self, name: str) -> None:
        webbrowser.open(LINKS[name])

    def theme(self, dark: bool) -> None:
        """Match the Windows title bar to the page (Windows 11; older versions ignore the colour)."""
        try:
            handle = self._window.native.Handle.ToInt64()
            for attribute, value in ((20, int(bool(dark))), (35, CAPTION[bool(dark)])):
                ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    ctypes.c_void_p(handle), attribute, ctypes.byref(ctypes.c_int(value)), 4
                )
        except (AttributeError, OSError):
            pass

    # ----------------------------------------------------------------- not reachable from the page
    def _port(self, name: str) -> int:
        return self._settings.gateway_port if name == "gateway" else self._settings.mock_port

    def _run(self, name: str, work) -> None:
        self._busy.add(name)
        try:
            work()
        finally:
            self._busy.discard(name)

    def _check_sign_in(self) -> bool:
        ready, text = core.sign_in_status()
        self._cli = {"ready": ready, "text": text}
        return ready

    def _wait_for_sign_in(self) -> None:
        for _ in range(60):
            time.sleep(3)
            if core.sign_in_status()[0]:
                self.refresh()
                return
        self._check_sign_in()

    def _start(self) -> None:
        threading.Thread(target=self.refresh, daemon=True).start()
        self._run("gateway", lambda: core.gateway_server.start(self._settings.gateway_port))
        if self._settings.start_mock:
            self._run("mock", lambda: core.mock_server.start(self._settings.mock_port))


class Desktop:
    def __init__(self, instance: core.SingleInstance, hidden: bool):
        self.instance, self.quitting = instance, False
        self.api = Api()
        self.window = webview.create_window(
            core.APP_NAME, html=(FILES / "ui.html").read_text(encoding="utf-8"), js_api=self.api,
            width=960, height=740, min_size=(780, 600), hidden=hidden, background_color="#EDF0F4",
        )  # fmt: skip
        self.api._window = self.window
        self.window.events.closing += self.on_closing
        self.tray = pystray.Icon(core.APP_ID, Image.open(FILES / "icon.ico"), core.APP_NAME, pystray.Menu(
            pystray.MenuItem("Open", lambda: self.show(), default=True),
            pystray.MenuItem("Quit", lambda: self.quit()),
        ))  # fmt: skip

    def run(self) -> None:
        self.tray.run_detached()
        webview.start(self.background, gui="edgechromium", icon=str(FILES / "icon.ico"))
        self.tray.stop()  # the window is gone: shut everything down
        for srv in (core.gateway_server, core.mock_server):
            srv.stop()

    def background(self) -> None:
        threading.Thread(target=self.api._start, daemon=True).start()
        while not self.quitting:
            asked = self.instance.requested()
            if asked == "quit":
                self.quit()
            elif asked == "show":
                self.show()
            time.sleep(0.2)

    def show(self) -> None:
        self.window.show()
        self.window.restore()

    def on_closing(self):
        if self.quitting or not self.api._settings.hide_on_close:
            self.quitting = True
            return True
        # hiding from inside the closing event would block the window's own thread
        threading.Thread(target=self.window.hide, daemon=True).start()
        return False

    def quit(self) -> None:
        self.quitting = True
        self.window.destroy()


def main() -> None:
    if "--quit" in sys.argv:
        instance = core.SingleInstance()
        if not instance.first:
            instance.signal(quit_=True)
        return
    instance = core.claim_instance(core.build_stamp())
    if instance:
        Desktop(instance, hidden="--hidden" in sys.argv).run()


if __name__ == "__main__":
    main()
