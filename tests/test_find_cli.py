"""Request text must never reach cmd.exe, so on Windows only a real claude.exe may be started."""
import os
from pathlib import Path

import pytest

import gateway

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows only")


@pytest.fixture
def npm(tmp_path, monkeypatch):
    """An npm folder on PATH with only the claude.cmd launcher; no other Claude Code anywhere."""
    folder = tmp_path / "npm"
    folder.mkdir()
    (folder / "claude.cmd").write_text("@echo off\n")
    monkeypatch.setenv("PATH", str(folder))
    monkeypatch.delenv("CLAUDE_BIN", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    return folder


def add_exe(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    return str(path)


def same(found, expected):
    return found is not None and os.path.normcase(found) == os.path.normcase(expected)


def test_npm_launcher_is_replaced_by_the_exe_behind_it(npm, monkeypatch):
    exe = add_exe(npm / "node_modules/@anthropic-ai/claude-code/bin/claude.exe")
    assert same(gateway.find_cli(), exe)
    monkeypatch.setenv("CLAUDE_BIN", str(npm / "claude.cmd"))
    assert same(gateway.find_cli(), exe)


def test_a_script_without_an_exe_is_refused(npm, monkeypatch):
    assert gateway.find_cli() is None
    monkeypatch.setenv("CLAUDE_BIN", str(npm / "claude.cmd"))
    assert gateway.find_cli() is None


def test_native_installs(npm, tmp_path, monkeypatch):
    home = add_exe(tmp_path / "home/.local/bin/claude.exe")
    assert same(gateway.find_cli(), home)  # not on PATH yet
    on_path = add_exe(npm / "claude.exe")
    assert same(gateway.find_cli(), on_path)
    chosen = add_exe(tmp_path / "chosen/claude.exe")
    monkeypatch.setenv("CLAUDE_BIN", chosen)
    assert same(gateway.find_cli(), chosen)
