"""Startup Plex retry, /health, unmatched skip logs, and Plex TLS scoping."""

import logging
import os
import sys
import threading
import warnings
from types import SimpleNamespace
from urllib3.exceptions import InsecureRequestWarning

import pytest
import requests
from requests.adapters import HTTPAdapter
from werkzeug.security import generate_password_hash

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import app as app_module
import plex_utils


@pytest.fixture
def scheduler_cleanup():
    yield
    app_module.stop_scheduler()
    app_module.stop_event.clear()
    app_module._scheduler_expected = False
    app_module._set_scheduler_boot_state("idle")


def test_startup_retry_recovers_and_does_not_double_start(monkeypatch, scheduler_cleanup):
    attempts = {"n": 0}

    def fake_test_connections():
        attempts["n"] += 1
        return attempts["n"] >= 3

    monkeypatch.setattr(app_module, "test_connections", fake_test_connections)
    monkeypatch.setattr(app_module, "STARTUP_RETRY_INITIAL_DELAY", 0)
    monkeypatch.setattr(app_module, "STARTUP_RETRY_MAX_DELAY", 0)

    app_module._begin_startup_scheduler_retry()
    thread = app_module._startup_retry_thread
    assert thread is not None
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert attempts["n"] >= 3
    assert app_module.scheduler.running
    assert app_module.scheduler.get_job("sync_job") is not None

    started = app_module.scheduler
    app_module.start_scheduler()
    assert app_module.scheduler is started
    assert app_module.scheduler.running
    jobs = [job.id for job in app_module.scheduler.get_jobs() if job.id == "sync_job"]
    assert jobs == ["sync_job"]

    app_module._begin_startup_scheduler_retry()
    assert app_module.scheduler.running
    alive = [
        t for t in threading.enumerate()
        if t.name == "plex-startup-retry" and t.is_alive()
    ]
    assert alive == []


def test_health_reports_running_retrying_and_stopped(monkeypatch, scheduler_cleanup):
    client = app_module.app.test_client()

    monkeypatch.setattr(app_module, "test_connections", lambda: True)
    assert app_module._start_scheduler_now() is True
    response = client.get("/health")
    assert response.status_code == 200
    assert response.get_json() == {"status": "ok", "scheduler": "running"}

    app_module.stop_scheduler()
    app_module._scheduler_expected = True
    app_module._set_scheduler_boot_state("retrying")
    retrying = client.get("/health")
    assert retrying.status_code == 200
    assert retrying.get_json()["status"] == "starting"

    app_module._set_scheduler_boot_state("failed")
    dead = client.get("/health")
    assert dead.status_code == 503
    assert dead.get_json() == {"status": "unhealthy", "scheduler": "stopped"}


def test_health_bypasses_auth_password_redirect_csrf_and_rate_limit(tmp_path, monkeypatch):
    creds_file = tmp_path / "credentials.json"
    creds_file.write_text(
        '{"username": "admin", "password_hash": "%s", "is_default": true}'
        % generate_password_hash("admin", method="pbkdf2:sha256", salt_length=16),
        encoding="utf-8",
    )
    monkeypatch.setattr(app_module, "CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(app_module, "CREDENTIALS_FILE", str(creds_file))
    app_module._login_attempts.clear()
    app_module.app.testing = True
    client = app_module.app.test_client()

    anonymous = client.get("/health")
    assert anonymous.status_code == 200

    for _ in range(6):
        client.post("/login", data={"username": "admin", "password": "nope"})
    after_limit = client.get("/health")
    assert after_limit.status_code == 200

    with client.session_transaction() as sess:
        sess["authenticated"] = True
        sess["auth_user"] = "admin"
        sess["_csrf_token"] = "tok"
        sess["must_change_password"] = True

    forced = client.get("/health")
    assert forced.status_code == 200
    assert forced.get_json()["status"] in {"ok", "starting"}

    csrf = client.post("/health")
    # POST is not the probe method, but CSRF must not reject the path.
    assert csrf.status_code in {200, 405}


def test_unmatched_simkl_items_log_debug_and_one_info_summary(monkeypatch, caplog):
    class MovieSection:
        type = "movie"

        def search(self, **_kwargs):
            raise AssertionError("strict matching must not search by title")

    class ShowSection:
        type = "show"
        title = "TV Shows"

        def all(self, libtype=None):
            assert libtype == "episode"
            return []

    plex = SimpleNamespace(
        library=SimpleNamespace(sections=lambda: [MovieSection(), ShowSection()])
    )
    monkeypatch.setattr(plex_utils, "find_item_by_guid", lambda *_args: None)

    with caplog.at_level(logging.DEBUG, logger="plex_utils"):
        plex_utils.update_plex(
            plex,
            {("Dune", 2021, "imdb://tt1160419"), ("Arrival", 2016, None)},
            {
                ("One Piece", "S01E01", "imdb://tt9999999"),
                ("One Piece", "S01E02", ("imdb://tt11737520", "S01E02")),
            },
        )

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert not any("Skipping unmatched Simkl" in r.getMessage() for r in warnings)

    debug_skips = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.DEBUG and "Skipping unmatched Simkl" in r.getMessage()
    ]
    assert len(debug_skips) == 4

    summaries = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.INFO and "unmatched Simkl" in r.getMessage()
    ]
    assert summaries == [
        "Skipped 2 unmatched Simkl movies and 2 unmatched Simkl episodes."
    ]


class _RecordingAdapter(HTTPAdapter):
    def __init__(self):
        super().__init__()
        self.calls = []

    def send(self, request, **kwargs):
        self.calls.append({"url": request.url, "verify": kwargs.get("verify")})
        response = requests.models.Response()
        response.status_code = 200
        response._content = b"{}"
        response.url = request.url
        response.request = request
        response.headers["Content-Type"] = "application/json"
        return response


def test_discover_provider_keeps_tls_verification(monkeypatch):
    monkeypatch.delenv("PLEX_VERIFY_SSL", raising=False)
    session = app_module._build_plex_session("https://plex.lan:32400")
    adapter = _RecordingAdapter()
    session.mount("https://", adapter)
    session.mount("http://", adapter)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", InsecureRequestWarning)
        session.get("https://plex.lan:32400/identity", timeout=1)
        session.get(
            "https://discover.provider.plex.tv/library/sections/watchlist/all",
            timeout=1,
        )

    local, discover = adapter.calls
    assert local["verify"] is False
    assert discover["verify"] is True
    assert not any(issubclass(w.category, InsecureRequestWarning) for w in caught)
    assert session.verify_for_url("https://discover.provider.plex.tv/foo") is True
    assert session.verify_for_url("https://plex.lan:32400/library") is False


def test_plex_verify_ssl_true_applies_to_local_and_discover(monkeypatch):
    monkeypatch.setenv("PLEX_VERIFY_SSL", "true")
    session = app_module._build_plex_session("https://plex.lan:32400")
    assert session.verify_for_url("https://plex.lan:32400/identity") is True
    assert session.verify_for_url("https://discover.provider.plex.tv/x") is True
