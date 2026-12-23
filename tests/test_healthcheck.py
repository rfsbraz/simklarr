"""The container healthcheck probes /health, which answers without a session."""

import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import app as app_module
import healthcheck


def _serve(status):
    seen = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen["path"] = self.path
            seen["host"] = self.headers.get("Host")
            self.send_response(status)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, seen


def test_login_page_answers_without_a_session():
    response = app_module.app.test_client().get("/login")
    assert response.status_code == 200


def test_health_page_answers_without_a_session():
    response = app_module.app.test_client().get("/health")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["status"] in {"ok", "starting"}
    assert "scheduler" in payload
    body = response.get_data(as_text=True).lower()
    for leak in ("token", "password", "plex_baseurl", "username"):
        assert leak not in body


def test_healthy_when_health_returns_200():
    server, seen = _serve(200)
    try:
        assert healthcheck.check(server.server_port) == 0
    finally:
        server.shutdown()
    assert seen["path"] == "/health"


def test_unhealthy_on_server_error():
    server, _ = _serve(500)
    try:
        assert healthcheck.check(server.server_port) == 1
    finally:
        server.shutdown()


def test_unhealthy_when_health_returns_503():
    server, seen = _serve(503)
    try:
        assert healthcheck.check(server.server_port) == 1
    finally:
        server.shutdown()
    assert seen["path"] == "/health"


def test_unhealthy_when_nothing_listens():
    server, _ = _serve(200)
    port = server.server_port
    server.shutdown()
    server.server_close()
    assert healthcheck.check(port) == 1


def test_sends_first_allowed_host(monkeypatch):
    monkeypatch.setenv("SIMKLARR_ALLOWED_HOSTS", "simklarr.example.com, other.example.com")
    server, seen = _serve(200)
    try:
        assert healthcheck.check(server.server_port) == 0
    finally:
        server.shutdown()
    assert seen["host"] == "simklarr.example.com"


def test_legacy_allowed_hosts_name_still_works(monkeypatch):
    monkeypatch.delenv("SIMKLARR_ALLOWED_HOSTS", raising=False)
    monkeypatch.setenv("PLEXYTRACK_ALLOWED_HOSTS", "legacy.example.com")
    server, seen = _serve(200)
    try:
        assert healthcheck.check(server.server_port) == 0
    finally:
        server.shutdown()
    assert seen["host"] == "legacy.example.com"


def test_new_allowed_hosts_name_wins_over_legacy(monkeypatch):
    monkeypatch.setenv("SIMKLARR_ALLOWED_HOSTS", "new.example.com")
    monkeypatch.setenv("PLEXYTRACK_ALLOWED_HOSTS", "legacy.example.com")
    server, seen = _serve(200)
    try:
        assert healthcheck.check(server.server_port) == 0
    finally:
        server.shutdown()
    assert seen["host"] == "new.example.com"
