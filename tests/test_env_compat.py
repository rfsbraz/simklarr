"""SIMKLARR_* env vars are read first, PLEXYTRACK_* still work as a fallback."""

import os
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]

PROBE = (
    "import app, plex_utils, simkl_utils;"
    "print(app.CONFIG_DIR, app.STATE_DIR, plex_utils.CONFIG_DIR, plex_utils.STATE_DIR,"
    " simkl_utils.CONFIG_DIR, simkl_utils.STATE_DIR);"
    "print(app.WEBHOOK_TOKEN, app.MIN_PASSWORD_LENGTH, app.SECURE_COOKIES,"
    " app.TRUSTED_PROXY_COUNT, app.ALLOWED_HOSTS, app.MAX_CONTENT_LENGTH_MB,"
    " app.HSTS_ENABLED, app.HSTS_MAX_AGE, app._LOG_BUFFER_MAXLEN)"
)

SETTINGS = {
    "CONFIG_DIR": "/cfg",
    "STATE_DIR": "/st",
    "WEBHOOK_TOKEN": "tok",
    "MIN_PASSWORD_LENGTH": "12",
    "SECURE_COOKIES": "true",
    "TRUSTED_PROXY_COUNT": "2",
    "ALLOWED_HOSTS": "a.example.com",
    "MAX_UPLOAD_MB": "5",
    "HSTS": "false",
    "HSTS_MAX_AGE": "60",
    "LOG_BUFFER": "300",
}
EXPECTED_LINES = [
    "/cfg /st /cfg /st /cfg /st",
    "tok 12 True 2 ('a.example.com',) 5 False 60 300",
]


def _run(env_updates):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PLEXYTRACK_", "SIMKLARR_"))}
    env.update(env_updates)
    result = subprocess.run(
        [sys.executable, "-c", PROBE], env=env, cwd=ROOT, capture_output=True, text=True, check=True
    )
    return result.stdout.splitlines()


def test_legacy_plexytrack_names_still_work():
    lines = _run({f"PLEXYTRACK_{k}": v for k, v in SETTINGS.items()})
    assert lines == EXPECTED_LINES


def test_new_simklarr_names_work():
    lines = _run({f"SIMKLARR_{k}": v for k, v in SETTINGS.items()})
    assert lines == EXPECTED_LINES


def test_simklarr_wins_over_plexytrack():
    env = {f"PLEXYTRACK_{k}": "ignored" for k in ("CONFIG_DIR", "STATE_DIR", "WEBHOOK_TOKEN")}
    env.update({f"SIMKLARR_{k}": v for k, v in SETTINGS.items()})
    assert _run(env) == EXPECTED_LINES


def test_defaults_without_any_env():
    lines = _run({})
    assert lines[0] == "/config /state /config /state /config /state"
    assert lines[1] == " 8 False 0 () 32 True 31536000 2000"


def test_empty_simklarr_value_falls_back_to_plexytrack():
    lines = _run({"SIMKLARR_CONFIG_DIR": "", "PLEXYTRACK_CONFIG_DIR": "/old"})
    assert lines[0].startswith("/old ")
