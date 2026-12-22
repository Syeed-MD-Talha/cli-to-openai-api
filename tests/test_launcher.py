"""Launcher tests: nothing here starts a real server."""
import socket
import subprocess

import pytest

import gateway
import launcher


def test_build_services_full_and_gateway_only():
    full = launcher.build_services(gateway_port=1002, mock_port=1000)
    assert [(s.name, s.port) for s in full] == [("mock-api", 1000), ("gateway", 1002)]
    assert [s.module for s in full] == ["server:app", "gateway:app"]
    only = launcher.build_services(gateway_only=True, gateway_port=1002)
    assert [s.name for s in only] == ["gateway"]


def test_port_in_use():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        assert launcher.port_in_use(s.getsockname()[1])
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        free = s.getsockname()[1]
    assert not launcher.port_in_use(free)


def test_banner_shows_url_key_and_extras():
    services = launcher.build_services(gateway_port=8002, mock_port=8000)
    text = launcher.banner(services, "gw-secret-key", "haiku")
    assert "http://127.0.0.1:8002/v1" in text and "gw-secret-key" in text and "haiku" in text
    assert "claude-opus-5-5" in text and "xhigh" in text  # models and efforts are shown
    assert "http://127.0.0.1:8000" in text
    assert "Press Q" in text
    gateway_only = launcher.banner(launcher.build_services(True, gateway_port=8002), "gw-k", "haiku")
    assert "Mock task API" not in gateway_only


def test_refuses_to_start_when_a_port_is_busy(monkeypatch, capsys):
    monkeypatch.setattr(gateway, "CLAUDE_BIN", "claude")
    monkeypatch.setattr(launcher, "port_in_use", lambda port: True)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("must not start anything"))
    assert launcher.main([]) == 1
    out = capsys.readouterr().out
    assert "already in use" in out and "GATEWAY_PORT" in out


def test_refuses_to_start_without_claude_cli(monkeypatch, capsys):
    monkeypatch.setattr(gateway, "CLAUDE_BIN", None)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("must not start anything"))
    assert launcher.main([]) == 1
    assert "`claude` command was not found" in capsys.readouterr().out
