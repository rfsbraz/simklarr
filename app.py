#!/usr/bin/env python3
"""
Simklarr – Synchronizes Plex watched history with Simkl.

• Compatible with PlexAPI ≥ 4.15
• Safe conversion of ``viewedAt`` (datetime, numeric timestamp or string)
• Handles movies without year (``year == None``) to avoid Plex 500 errors
• Replaced ``searchShows`` (removed in PlexAPI ≥ 4.14) with generic search ``libtype="show"``
"""

import os
from urllib.parse import quote, urlsplit
import atexit
import json
import logging
import secrets
import hashlib
import hmac
import threading
from collections import deque
from datetime import datetime, timezone
from numbers import Number
from typing import Dict, List, Optional, Set, Tuple, Union
from functools import wraps
import time

import requests
from flask import (
    Flask,
    render_template,
    request,
    redirect,
    url_for,
    has_request_context,
    jsonify,
)
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import generate_password_hash, check_password_hash
from flask import session
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.schedulers.base import STATE_STOPPED
from threading import Event, Lock, Thread
from plexapi.server import PlexServer
from plexapi.myplex import MyPlexAccount
from plexapi.exceptions import BadRequest, NotFound
from getpass import getpass

# Plex moved watchlist and other account endpoints from the old
# ``metadata.provider.plex.tv`` domain to ``discover.provider.plex.tv``.
# Override the PlexAPI constant so all watchlist operations use the
# updated base URL.
MyPlexAccount.METADATA = MyPlexAccount.DISCOVER

from utils import (
    env_get,
    to_iso_z,
    normalize_year,
    _parse_guid_value,
    best_guid,
    imdb_guid,
    get_show_from_library,
    find_item_by_guid,
    ensure_collection,
    movie_key,
    guid_to_ids,
    valid_guid,
    episode_key,
    simkl_episode_key,
    episodes_missing_from,
)
from plex_utils import (
    get_plex_history,
    update_plex,
    get_user_plex_history,
    get_user_watch_counts,
    get_owner_watch_counts,
    get_managed_user_watch_counts,
    get_owner_plex_history,
    get_managed_user_plex_history,
    load_last_plex_sync,
    save_last_plex_sync,
    load_state,
    migrate_legacy_state,
)
import simkl_auth
from simkl_utils import (
    simkl_request,
    simkl_search_ids,
    simkl_movie_key,
    get_simkl_history,
    update_simkl,
    sync_simkl_ratings,
    apply_simkl_ratings,
    sync_ratings_both,
    RATINGS_WINNERS,
    ratings_import_pending,
    mark_ratings_imported,
    get_simkl_last_activities,
    has_simkl_category_changed,
    update_saved_activities,
    sync_plex_playback_to_simkl,
    sync_playback_simkl_to_plex,
    sync_watchlist_plex_simkl,
    sync_plex_collection_to_simkl,
    sync_simkl_trending_to_plex,
)

# --------------------------------------------------------------------------- #
# LOGGING
# --------------------------------------------------------------------------- #
# Log level is configurable via SIMKLARR_LOG_LEVEL (DEBUG/INFO/WARNING/ERROR);
# defaults to INFO. The format includes the module name so it is clear whether a
# line comes from the web app, the Simkl client or the Plex helpers.
_LOG_LEVEL = getattr(
    logging,
    env_get("SIMKLARR_LOG_LEVEL", "INFO").strip().upper(),
    logging.INFO,
)

root_logger = logging.getLogger()
root_logger.setLevel(_LOG_LEVEL)

# Reset handlers so re-importing the module never duplicates log lines.
for handler in root_logger.handlers[:]:
    root_logger.removeHandler(handler)

_LOG_FORMATTER = logging.Formatter(
    "%(asctime)s [%(levelname)-8s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

console_handler = logging.StreamHandler()
console_handler.setFormatter(_LOG_FORMATTER)
root_logger.addHandler(console_handler)


# In-memory ring buffer that mirrors the log stream so the web UI can display
# recent activity live (see the "Logs" page). The buffer size is configurable
# via SIMKLARR_LOG_BUFFER (number of most recent lines to keep).
try:
    _LOG_BUFFER_MAXLEN = max(100, int(env_get("SIMKLARR_LOG_BUFFER", "2000")))
except (TypeError, ValueError):
    _LOG_BUFFER_MAXLEN = 2000


class RingBufferLogHandler(logging.Handler):
    """Keep the most recent log records in memory for the live Logs page.

    Every stored entry carries a monotonically increasing ``id`` so the browser
    can poll for only the records it has not seen yet. A lock guards the buffer
    because records arrive from scheduler and sync worker threads as well as the
    request threads.
    """

    def __init__(self, maxlen: int):
        super().__init__()
        self._buffer = deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self._counter = 0
        self._error_count = 0

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - never let logging raise
            return
        entry = {
            "time": datetime.fromtimestamp(record.created).strftime("%Y-%m-%d %H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "message": message,
        }
        with self._lock:
            self._counter += 1
            if record.levelno >= logging.ERROR:
                self._error_count += 1
            entry["id"] = self._counter
            self._buffer.append(entry)

    def get_since(self, since_id: int, limit: Optional[int] = None):
        """Return buffered entries with ``id`` greater than ``since_id``."""
        with self._lock:
            items = [e for e in self._buffer if e["id"] > since_id]
        if limit is not None and len(items) > limit:
            items = items[-limit:]
        return items

    def latest_id(self) -> int:
        with self._lock:
            return self._counter

    def error_count(self) -> int:
        """Total number of ERROR/CRITICAL records observed so far."""
        with self._lock:
            return self._error_count


log_buffer_handler = RingBufferLogHandler(_LOG_BUFFER_MAXLEN)
log_buffer_handler.setFormatter(_LOG_FORMATTER)
root_logger.addHandler(log_buffer_handler)

logger = logging.getLogger(__name__)

# Keep Flask's HTTP request logger quiet; access logging is the proxy's job.
logging.getLogger("werkzeug").setLevel(logging.WARNING)

# --------------------------------------------------------------------------- #
# APPLICATION INFO
# --------------------------------------------------------------------------- #
APP_NAME = "Simklarr"
APP_VERSION = "v0.6.1"  # x-release-please-version
USER_AGENT = f"{APP_NAME} / {APP_VERSION}"

# --------------------------------------------------------------------------- #
# FLASK + APSCHEDULER
# --------------------------------------------------------------------------- #
app = Flask(__name__)


def _env_flag(name: str, default: bool = False) -> bool:
    """Parse a boolean-ish environment variable."""
    val = env_get(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _strict_bool(value, default: bool) -> bool:
    """Read a boolean from settings.json. Only real booleans and true/false-style
    strings count, so the string "false" is not treated as true."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("1", "true", "yes", "on"):
            return True
        if text in ("0", "false", "no", "off"):
            return False
    return default


def _strict_choice(value, choices, default: str, source: str = "setting") -> str:
    """Read one of ``choices`` (any case) from a setting. Anything else gives ``default``.

    A value that is set but not a choice is logged, so a typo does not silently
    change behaviour.
    """
    if isinstance(value, str) and value.strip().lower() in choices:
        return value.strip().lower()
    if value is not None:
        logger.warning("Invalid %s %r, using %r. Valid values: %s", source, value, default, ", ".join(choices))
    return default


def _env_int(name: str, default: int) -> int:
    """Parse an integer environment variable, falling back on bad input."""
    try:
        raw = env_get(name)
        if raw is None or raw.strip() == "":
            return default
        return int(raw.strip())
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------- #
# SECURITY / HARDENING CONFIGURATION (env-tunable)
# --------------------------------------------------------------------------- #
# Number of trusted reverse proxies in front of the app. When >0 the real
# client IP is read from X-Forwarded-For (required for correct per-client login
# rate limiting behind Nginx/Traefik/Caddy/etc.). Default 0 means the header is
# NOT trusted, so a directly-exposed instance cannot be tricked into accepting a
# spoofed X-Forwarded-For value. Set to the exact number of proxies you run.
TRUSTED_PROXY_COUNT = _env_int("SIMKLARR_TRUSTED_PROXY_COUNT", 0)

# Mark session/CSRF cookies as Secure (HTTPS-only). Enable when the app is
# served over HTTPS (strongly recommended for internet-exposed deployments).
# Left off by default so plain-HTTP LAN access keeps working out of the box.
SECURE_COOKIES = _env_flag("SIMKLARR_SECURE_COOKIES", False)

# Optional shared secret required by the Plex webhook endpoint. When set,
# incoming webhook requests must present ?token=<secret> (or an
# X-Webhook-Token header). Unset keeps the endpoint open (backward compatible).
WEBHOOK_TOKEN = env_get("SIMKLARR_WEBHOOK_TOKEN", "").strip()

# Password policy. Minimum length is enforced on every new/changed password.
# MAX guards the hashing routine against denial-of-service via huge inputs.
MIN_PASSWORD_LENGTH = _env_int("SIMKLARR_MIN_PASSWORD_LENGTH", 8)
MAX_PASSWORD_LENGTH = 1024

# Maximum accepted request-body size (MB). Protects endpoints such as
# /backup/restore (which parses an uploaded JSON file) from memory-exhaustion
# via oversized uploads; Flask returns 413 for anything larger.
MAX_CONTENT_LENGTH_MB = _env_int("SIMKLARR_MAX_UPLOAD_MB", 32)

# Optional comma-separated allowlist of Host header values the app answers to.
# When set, requests with any other Host are rejected — a defence against
# Host-header injection if the container is ever reachable outside the proxy.
# Unset = accept any Host (backward compatible).
ALLOWED_HOSTS = tuple(
    h.strip().lower()
    for h in env_get("SIMKLARR_ALLOWED_HOSTS", "").split(",")
    if h.strip()
)

# HSTS is emitted only on responses that are actually served over HTTPS
# (request.is_secure respects X-Forwarded-Proto behind the proxy), so it is safe
# to leave enabled even for plain-HTTP LAN access.
HSTS_ENABLED = _env_flag("SIMKLARR_HSTS", True)
HSTS_MAX_AGE = _env_int("SIMKLARR_HSTS_MAX_AGE", 31536000)  # 1 year

# CSRF protection settings
CSRF_COOKIE_NAME = "simklarr_csrf"
CSRF_HEADER_NAMES = ("X-CSRFToken", "X-CSRF-Token")
CSRF_FORM_FIELD = "_csrf_token"
# Endpoints that must accept unauthenticated / cross-context POSTs.
CSRF_EXEMPT_ENDPOINTS = {"login_page", "plex_webhook", "static", "health"}

# Honor X-Forwarded headers when running behind a reverse proxy so that
# request.url_root uses the external address and scheme. ``x_for`` is set from
# the trusted-proxy count above so client IPs used for rate limiting are only
# taken from X-Forwarded-For when a proxy is actually declared.
app.wsgi_app = ProxyFix(
    app.wsgi_app, x_for=TRUSTED_PROXY_COUNT, x_proto=1, x_host=1
)
# Generate a strong random secret key if not provided via env
app.secret_key = os.environ.get('FLASK_SECRET_KEY') or secrets.token_hex(32)
# Secure session cookie settings for internet-exposed deployment
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=SECURE_COOKIES,
    PERMANENT_SESSION_LIFETIME=86400,  # 24 hours
    MAX_CONTENT_LENGTH=MAX_CONTENT_LENGTH_MB * 1024 * 1024,
)


@app.context_processor
def inject_version():
    return {"app_version": APP_VERSION}

SYNC_INTERVAL_MINUTES = 60  # default frequency
SYNC_COLLECTION = False
SYNC_RATINGS = True
SYNC_WATCHED = True  # honoured on every sync run
SYNC_LIKED_LISTS = False
SYNC_WATCHLISTS = False
SYNC_PLAYBACK = False  # mirror in-progress resume points ("continue watching")
SYNC_RECOMMENDATIONS = False  # materialize recommendations/trending as Plex collections
LIVE_SYNC = False
SYNC_PROVIDER = "none"  # simkl | none

CONFIG_DIR = env_get("SIMKLARR_CONFIG_DIR", "/config")
STATE_DIR = env_get("SIMKLARR_STATE_DIR", "/state")
AUTH_FILE = os.path.join(CONFIG_DIR, "auth.json")
STATE_FILE = os.path.join(STATE_DIR, "state.json")
PROVIDER_FILE = os.path.join(CONFIG_DIR, "provider.json")
CREDENTIALS_FILE = os.path.join(CONFIG_DIR, "credentials.json")
SELECTED_USER_FILE = os.path.join(CONFIG_DIR, "selected_user.json")
SAFE_MODE = False
scheduler = BackgroundScheduler()
plex = None  # will hold PlexServer instance
plex_account = None  # will hold MyPlexAccount instance
_plex_connection_ok = False  # Flag: True after successful connection, False on failure
_sync_lock = Lock()  # Prevent concurrent sync execution
_scheduler_lock = Lock()  # Serialize scheduler start/stop/retry
# Startup Plex reconnect: exponential backoff capped so a boot-time DNS blip
# cannot disable sync forever, and Flask/WSGI can come up immediately.
STARTUP_RETRY_INITIAL_DELAY = 1.0
STARTUP_RETRY_MAX_DELAY = 30.0
_startup_retry_stop = Event()
_startup_retry_thread: Optional[Thread] = None
_scheduler_expected = False  # True when sync is supposed to be running
_scheduler_boot_state = "idle"  # idle|starting|retrying|running|failed|stopped

# Sync direction constants
DIRECTION_BOTH = "both"
DIRECTION_PLEX_TO_SERVICE = "plex_to_service"
DIRECTION_SERVICE_TO_PLEX = "service_to_plex"

# Default per-sync-type direction (owner only)
HISTORY_SYNC_DIRECTION = DIRECTION_BOTH
LISTS_SYNC_DIRECTION = DIRECTION_BOTH
WATCHLISTS_SYNC_DIRECTION = DIRECTION_BOTH
RATINGS_SYNC_DIRECTION = DIRECTION_BOTH
COLLECTION_SYNC_DIRECTION = DIRECTION_BOTH
# Which side wins when the Plex and Simkl ratings for a title differ. Only used
# in the bidirectional ratings mode. "simkl" (default) or "plex". Set it with
# SIMKLARR_RATINGS_CONFLICT_WINNER or in settings.json. The env var wins.
RATINGS_CONFLICT_WINNER_ENV = "SIMKLARR_RATINGS_CONFLICT_WINNER"
RATINGS_CONFLICT_WINNER = _strict_choice(
    env_get(RATINGS_CONFLICT_WINNER_ENV), RATINGS_WINNERS, "simkl", RATINGS_CONFLICT_WINNER_ENV
)

# Watchlist sync behavior
WATCHLIST_CONFLICT_RESOLUTION = "last_wins"  # "last_wins" | "additive_only" | "manual"
WATCHLIST_REMOVAL_ENABLED = True
# Pass removals on between the Plex watchlist and Simkl plan-to-watch. Off by
# default. Can be switched on with SIMKLARR_WATCHLIST_REMOVAL_SYNC or in
# settings.json, and the env var wins when both are set.
# WATCHLIST_REMOVAL_ENABLED above is not used.
WATCHLIST_REMOVAL_SYNC_ENV = "SIMKLARR_WATCHLIST_REMOVAL_SYNC"
WATCHLIST_REMOVAL_SYNC = _env_flag(WATCHLIST_REMOVAL_SYNC_ENV, False)

# Redirect URI management – saved URIs and active selection per service
REDIRECT_URIS = {
    "simkl": {"saved": [], "active": ""},
}

# Global storage for session-based Plex credentials (for scheduler access)
session_plex_credentials = {
    'token': None,    # Authentication token obtained via web login
    'baseurl': None   # Normalized server base URL
}

# Event used to cancel an ongoing sync
stop_event = Event()

# --------------------------------------------------------------------------- #
# LIVE SYNC STATUS (shared with the web UI)
# --------------------------------------------------------------------------- #
# Snapshot of the most recent / current sync run, surfaced on the Sync page so
# the user can see when a run started, when it finished and what triggered it.
_sync_state_lock = Lock()
SYNC_STATE = {
    "running": False,
    "trigger": None,     # "scheduled" | "once" | "live"
    "mode": None,        # "full" | "watchlist"
    "started_at": None,  # ISO-8601 UTC
    "finished_at": None, # ISO-8601 UTC
    "result": None,      # "success" | "error" | "stopped"
}


def _mark_sync_start(trigger: str, mode: str = "full") -> None:
    """Record that a sync run has just begun."""
    with _sync_state_lock:
        SYNC_STATE["running"] = True
        SYNC_STATE["trigger"] = trigger
        SYNC_STATE["mode"] = mode
        SYNC_STATE["started_at"] = datetime.now(timezone.utc).isoformat()
        SYNC_STATE["finished_at"] = None
        SYNC_STATE["result"] = None
    logger.info("Sync run started (trigger=%s, mode=%s)", trigger, mode)


def _mark_sync_finish(result: str) -> None:
    """Record that the current sync run has finished."""
    with _sync_state_lock:
        SYNC_STATE["running"] = False
        SYNC_STATE["finished_at"] = datetime.now(timezone.utc).isoformat()
        SYNC_STATE["result"] = result
    logger.info("Sync run finished (result=%s)", result)


def ensure_directory(path: str) -> None:
    """Create ``path`` with 0700 permissions if missing."""
    if not os.path.isdir(path):
        os.makedirs(path, mode=0o700, exist_ok=True)
        logger.info("Created missing directory %s; continuing start-up.", path)


def verify_volume(path: str, name: str) -> None:
    """Ensure ``path`` exists and is a mounted volume."""
    if not os.path.isdir(path):
        raise SystemExit(
            f"Required {name} directory '{path}' is missing. Bind mount a volume."
        )
    if not os.path.ismount(path):
        raise SystemExit(
            f"{name} directory '{path}' must be a mounted volume."
        )


# --------------------------------------------------------------------------- #
# AUTH / SETTINGS
# --------------------------------------------------------------------------- #
SETTINGS_FILE = os.path.join(CONFIG_DIR, "settings.json")


# --------------------------------------------------------------------------- #
# USER AUTHENTICATION (Simklarr login)
# --------------------------------------------------------------------------- #
_login_attempts: Dict[str, list] = {}  # IP → list of timestamps
_LOGIN_MAX_ATTEMPTS = 5
_LOGIN_WINDOW_SECONDS = 300  # 5 minutes


def _is_rate_limited(ip: str) -> bool:
    """Return True if the IP has exceeded the login attempt limit."""
    now = time.time()
    attempts = _login_attempts.get(ip, [])
    # Remove old attempts outside the window
    attempts = [t for t in attempts if now - t < _LOGIN_WINDOW_SECONDS]
    _login_attempts[ip] = attempts
    return len(attempts) >= _LOGIN_MAX_ATTEMPTS


def _record_login_attempt(ip: str) -> None:
    """Record a failed login attempt for rate limiting."""
    if ip not in _login_attempts:
        _login_attempts[ip] = []
    _login_attempts[ip].append(time.time())


def _reset_login_attempts(ip: str) -> None:
    """Clear recorded attempts for an IP (e.g. after a successful login)."""
    _login_attempts.pop(ip, None)


def _client_ip() -> str:
    """Best-effort client IP.

    ``request.remote_addr`` already reflects X-Forwarded-For when
    ``TRUSTED_PROXY_COUNT`` > 0 (see ProxyFix setup); otherwise it is the
    direct peer address, which cannot be spoofed by the client.
    """
    return (request.remote_addr if has_request_context() else None) or "unknown"


def _password_meets_policy(password: str) -> bool:
    """Return True when a password satisfies the current length policy."""
    return MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH


def load_credentials() -> dict:
    """Load user credentials from CREDENTIALS_FILE."""
    if os.path.exists(CREDENTIALS_FILE):
        try:
            with open(CREDENTIALS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as exc:
            logger.error("Failed to load credentials: %s", exc)
    return {}


def save_credentials(data: dict) -> None:
    """Persist user credentials to CREDENTIALS_FILE."""
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        with open(CREDENTIALS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        # Restrict file permissions so only owner can read
        os.chmod(CREDENTIALS_FILE, 0o600)
    except Exception as exc:
        logger.error("Failed to save credentials: %s", exc)


def ensure_default_credentials() -> None:
    """Create default admin/admin credentials if none exist."""
    creds = load_credentials()
    if not creds.get("username") or not creds.get("password_hash"):
        creds = {
            "username": "admin",
            "password_hash": generate_password_hash(
                "admin", method="pbkdf2:sha256", salt_length=16
            ),
            # Flags the still-default admin/admin login so the app can force a
            # password change on first sign-in (see login_page).
            "is_default": True,
        }
        save_credentials(creds)
        logger.info("Default credentials created (admin/admin). Change the password!")


def verify_credentials(username: str, password: str) -> bool:
    """Verify username/password against stored credentials."""
    creds = load_credentials()
    stored_user = creds.get("username", "")
    stored_hash = creds.get("password_hash", "")
    if not stored_user or not stored_hash:
        return False
    # Constant-time comparison for username
    user_ok = hmac.compare_digest(username.lower(), stored_user.lower())
    pass_ok = check_password_hash(stored_hash, password)
    return user_ok and pass_ok


def _safe_next_url(target):
    """Return target if it is a local path (plus query), otherwise None.

    Only paths that start with a single "/" are allowed, so a "next"
    parameter cannot send the browser to another site. Protocol-relative
    ("//host"), backslash and control-character tricks are rejected.
    """
    if not target or not isinstance(target, str):
        return None
    if not target.startswith("/") or target.startswith("//"):
        return None
    if "\\" in target or any(ord(ch) < 32 or ord(ch) == 127 for ch in target):
        return None
    parts = urlsplit(target)
    if parts.scheme or parts.netloc:
        return None
    return target


# Older redirect URIs point at /simkl, which forwards to /oauth/<service>.
_LEGACY_OAUTH_CALLBACK_PATHS = {"/simkl"}


def _is_oauth_callback_path(path: str) -> bool:
    """True for provider callbacks such as /oauth/simkl, not /oauth itself."""
    if path.rstrip("/") in _LEGACY_OAUTH_CALLBACK_PATHS and path != "/":
        return True
    if not path.startswith("/oauth/"):
        return False
    rest = path[len("/oauth/"):].strip("/")
    return bool(rest) and "/" not in rest


def _request_target() -> str:
    """Current path plus query string, without a trailing "?"."""
    if request.query_string:
        return request.path + "?" + request.query_string.decode("latin-1")
    return request.path


OAUTH_STATE_TTL_SECONDS = 10 * 60
_OAUTH_STATE_SESSION_KEY = "oauth_states"


def start_oauth_state(service: str) -> str:
    """Create a single-use OAuth state for `service` and keep it in the session.

    The state goes on the provider authorize URL and must come back on the
    callback, so a callback this browser did not start is rejected.
    """
    state = secrets.token_urlsafe(32)
    states = dict(session.get(_OAUTH_STATE_SESSION_KEY) or {})
    states[service] = {"state": state, "created": time.time()}
    session[_OAUTH_STATE_SESSION_KEY] = states
    return state


def check_oauth_state(service: str, received: str) -> bool:
    """Return True if `received` matches the state started for `service`.

    The stored state is removed on every check, so it works once. Missing,
    wrong and expired states return False.
    """
    states = dict(session.get(_OAUTH_STATE_SESSION_KEY) or {})
    stored = states.pop(service, None)
    session[_OAUTH_STATE_SESSION_KEY] = states
    if not isinstance(stored, dict):
        return False
    expected = stored.get("state")
    created = stored.get("created")
    if not received or not isinstance(expected, str) or not expected:
        return False
    if not hmac.compare_digest(
        str(received).encode("utf-8"), expected.encode("utf-8")
    ):
        return False
    if not isinstance(created, (int, float)):
        return False
    return time.time() - created <= OAUTH_STATE_TTL_SECONDS


def login_required(f):
    """Decorator to require authentication for a route."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not session.get("authenticated"):
            # Providers send the browser back to /oauth/<service>?code=...
            # The callback has to run even when this browser is not logged in.
            if _is_oauth_callback_path(request.path):
                return f(*args, **kwargs)
            if request.is_json or request.headers.get("X-Requested-With") == "XMLHttpRequest":
                return jsonify({"success": False, "error": "Authentication required"}), 401
            next_url = _safe_next_url(_request_target())
            if next_url and next_url != "/":
                return redirect(url_for("login_page", next=next_url))
            return redirect(url_for("login_page"))
        return f(*args, **kwargs)
    return decorated_function


# --------------------------------------------------------------------------- #
# CSRF PROTECTION (synchronizer token, cookie-distributed)
# --------------------------------------------------------------------------- #
def get_csrf_token() -> str:
    """Return the session CSRF token, creating one if needed."""
    token = session.get("_csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf_token"] = token
    return token


def _extract_request_csrf() -> str:
    """Pull the CSRF token from headers, form data or a JSON body."""
    for header in CSRF_HEADER_NAMES:
        val = request.headers.get(header)
        if val:
            return val
    val = request.form.get(CSRF_FORM_FIELD)
    if val:
        return val
    if request.is_json:
        data = request.get_json(silent=True) or {}
        if isinstance(data, dict) and data.get(CSRF_FORM_FIELD):
            return str(data.get(CSRF_FORM_FIELD))
    return ""


def _wants_json_response() -> bool:
    return bool(
        request.is_json
        or request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or "application/json" in request.headers.get("Accept", "")
    )


# Endpoints reachable while a forced password change is pending.
_PW_CHANGE_ALLOWED_ENDPOINTS = {
    "account_password_page",
    "change_password",
    "logout",
    "security_status",
    "static",
    "health",
}


@app.before_request
def _security_before_request():
    """Reject bad Host headers, enforce CSRF and forced password changes."""
    # ---- Host allowlist (opt-in) --------------------------------------------
    if ALLOWED_HOSTS:
        host = (request.host or "").rsplit(":", 1)[0].lower()
        if host not in ALLOWED_HOSTS:
            logger.warning(
                "Rejected request with disallowed Host %r from %s",
                request.host, _client_ip(),
            )
            return ("Bad Request", 400)

    # Unauthenticated liveness/readiness probe. Must stay reachable during
    # login rate limiting, CSRF checks and a forced password change.
    if request.path == "/health":
        return None

    endpoint = request.endpoint or ""
    authenticated = bool(session.get("authenticated"))

    # Make sure an authenticated session always carries a CSRF token so the
    # cookie can be published (see _publish_csrf_cookie).
    if authenticated:
        get_csrf_token()

    # ---- CSRF validation (only for state-changing, authenticated requests) --
    if request.method not in ("GET", "HEAD", "OPTIONS", "TRACE"):
        if authenticated and endpoint not in CSRF_EXEMPT_ENDPOINTS:
            expected = session.get("_csrf_token", "")
            provided = _extract_request_csrf()
            if not expected or not provided or not hmac.compare_digest(
                str(provided), str(expected)
            ):
                logger.warning(
                    "CSRF validation failed for %s %s from %s",
                    request.method, request.path, _client_ip(),
                )
                if _wants_json_response():
                    return jsonify(
                        {"success": False, "error": "CSRF validation failed"}
                    ), 400
                return ("CSRF validation failed", 400)

    # ---- Forced password change (default admin/admin credentials) -----------
    if (
        authenticated
        and session.get("must_change_password")
        and endpoint not in _PW_CHANGE_ALLOWED_ENDPOINTS
    ):
        if _wants_json_response():
            return jsonify(
                {
                    "success": False,
                    "error": "Password change required",
                    "redirect": url_for("account_password_page"),
                }
            ), 403
        return redirect(url_for("account_password_page"))

    return None


@app.after_request
def _publish_csrf_cookie(response):
    """Expose the CSRF token to JS via a readable, same-site cookie."""
    if session.get("authenticated"):
        token = session.get("_csrf_token")
        if token:
            response.set_cookie(
                CSRF_COOKIE_NAME,
                token,
                max_age=86400,
                samesite="Lax",
                secure=SECURE_COOKIES,
                httponly=False,
            )
    return response


@app.after_request
def _security_headers(response):
    """Attach hardening headers suitable for public (reverse-proxied) exposure."""
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = (
        "geolocation=(), microphone=(), camera=(), payment=(), usb=()"
    )
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    # Content-Security-Policy: the UI ships inline <script>/<style> and pulls
    # Google Fonts, so those are allowed explicitly. frame-ancestors 'none'
    # blocks clickjacking, object-src 'none' blocks plugin injection, and
    # base-uri/form-action 'self' block base-tag and form-hijacking tricks.
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' data: https:; "
        "connect-src 'self'; "
        "base-uri 'self'; "
        "form-action 'self'; "
        "frame-ancestors 'none'; "
        "object-src 'none'"
    )
    # Only advertise HSTS when the response is actually over HTTPS.
    if HSTS_ENABLED and request.is_secure:
        response.headers["Strict-Transport-Security"] = (
            f"max-age={HSTS_MAX_AGE}; includeSubDomains"
        )
    # Reduce framework/version disclosure.
    response.headers["Server"] = "Simklarr"
    return response


@app.errorhandler(413)
def _too_large(_exc):
    """Clean 413 instead of a stack page when a body exceeds MAX_CONTENT_LENGTH."""
    if _wants_json_response():
        return jsonify({"success": False, "error": "Request too large"}), 413
    return ("Request too large", 413)


@app.context_processor
def inject_csrf_token():
    """Make ``csrf_token()`` available inside templates."""
    return {"csrf_token": get_csrf_token}


# --------------------------------------------------------------------------- #
# PROVIDER SELECTION
# --------------------------------------------------------------------------- #
def load_provider() -> None:
    """Load selected sync provider from file."""
    global SYNC_PROVIDER
    if os.path.exists(PROVIDER_FILE):
        try:
            with open(PROVIDER_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            # Trakt support was removed; a saved "trakt" choice means no provider.
            provider = data.get("provider", "none")
            SYNC_PROVIDER = "simkl" if provider in ("simkl", "both") else "none"
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to load provider: %s", exc)


def save_provider(provider: str) -> None:
    """Persist selected sync provider to file."""
    global SYNC_PROVIDER
    SYNC_PROVIDER = provider
    try:
        with open(PROVIDER_FILE, "w", encoding="utf-8") as f:
            json.dump({"provider": provider}, f, indent=2)
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to save provider: %s", exc)


# --------------------------------------------------------------------------- #
# PERSISTENT SETTINGS
# --------------------------------------------------------------------------- #
def load_settings() -> None:
    """Load sync settings from :data:`SETTINGS_FILE` if present."""
    global SYNC_INTERVAL_MINUTES, SYNC_COLLECTION, SYNC_RATINGS, SYNC_WATCHED
    global SYNC_LIKED_LISTS, SYNC_WATCHLISTS, SYNC_PLAYBACK, SYNC_RECOMMENDATIONS, LIVE_SYNC
    global HISTORY_SYNC_DIRECTION, LISTS_SYNC_DIRECTION
    global WATCHLISTS_SYNC_DIRECTION, RATINGS_SYNC_DIRECTION, COLLECTION_SYNC_DIRECTION
    global WATCHLIST_CONFLICT_RESOLUTION, WATCHLIST_REMOVAL_ENABLED, WATCHLIST_REMOVAL_SYNC
    global REDIRECT_URIS, RATINGS_CONFLICT_WINNER
    if os.path.exists(SETTINGS_FILE):
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            SYNC_INTERVAL_MINUTES = int(data.get("minutes", SYNC_INTERVAL_MINUTES))
            SYNC_COLLECTION = data.get("collection", SYNC_COLLECTION)
            SYNC_RATINGS = data.get("ratings", SYNC_RATINGS)
            SYNC_WATCHED = data.get("watched", SYNC_WATCHED)
            SYNC_LIKED_LISTS = data.get("liked_lists", SYNC_LIKED_LISTS)
            SYNC_WATCHLISTS = data.get("watchlists", SYNC_WATCHLISTS)
            SYNC_PLAYBACK = data.get("playback", SYNC_PLAYBACK)
            SYNC_RECOMMENDATIONS = data.get("recommendations", SYNC_RECOMMENDATIONS)
            LIVE_SYNC = data.get("live_sync", LIVE_SYNC)
            HISTORY_SYNC_DIRECTION = data.get("history_direction", HISTORY_SYNC_DIRECTION)
            LISTS_SYNC_DIRECTION = data.get("lists_direction", LISTS_SYNC_DIRECTION)
            WATCHLISTS_SYNC_DIRECTION = data.get(
                "watchlists_direction", WATCHLISTS_SYNC_DIRECTION
            )
            RATINGS_SYNC_DIRECTION = data.get("ratings_direction", RATINGS_SYNC_DIRECTION)
            COLLECTION_SYNC_DIRECTION = data.get(
                "collection_direction", COLLECTION_SYNC_DIRECTION
            )
            WATCHLIST_CONFLICT_RESOLUTION = data.get("watchlist_conflict_resolution", WATCHLIST_CONFLICT_RESOLUTION)
            WATCHLIST_REMOVAL_ENABLED = data.get("watchlist_removal_enabled", WATCHLIST_REMOVAL_ENABLED)
            if env_get(WATCHLIST_REMOVAL_SYNC_ENV) is not None:
                WATCHLIST_REMOVAL_SYNC = _env_flag(WATCHLIST_REMOVAL_SYNC_ENV, False)
            else:
                WATCHLIST_REMOVAL_SYNC = _strict_bool(
                    data.get("watchlist_removal_sync"), WATCHLIST_REMOVAL_SYNC
                )
            if env_get(RATINGS_CONFLICT_WINNER_ENV) is not None:
                RATINGS_CONFLICT_WINNER = _strict_choice(
                    env_get(RATINGS_CONFLICT_WINNER_ENV), RATINGS_WINNERS, "simkl", RATINGS_CONFLICT_WINNER_ENV
                )
            else:
                RATINGS_CONFLICT_WINNER = _strict_choice(
                    data.get("ratings_conflict_winner"),
                    RATINGS_WINNERS,
                    RATINGS_CONFLICT_WINNER,
                    "ratings_conflict_winner in settings.json",
                )
            # Redirect URIs
            stored_uris = data.get("redirect_uris")
            if stored_uris and isinstance(stored_uris, dict):
                for svc in ("simkl",):
                    if svc in stored_uris and isinstance(stored_uris[svc], dict):
                        REDIRECT_URIS[svc]["saved"] = stored_uris[svc].get("saved", [])
                        REDIRECT_URIS[svc]["active"] = stored_uris[svc].get("active", "")
            logger.info("Loaded sync settings from %s", SETTINGS_FILE)
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to load settings: %s", exc)


def save_settings() -> None:
    """Persist current sync settings to :data:`SETTINGS_FILE`."""
    data = {
        "minutes": SYNC_INTERVAL_MINUTES,
        "collection": SYNC_COLLECTION,
        "ratings": SYNC_RATINGS,
        "watched": SYNC_WATCHED,
        "liked_lists": SYNC_LIKED_LISTS,
        "watchlists": SYNC_WATCHLISTS,
        "playback": SYNC_PLAYBACK,
        "recommendations": SYNC_RECOMMENDATIONS,
        "live_sync": LIVE_SYNC,
        "history_direction": HISTORY_SYNC_DIRECTION,
        "lists_direction": LISTS_SYNC_DIRECTION,
        "watchlists_direction": WATCHLISTS_SYNC_DIRECTION,
        "ratings_direction": RATINGS_SYNC_DIRECTION,
        "collection_direction": COLLECTION_SYNC_DIRECTION,
        "watchlist_conflict_resolution": WATCHLIST_CONFLICT_RESOLUTION,
        "watchlist_removal_enabled": WATCHLIST_REMOVAL_ENABLED,
        "redirect_uris": REDIRECT_URIS,
    }
    # An env var owns the value when it is set, so the UI never saves it.
    if env_get(WATCHLIST_REMOVAL_SYNC_ENV) is None:
        data["watchlist_removal_sync"] = WATCHLIST_REMOVAL_SYNC
    if env_get(RATINGS_CONFLICT_WINNER_ENV) is None:
        data["ratings_conflict_winner"] = RATINGS_CONFLICT_WINNER
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        logger.info("Saved sync settings to %s", SETTINGS_FILE)
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to save settings: %s", exc)


# --------------------------------------------------------------------------- #
# CUSTOM EXCEPTIONS
# --------------------------------------------------------------------------- #


def get_simkl_redirect_uri() -> str:
    """Return the Simkl redirect URI.

    Priority: 1) active URI from settings, 2) env var, 3) request-based, 4) default.
    """
    # 1. Active URI saved via the UI
    active = REDIRECT_URIS.get("simkl", {}).get("active", "")
    if active:
        return active
    # 2. Environment variable
    uri = os.environ.get("SIMKL_REDIRECT_URI")
    if uri:
        return uri
    if has_request_context():
        return request.url_root.rstrip("/") + "/oauth/simkl"
    return "http://localhost:5030/oauth/simkl"


def normalize_baseurl(url: Optional[str]) -> Optional[str]:
    """Ensure the Plex base URL includes a scheme and no trailing slash."""
    if not url:
        return None
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        url = "http://" + url
    return url.rstrip("/")


def _plex_verify_ssl_enabled() -> bool:
    """Return True when PLEX_VERIFY_SSL asks to verify the local Plex cert."""
    verify_env = os.environ.get("PLEX_VERIFY_SSL", "false").strip().lower()
    return verify_env in ("1", "true", "yes", "on")


def _local_plex_hosts(baseurl: Optional[str] = None) -> Set[str]:
    """Hostnames that belong to the configured local Plex server."""
    hosts: Set[str] = set()
    candidates = [baseurl]
    try:
        _token, stored_baseurl = get_session_credentials()
        candidates.append(stored_baseurl)
    except Exception:  # noqa: BLE001 - session storage may not be ready yet
        pass
    candidates.append(os.environ.get("PLEX_BASEURL"))
    for candidate in candidates:
        normalized = normalize_baseurl(candidate) if candidate else None
        if not normalized:
            continue
        host = urlsplit(normalized).hostname
        if host:
            hosts.add(host.lower())
    return hosts


class _PlexSession(requests.Session):
    """requests.Session that scopes TLS policy to the local Plex host.

    ``PLEX_VERIFY_SSL`` (default false) only applies to the configured Plex
    server, which is often reached over HTTPS with a self-signed cert.
    Public Plex endpoints such as ``discover.provider.plex.tv`` always keep
    certificate verification enabled, even when this session is reused by
    ``PlexServer.myPlexAccount()``.
    """

    def __init__(self, local_hosts: Set[str], verify_local: bool):
        super().__init__()
        self.trust_env = False
        # Default verify stays on so any request that bypasses request()
        # still talks TLS safely to public hosts.
        self.verify = True
        self._local_hosts = {host.lower() for host in local_hosts if host}
        self._verify_local = verify_local

    def verify_for_url(self, url: str) -> bool:
        host = (urlsplit(url).hostname or "").lower()
        if host and host in self._local_hosts:
            return self._verify_local
        return True

    def request(self, method, url, **kwargs):  # type: ignore[override]
        if kwargs.get("verify") is None:
            kwargs["verify"] = self.verify_for_url(url)
        return super().request(method, url, **kwargs)


def _build_plex_session(baseurl: Optional[str] = None) -> requests.Session:
    """Return a configured requests.Session for Plex connections.

    Honors env PLEX_VERIFY_SSL (true/false) for the local Plex server only.
    Defaults to False for that host to support connecting via https to IPs
    without valid certs. Public hosts always verify. Disables proxy
    inheritance from the environment to avoid accidental rerouting.
    """
    return _PlexSession(
        local_hosts=_local_plex_hosts(baseurl),
        verify_local=_plex_verify_ssl_enabled(),
    )


def get_plex_server_legacy():
    """
    Legacy fallback method using token authentication.
    Used when credentials are not provided.
    """
    baseurl = normalize_baseurl(os.environ.get("PLEX_BASEURL"))
    token = os.environ.get("PLEX_TOKEN")
    if not baseurl or not token:
        return None
    try:
        from plexapi.server import PlexServer
        return PlexServer(baseurl, token, session=_build_plex_session(baseurl))
    except Exception as exc:
        logger.error("Failed to connect to Plex using legacy token method: %s", exc)
        return None


def get_plex_server():
    """Return a connected :class:`PlexServer` instance or ``None``."""
    global plex, plex_account, _plex_connection_ok
    if plex is None:
        from flask import has_request_context, session
        token = None
        baseurl = None

        if has_request_context():
            token = session.get('plex_token')
            baseurl = session.get('plex_baseurl')

        if not token or not baseurl:
            stored_token, stored_baseurl = get_session_credentials()
            token = token or stored_token
            baseurl = baseurl or stored_baseurl

        if not baseurl:
            baseurl = os.environ.get("PLEX_BASEURL")
        baseurl = normalize_baseurl(baseurl)

        if not token:
            token = os.environ.get("PLEX_TOKEN")

        if not token or not baseurl:
            logger.error("Missing Plex token or base URL for connection")
            return None

        if token and baseurl:
            try:
                from plexapi.server import PlexServer
                plex = PlexServer(baseurl, token, session=_build_plex_session(baseurl))
                # Create MyPlexAccount only when absolutely necessary, and cache the account ID
                try:
                    temp_account = MyPlexAccount(token=token)
                    # Cache the account ID to avoid future auto-discovery calls
                    plex._cached_account_id = temp_account.id
                    plex_account = temp_account
                except Exception as acc_exc:
                    logger.warning("Could not create MyPlexAccount: %s", acc_exc)
                    plex_account = None
                    if plex:
                        plex._cached_account_id = None
                _plex_connection_ok = True
                logger.info("Successfully connected to Plex using token and configured base URL")
                return plex
            except Exception as exc:
                logger.warning("Token-based authentication failed: %s", exc)
                plex = None

        # Last resort: legacy token-based method
        legacy = get_plex_server_legacy()
        if legacy is not None:
            plex = legacy
            _plex_connection_ok = True
        else:
            _plex_connection_ok = False
        plex_account = None

    return plex


def get_plex_account():
    """Return the authenticated MyPlexAccount instance or None."""
    global plex_account
    # Ensure server connection is established first (which also sets up the account)
    get_plex_server()
    return plex_account


# --------------------------------------------------------------------------- #
# UTILITIES
# --------------------------------------------------------------------------- #
def to_iso_z(value) -> Optional[str]:
    """Convert any ``viewedAt`` variant to ISO-8601 UTC ("...Z")."""
    if value is None:
        return None

    if isinstance(value, datetime):  # datetime / pendulum / arrow
        if value.tzinfo is None:
            # PlexAPI creates naive datetimes in the system's local timezone
            # via datetime.fromtimestamp().  Use astimezone() so Python treats
            # them as local time and converts to UTC correctly.
            value = value.astimezone(timezone.utc)
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

    if isinstance(value, Number):  # int / float
        return datetime.utcfromtimestamp(value).isoformat() + "Z"

    if isinstance(value, str):  # str
        try:  # integer as text
            return datetime.utcfromtimestamp(int(value)).isoformat() + "Z"
        except (TypeError, ValueError):
            pass
        try:  # ISO string
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        except ValueError:
            pass

    logger.warning("Unrecognized viewedAt format: %r (%s)", value, type(value))
    return None


def normalize_year(value: Union[str, int, None]) -> Optional[int]:
    """Return ``value`` as ``int`` if possible, otherwise ``None``."""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        logger.debug("Invalid year value: %r", value)
        return None


# --------------------------------------------------------------------------- #
# AUTH TOKENS
# --------------------------------------------------------------------------- #
def load_auth() -> dict:
    """Load authentication tokens from :data:`AUTH_FILE`."""
    if os.path.exists(AUTH_FILE):
        try:
            with open(AUTH_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to load auth file: %s", exc)
    return {}


def save_auth(data: dict) -> None:
    """Persist authentication tokens to :data:`AUTH_FILE`."""
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        with open(AUTH_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to save auth file: %s", exc)


def load_plex_token() -> bool:
    """Load Plex token + base URL from auth.json if available."""
    auth = load_auth()
    plex_data = auth.get("plex")
    if plex_data:
        token = plex_data.get("token", "")
        baseurl = plex_data.get("baseurl", "")
        if token:
            os.environ["PLEX_TOKEN"] = token
            if baseurl:
                os.environ["PLEX_BASE_URL"] = baseurl
            save_session_credentials(token, baseurl)
            logger.info("Loaded Plex token from %s", AUTH_FILE)
            return True
    return False


def save_plex_token(token: str, baseurl: str = "") -> None:
    """Persist Plex token + base URL to auth.json."""
    auth = load_auth()
    auth["plex"] = {
        "token": token,
        "baseurl": baseurl,
    }
    save_auth(auth)
    logger.info("Saved Plex token to %s", AUTH_FILE)


_simkl_refresh_lock = threading.Lock()
_simkl_refresh_state = {"last_attempt": 0.0}
# Wait this long before retrying a failed refresh so a bad secret does not
# turn every page load into a request to Simkl.
SIMKL_REFRESH_RETRY_SECONDS = 300


def _stored_simkl_tokens() -> dict:
    return load_auth().get("simkl") or {}


def get_simkl_client_id() -> Optional[str]:
    """Return the client id to send to Simkl.

    A Simkl token only works with the app that issued it, so a stored V2 token
    carries its own client id. V1 tokens use SIMKL_CLIENT_ID as before.
    """
    tokens = _stored_simkl_tokens()
    if tokens.get("auth_version") == 2 and tokens.get("client_id"):
        return tokens["client_id"]
    return os.environ.get("SIMKL_CLIENT_ID")


def _simkl_refresh_due(tokens: dict) -> bool:
    expires_at = tokens.get("expires_at")
    return bool(
        tokens.get("auth_version") == 2
        and tokens.get("refresh_token")
        and expires_at
        and int(expires_at) - time.time() < simkl_auth.REFRESH_MARGIN_SECONDS
    )


def refresh_simkl_token_if_due() -> bool:
    """Refresh a V2 access token that is close to expiring. V1 tokens never expire."""
    if not _simkl_refresh_due(_stored_simkl_tokens()):
        return False
    with _simkl_refresh_lock:
        # Another thread may have refreshed while this one waited.
        tokens = _stored_simkl_tokens()
        if not _simkl_refresh_due(tokens):
            return False
        now = time.time()
        if now - _simkl_refresh_state["last_attempt"] < SIMKL_REFRESH_RETRY_SECONDS:
            return False
        _simkl_refresh_state["last_attempt"] = now
        try:
            data = simkl_auth.refresh_tokens(
                tokens["refresh_token"], tokens.get("client_id"), USER_AGENT
            )
        except simkl_auth.SimklAuthError as exc:
            logger.error("Failed to refresh Simkl token: %s", exc)
            return False
        save_simkl_token(
            data["access_token"],
            data.get("refresh_token") or tokens["refresh_token"],
            data.get("expires_in"),
            auth_version=2,
            client_id=tokens.get("client_id"),
        )
        logger.info("Simkl access token refreshed")
        return True


def load_simkl_tokens() -> bool:
    refresh_simkl_token_if_due()
    auth = load_auth()
    tokens = auth.get("simkl")
    if tokens:
        os.environ["SIMKL_ACCESS_TOKEN"] = tokens.get("access_token", "")
        os.environ["SIMKL_EXPIRES_AT"] = str(tokens.get("expires_at", ""))
        logger.info("Loaded Simkl token from %s", AUTH_FILE)
        return True
    return False


def save_simkl_token(
    access_token: str,
    refresh_token: Optional[str] = None,
    expires_in: Optional[int] = None,
    *,
    auth_version: int = 1,
    client_id: Optional[str] = None,
) -> None:
    auth = load_auth()
    entry = {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_at": int(time.time()) + int(expires_in) if expires_in else None,
    }
    if auth_version == 2:
        entry["auth_version"] = 2
        entry["client_id"] = client_id
    auth["simkl"] = entry
    save_auth(auth)
    os.environ["SIMKL_ACCESS_TOKEN"] = access_token
    logger.info("Saved Simkl token to %s", AUTH_FILE)


def _exchange_code_for_simkl_v2(code: str) -> dict:
    flow = session.pop("simkl_oauth", None) or {}
    verifier = flow.get("verifier")
    if not verifier:
        raise simkl_auth.SimklAuthError(
            "The Simkl sign-in was not started from this session. Start again from the Tracker Login page."
        )
    data = simkl_auth.exchange_code(code, get_simkl_redirect_uri(), verifier, USER_AGENT)
    save_simkl_token(
        data["access_token"],
        data.get("refresh_token"),
        data.get("expires_in"),
        auth_version=2,
        client_id=simkl_auth.v2_client_id(),
    )
    logger.info("Simkl token obtained via authorization code (AUTH V2)")
    return data


def exchange_code_for_simkl_tokens(code: str) -> Optional[dict]:
    """Exchange an authorization code. Uses AUTH V2 when SIMKL_V2_CLIENT_ID is set, else V1.

    V2 failures raise SimklAuthError with a message that is safe to show.
    """
    if simkl_auth.v2_enabled():
        return _exchange_code_for_simkl_v2(code)

    client_id = os.environ.get("SIMKL_CLIENT_ID")
    client_secret = os.environ.get("SIMKL_CLIENT_SECRET")
    if not all([code, client_id, client_secret]):
        logger.error("Missing code or Simkl client credentials.")
        return None

    payload = {
        "code": code,
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": get_simkl_redirect_uri(),
        "grant_type": "authorization_code",
    }
    try:
        resp = requests.post(
            "https://api.simkl.com/oauth/token",
            json=payload,
            timeout=30,
            headers={"User-Agent": USER_AGENT},
        )
        resp.raise_for_status()
    except Exception as exc:
        logger.error("Failed to obtain Simkl token: %s", exc)
        return None

    data = resp.json()
    os.environ["SIMKL_ACCESS_TOKEN"] = data["access_token"]
    save_simkl_token(
        data["access_token"],
        data.get("refresh_token"),
        data.get("expires_in"),
    )
    logger.info("Simkl token obtained via authorization code")
    return data


# --------------------------------------------------------------------------- #
# SCHEDULER TASK
# --------------------------------------------------------------------------- #
def validate_bidirectional_sync_config():
    """
    Validate that bidirectional sync is properly configured and warn about any issues.
    """
    selected_user = load_selected_user()
    if not selected_user:
        logger.warning("Bidirectional sync validation: No user selected")
        return False
    
    if not selected_user.get("is_owner", False):
        logger.info("Bidirectional sync validation: User '%s' is a managed user - bidirectional sync will be skipped", 
                   selected_user.get("username", "Unknown"))
        logger.info("Note: Only owner accounts support bidirectional sync (Simkl -> Plex)")
        return False
    
    logger.debug("Bidirectional sync validation: User '%s' is owner - bidirectional sync enabled",
                selected_user.get("username", "Unknown"))
    return True


def sync_watchlists_only():
    """Synchronize the Plex and Simkl watchlists without a history sync.

    Initializes the Plex and Simkl clients itself, so it can run as a
    standalone job. Simkl's plan-to-watch list is the counterpart of the
    Plex Discover watchlist.
    """
    logger.debug("Starting watchlist-only sync...")

    if stop_event.is_set():
        logger.info("Sync cancelled")
        return

    logger.debug("Initializing clients for standalone watchlist sync...")
    if SYNC_PROVIDER != "simkl":
        logger.warning("Watchlist sync requires the Simkl provider.")
        return

    load_simkl_tokens()

    reset_cache()
    if not test_connections():
        logger.error("Watchlist sync cancelled due to connection errors.")
        return

    logger.debug("Getting Plex server...")
    plex = get_plex_server()
    if plex is None:
        logger.error("No Plex server available for watchlist sync")
        return

    logger.debug("Setting up Simkl headers...")
    simkl_token = os.environ.get("SIMKL_ACCESS_TOKEN")
    simkl_client_id = get_simkl_client_id()
    if not (simkl_token and simkl_client_id):
        logger.error("Simkl is not configured. Skipping Simkl watchlist sync.")
        return
    simkl_headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {simkl_token}",
        "simkl-api-key": simkl_client_id,
    }
    logger.debug("Calling sync_watchlist_plex_simkl function...")
    try:
        sync_watchlist_plex_simkl(
            plex,
            simkl_headers,
            direction=WATCHLISTS_SYNC_DIRECTION,
            remove=WATCHLIST_REMOVAL_SYNC,
        )
        logger.debug("Simkl watchlist sync completed successfully")
    except Exception as exc:  # noqa: BLE001
        logger.error("Simkl watchlist sync failed: %s", exc)
        import traceback
        logger.debug("Simkl watchlist sync traceback: %s", traceback.format_exc())


def sync(trigger: str = "scheduled"):
    """Run the main synchronization logic with selected user."""
    if not _sync_lock.acquire(blocking=False):
        logger.warning("Sync already in progress, skipping this run")
        return
    _mark_sync_start(trigger, mode="full")
    errors_before = log_buffer_handler.error_count()
    result = "success"
    try:
        _sync_inner()
    except Exception as exc:
        result = "error"
        import traceback
        logger.error("Sync crashed with unhandled exception: %s", exc)
        logger.error("Traceback: %s", traceback.format_exc())
    finally:
        if stop_event.is_set():
            result = "stopped"
        elif result == "success" and log_buffer_handler.error_count() > errors_before:
            # The inner pipeline logs errors instead of raising (e.g. a failed
            # Plex connection test), so a clean return isn't necessarily success.
            result = "error"
        _mark_sync_finish(result)
        _sync_lock.release()


def sync_watchlists_job(trigger: str = "scheduled"):
    """Entry point for watchlist-only syncs, with shared status tracking.

    Wraps :func:`sync_watchlists_only` so scheduled runs, one-off runs and
    webhook-driven runs all report their start/finish state to the UI. The inner
    function is left untouched because it is also reused inside the full sync.
    """
    if not _sync_lock.acquire(blocking=False):
        logger.warning("Sync already in progress, skipping this watchlist run")
        return
    _mark_sync_start(trigger, mode="watchlist")
    errors_before = log_buffer_handler.error_count()
    result = "success"
    try:
        sync_watchlists_only()
    except Exception as exc:  # noqa: BLE001
        result = "error"
        import traceback
        logger.error("Watchlist sync crashed: %s", exc)
        logger.error("Traceback: %s", traceback.format_exc())
    finally:
        if stop_event.is_set():
            result = "stopped"
        elif result == "success" and log_buffer_handler.error_count() > errors_before:
            result = "error"
        _mark_sync_finish(result)
        _sync_lock.release()


def _sync_ratings(sync_plex, headers, selected_user, simkl_activities) -> bool:
    """Run the ratings sync. Returns False if the sync was cancelled."""
    is_owner = selected_user.get("is_owner", False)
    if SYNC_RATINGS and RATINGS_SYNC_DIRECTION == DIRECTION_BOTH and is_owner:
        if stop_event.is_set():
            logger.info("Sync cancelled")
            return False
        changed = ratings_import_pending() or any(
            has_simkl_category_changed(key, simkl_activities)[0]
            for key in ("movies.rated_at", "tv_shows.rated_at", "anime.rated_at")
        )
        try:
            sync_ratings_both(
                sync_plex, headers, RATINGS_CONFLICT_WINNER, simkl_changed=changed
            )
        except Exception as exc:
            logger.error("Ratings sync failed: %s", exc)
        return True

    if SYNC_RATINGS and RATINGS_SYNC_DIRECTION in (DIRECTION_BOTH, DIRECTION_PLEX_TO_SERVICE):
        if stop_event.is_set():
            logger.info("Sync cancelled")
            return False
        try:
            sync_simkl_ratings(sync_plex, headers)
        except Exception as exc:
            logger.error("Ratings sync (Plex -> Simkl) failed: %s", exc)

    if SYNC_RATINGS and RATINGS_SYNC_DIRECTION in (DIRECTION_BOTH, DIRECTION_SERVICE_TO_PLEX):
        if selected_user.get("is_owner", False):
            if stop_event.is_set():
                logger.info("Sync cancelled")
                return False
            _import_simkl_ratings(sync_plex, headers, simkl_activities)
    return True


def _import_simkl_ratings(sync_plex, headers, simkl_activities) -> None:
    """Import Simkl ratings into Plex.

    Runs when rated_at moved, and once on the first run of a version that fixed
    the import, because the saved snapshot cannot say whether it ever worked.
    """
    m_changed, _ = has_simkl_category_changed("movies.rated_at", simkl_activities)
    tv_changed, _ = has_simkl_category_changed("tv_shows.rated_at", simkl_activities)
    anime_changed, _ = has_simkl_category_changed("anime.rated_at", simkl_activities)
    if not (m_changed or tv_changed or anime_changed or ratings_import_pending()):
        logger.info("Skipping Simkl ratings import (delta): unchanged since last sync")
        return
    try:
        if apply_simkl_ratings(sync_plex, headers):
            mark_ratings_imported()
    except Exception as exc:
        logger.error("Ratings sync (Simkl -> Plex) failed: %s", exc)


def _sync_inner():
    """Internal sync logic (called under _sync_lock)."""
    if stop_event.is_set():
        logger.info("Sync aborted before start")
        return
    # Reset cache to ensure fresh data on every sync start
    reset_cache()
    
    if not test_connections():
        logger.error("Sync cancelled due to connection errors.")
        return

    # Capture a local reference to the Plex server to avoid race conditions
    # (e.g. re-auth or logout in another thread setting global plex to None)
    sync_plex = plex
    if sync_plex is None:
        logger.error("Plex server not available after connection test. Aborting sync.")
        return

    # Check if a user is selected for sync
    selected_user = load_selected_user()
    if not selected_user:
        logger.error("No user selected for sync. Please select a user first.")
        return

    logger.info("Starting sync for user: %s (%s)", selected_user["username"], selected_user["role"])
    
    # Validate bidirectional sync configuration
    validate_bidirectional_sync_config()
    
    # Reload all tokens (Plex token may have been saved to auth.json)
    load_plex_token()
    simkl_enabled = load_simkl_tokens()

    headers = {}
    if simkl_enabled:
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {os.environ.get('SIMKL_ACCESS_TOKEN')}",
            "simkl-api-key": get_simkl_client_id(),
        }

    # --- Delta sync (incremental) ----------------------------------------- #
    # Fetch the provider's last-activity timestamps once. These are read-only
    # calls; when they succeed we can skip service -> Plex pulls whose category
    # has not changed since the previous sync. Any failure leaves the snapshot
    # as ``None`` and every category is pulled as before ("fail open").
    simkl_activities = None
    if headers:
        simkl_activities = get_simkl_last_activities(headers)

    # Get history for the selected user
    account = get_plex_account()
    if account is None:
        logger.error("No Plex account available for sync")
        return

    try:
        # Load lastSync once so Plex and Simkl use the same window.
        last_sync = load_last_plex_sync()
        is_incremental = last_sync is not None

        logger.info("Provider: Simkl")
        simkl_movies, simkl_episodes = get_simkl_history(
            headers, date_from=last_sync
        )
        logger.info(
            "Retrieved %d movies and %d episodes from Simkl",
            len(simkl_movies),
            len(simkl_episodes),
        )

        if stop_event.is_set():
            logger.info("Sync cancelled")
            return
        
        # Fetch Plex history (incremental if lastSync exists, full on first run)
        plex_movies, plex_episodes = get_selected_user_history(mindate=last_sync)
        logger.info("Found %d movies and %d episodes in Plex history.",
                   len(plex_movies), len(plex_episodes))

        # Filter out items already on Simkl to avoid redundant API calls
        simkl_movie_guids = set(simkl_movies)
        plex_eps = {k: (v["show"], v["code"]) for k, v in plex_episodes.items()}
        simkl_eps = {k: (v[0], v[1]) for k, v in simkl_episodes.items()}
        movies_to_add = set(plex_movies) - simkl_movie_guids

        episodes_to_add = episodes_missing_from(plex_eps, simkl_eps)

        logger.info(
            "Found %d movies and %d episodes to add to Simkl",
            len(movies_to_add),
            len(episodes_to_add),
        )

        movies_to_add_fmt = [
            (
                plex_movies[m]["title"],
                plex_movies[m]["year"],
                m,
                plex_movies[m].get("watched_at"),
            )
            for m in movies_to_add
        ]

        if stop_event.is_set():
            logger.info("Sync cancelled")
            return
        # Each episode needs the SHOW GUID (not the episode's) so Simkl can
        # identify the series correctly.
        episodes_to_add_fmt = []
        for e in episodes_to_add:
            if stop_event.is_set():
                logger.info("Sync cancelled")
                return
            ep_info = plex_episodes[e]
            show_title = ep_info["show"]
            code = ep_info["code"]
            watched_at = ep_info.get("watched_at")

            # Try to resolve the show from the Plex library to get a
            # show-level GUID (imdb/tmdb/tvdb).
            show_guid = None
            try:
                show_obj = get_show_from_library(sync_plex, show_title)
                if show_obj:
                    show_guid = imdb_guid(show_obj) or best_guid(show_obj)
            except Exception as exc:
                logger.debug("Failed to obtain GUID for show %s: %s", show_title, exc)

            # Fall back to the episode GUID when no show-level GUID exists.
            if show_guid is None:
                show_guid = e

            episodes_to_add_fmt.append(
                (
                    show_title,
                    code,
                    show_guid,
                    watched_at,
                )
            )
        
        if SYNC_WATCHED and HISTORY_SYNC_DIRECTION in (DIRECTION_BOTH, DIRECTION_PLEX_TO_SERVICE):
            if movies_to_add_fmt or episodes_to_add_fmt:
                update_simkl(headers, movies_to_add_fmt, episodes_to_add_fmt)

        if stop_event.is_set():
            logger.info("Sync cancelled")
            return

        # Plex <- Simkl (only for owner users)
        if HISTORY_SYNC_DIRECTION in (DIRECTION_BOTH, DIRECTION_SERVICE_TO_PLEX) and selected_user.get("is_owner", False):
            # Safety: skip if Plex connection is suspect or incremental sync returned 0 items
            if not _plex_connection_ok:
                logger.warning("Skipping bidirectional sync (Simkl -> Plex): Plex connection was not verified successfully.")
            elif not is_incremental and len(plex_movies) == 0 and len(plex_episodes) == 0 and (len(simkl_movies) > 0 or len(simkl_episodes) > 0):
                logger.warning("Skipping bidirectional sync (Simkl -> Plex): Plex returned 0 items while Simkl has %d. "
                               "This likely indicates a Plex connection issue.",
                               len(simkl_movies) + len(simkl_episodes))
            else:
                movies_to_add_plex = set(simkl_movies) - set(plex_movies)
                episodes_to_add_plex = episodes_missing_from(simkl_eps, plex_eps)
                logger.info(
                    "Found %d movies and %d episodes to add to Plex",
                    len(movies_to_add_plex),
                    len(episodes_to_add_plex),
                )
                movies_to_add_plex_fmt = {
                    (simkl_movies[m][0], simkl_movies[m][1], m)
                    for m in movies_to_add_plex
                }
                episodes_to_add_plex_fmt = {
                    (simkl_episodes[e][0], simkl_episodes[e][1], e)
                    for e in episodes_to_add_plex
                }
                if movies_to_add_plex_fmt or episodes_to_add_plex_fmt:
                    if stop_event.is_set():
                        logger.info("Sync cancelled")
                        return
                    update_plex(sync_plex, movies_to_add_plex_fmt, episodes_to_add_plex_fmt)
        elif HISTORY_SYNC_DIRECTION in (DIRECTION_BOTH, DIRECTION_SERVICE_TO_PLEX):
            movies_to_add_plex = set(simkl_movies) - set(plex_movies)
            episodes_to_add_plex = episodes_missing_from(simkl_eps, plex_eps)
            if movies_to_add_plex or episodes_to_add_plex:
                logger.info("Skipping bidirectional sync for managed user %s: %d movies and %d episodes would have been synced from Simkl to Plex", 
                           selected_user["username"], len(movies_to_add_plex), len(episodes_to_add_plex))


    except Exception as exc:  # noqa: BLE001
        logger.error("Error during sync: %s", exc)
        import traceback
        logger.debug("Sync error traceback: %s", traceback.format_exc())

    # Ratings sync
    if not _sync_ratings(sync_plex, headers, selected_user, simkl_activities):
        return

    if SYNC_WATCHLISTS:
        if stop_event.is_set():
            logger.info("Sync cancelled")
            return
        try:
            sync_watchlist_plex_simkl(
                sync_plex, headers, direction=WATCHLISTS_SYNC_DIRECTION,
                remove=WATCHLIST_REMOVAL_SYNC,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("Simkl watchlist sync failed: %s", exc)

    if SYNC_COLLECTION and COLLECTION_SYNC_DIRECTION in (DIRECTION_BOTH, DIRECTION_PLEX_TO_SERVICE):
        if stop_event.is_set():
            logger.info("Sync cancelled")
            return
        try:
            sync_plex_collection_to_simkl(sync_plex, headers)
        except Exception as exc:
            logger.error("Collection sync failed: %s", exc)

    if SYNC_COLLECTION and COLLECTION_SYNC_DIRECTION in (DIRECTION_BOTH, DIRECTION_SERVICE_TO_PLEX):
        logger.warning(
            "Simkl does not expose collection or custom-list imports through its public API."
        )

    if SYNC_LIKED_LISTS:
        logger.warning("Liked lists sync with Simkl is not yet supported.")

    # Playback progress ("continue watching"). Plex -> Simkl saves resume
    # points on Simkl; Simkl -> Plex writes resume points back into Plex
    # and is limited to the owner account (managed users can't be updated here).
    if SYNC_PLAYBACK:
        if stop_event.is_set():
            logger.info("Sync cancelled")
            return
        is_owner = selected_user.get("is_owner", False)
        try:
            sync_plex_playback_to_simkl(sync_plex, headers)
            if is_owner:
                sync_playback_simkl_to_plex(sync_plex, headers)
        except Exception as exc:  # noqa: BLE001
            logger.error("Playback sync failed: %s", exc)

    # Discovery collections: trending materialized as a dynamic Plex
    # collection. Owner-only (server-level collections) and fully isolated so
    # a failure never aborts the sync.
    if SYNC_RECOMMENDATIONS and selected_user.get("is_owner", False):
        if stop_event.is_set():
            logger.info("Sync cancelled")
            return
        try:
            sync_simkl_trending_to_plex(sync_plex)
        except Exception as exc:  # noqa: BLE001
            logger.error("Discovery collections sync failed: %s", exc)

    if SYNC_WATCHED:
        save_last_plex_sync(datetime.utcnow().isoformat() + "Z")

    # Persist the activity snapshot so the next run can skip unchanged
    # categories. Only stored after a full pass so a partial/aborted sync does
    # not suppress a later pull.
    if simkl_activities is not None:
        update_saved_activities(simkl_activities)

    logger.info("Sync finished.")


# --------------------------------------------------------------------------- #
# FLASK ROUTES
# --------------------------------------------------------------------------- #

# ---- Login / Authentication Routes ----
@app.route("/health", methods=["GET", "HEAD"])
def health():
    """Unauthenticated scheduler health probe for container healthchecks."""
    payload, status = scheduler_health()
    return jsonify(payload), status


@app.route("/login", methods=["GET", "POST"])
def login_page():
    """Display login page and handle authentication."""
    next_url = _safe_next_url(request.values.get("next"))

    if session.get("authenticated"):
        return redirect(next_url or url_for("index"))

    error = None
    if request.method == "POST":
        ip = _client_ip()
        if _is_rate_limited(ip):
            error = "Too many failed attempts. Please wait 5 minutes."
        else:
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            # Reject over-long passwords before hashing to avoid a CPU DoS.
            too_long = len(password) > MAX_PASSWORD_LENGTH
            if not too_long and verify_credentials(username, password):
                _reset_login_attempts(ip)
                session.permanent = True
                session["authenticated"] = True
                session["auth_user"] = username
                session["_csrf_token"] = secrets.token_urlsafe(32)
                session.pop("must_change_password", None)
                session.pop("password_upgrade_notice", None)

                creds = load_credentials()
                is_default = creds.get("is_default")
                if is_default is None:
                    # Legacy credentials without the flag: only treat as default
                    # if they are literally the shipped admin/admin pair.
                    is_default = (
                        username.lower() == "admin" and password == "admin"
                    )
                if is_default:
                    # Still on shipped defaults: force a password change.
                    session["must_change_password"] = True
                    logger.info(
                        "Login with default credentials from %s; forcing "
                        "password change", ip,
                    )
                elif not creds.get("pw_ack") and not _password_meets_policy(
                    password
                ):
                    # Existing custom password that predates the reinforced
                    # policy: show a dismissible upgrade notice (change or ignore).
                    session["password_upgrade_notice"] = True

                logger.info("Successful login from %s", ip)
                return redirect(next_url or url_for("index"))
            else:
                _record_login_attempt(ip)
                error = "Invalid username or password."
                logger.warning("Failed login attempt from %s for user '%s'", ip, username)

    return render_template("login.html", error=error, next_url=next_url or "")


@app.route("/api/change_password", methods=["POST"])
@login_required
def change_password():
    """Change the user password. Requires current username and double confirmation."""
    data = request.get_json(silent=True) or {}
    username = data.get("username", "").strip()
    new_password = data.get("new_password", "")
    confirm_password = data.get("confirm_password", "")

    if not username or not new_password or not confirm_password:
        return jsonify({"success": False, "error": "All fields are required."}), 400

    if new_password != confirm_password:
        return jsonify({"success": False, "error": "Passwords do not match."}), 400

    if len(new_password) > MAX_PASSWORD_LENGTH:
        return jsonify({
            "success": False,
            "error": f"Password must be at most {MAX_PASSWORD_LENGTH} characters.",
        }), 400

    if len(new_password) < MIN_PASSWORD_LENGTH:
        return jsonify({
            "success": False,
            "error": f"Password must be at least {MIN_PASSWORD_LENGTH} characters.",
        }), 400

    creds = load_credentials()
    stored_user = creds.get("username", "")
    if not hmac.compare_digest(username.lower(), stored_user.lower()):
        return jsonify({"success": False, "error": "Invalid username."}), 403

    creds["password_hash"] = generate_password_hash(
        new_password, method="pbkdf2:sha256", salt_length=16
    )
    # A freshly chosen, policy-compliant password clears the default flag and
    # acknowledges the reinforced policy so notices stop appearing.
    creds["is_default"] = False
    creds["pw_ack"] = True
    save_credentials(creds)
    session.pop("must_change_password", None)
    session.pop("password_upgrade_notice", None)
    logger.info("Password changed successfully for user '%s'", username)
    return jsonify({"success": True, "message": "Password changed successfully."})


@app.route("/account/password", methods=["GET"])
@login_required
def account_password_page():
    """Dedicated change-password page (also used for the forced change flow)."""
    forced = bool(session.get("must_change_password"))
    return render_template(
        "account_password.html",
        forced=forced,
        min_password_length=MIN_PASSWORD_LENGTH,
        username=session.get("auth_user", ""),
    )


@app.route("/api/security/status", methods=["GET"])
@login_required
def security_status():
    """Report the current account security posture to the frontend."""
    return jsonify({
        "must_change_password": bool(session.get("must_change_password")),
        "password_upgrade_notice": bool(session.get("password_upgrade_notice")),
        "min_password_length": MIN_PASSWORD_LENGTH,
    })


@app.route("/api/security/ack_password", methods=["POST"])
@login_required
def ack_password_notice():
    """Dismiss the reinforced-password notice ('ignore' choice)."""
    creds = load_credentials()
    creds["pw_ack"] = True
    save_credentials(creds)
    session.pop("password_upgrade_notice", None)
    return jsonify({"success": True})


@app.route("/api/disconnect_service", methods=["POST"])
@login_required
def disconnect_service():
    """Disconnect from a specific service (plex, simkl) and wipe its tokens."""
    data = request.get_json(silent=True) or {}
    service = data.get("service", "").lower()

    if service == "plex":
        # Clear Plex tokens from auth file
        auth = load_auth()
        auth.pop("plex", None)
        save_auth(auth)
        # Clear env vars
        os.environ.pop("PLEX_TOKEN", None)
        os.environ.pop("PLEX_BASE_URL", None)
        # Clear session credentials
        clear_session_credentials()
        # Clear Flask session Plex data
        session.pop("plex_token", None)
        session.pop("plex_baseurl", None)
        # Reset global Plex variables
        global plex, plex_account, _plex_connection_ok
        plex = None
        plex_account = None
        _plex_connection_ok = False
        # Clear selected user
        if os.path.exists(SELECTED_USER_FILE):
            os.remove(SELECTED_USER_FILE)
        logger.info("Disconnected from Plex and wiped all Plex tokens")
        return jsonify({"success": True, "message": "Disconnected from Plex."})

    elif service == "simkl":
        # Clear Simkl tokens from auth file
        auth = load_auth()
        auth.pop("simkl", None)
        save_auth(auth)
        # Clear env vars
        os.environ.pop("SIMKL_ACCESS_TOKEN", None)
        if SYNC_PROVIDER == "simkl":
            save_provider("none")
        logger.info("Disconnected from Simkl and wiped all Simkl tokens")
        return jsonify({"success": True, "message": "Disconnected from Simkl."})

    return jsonify({"success": False, "error": "Unknown service."}), 400


@app.route("/api/wipe_all_data", methods=["POST"])
@login_required
def wipe_all_data():
    """Wipe ALL residual data: tokens, state, config (except credentials)."""
    try:
        # Clear auth file (tokens for all services)
        auth_data = {}
        save_auth(auth_data)

        # Clear env vars for all services
        for var in ["PLEX_TOKEN", "PLEX_BASE_URL", "SIMKL_ACCESS_TOKEN"]:
            os.environ.pop(var, None)

        # Clear session credentials
        clear_session_credentials()

        # Reset global Plex variables
        global plex, plex_account, _plex_connection_ok
        plex = None
        plex_account = None
        _plex_connection_ok = False

        # Clear state files
        for fname in os.listdir(STATE_DIR):
            fpath = os.path.join(STATE_DIR, fname)
            if os.path.isfile(fpath):
                os.remove(fpath)
                logger.info("Removed state file: %s", fpath)

        # Clear config files except credentials.json and settings.json
        for fname in os.listdir(CONFIG_DIR):
            fpath = os.path.join(CONFIG_DIR, fname)
            if os.path.isfile(fpath) and fname not in ("credentials.json", "settings.json"):
                os.remove(fpath)
                logger.info("Removed config file: %s", fpath)

        # Reset provider
        save_provider("none")

        # Stop scheduler
        stop_scheduler()

        logger.info("All residual data wiped successfully")
        return jsonify({"success": True, "message": "All data wiped successfully. Tokens, state and identifiable data have been removed."})
    except Exception as exc:
        logger.error("Failed to wipe data: %s", exc)
        return jsonify({"success": False, "error": str(exc)}), 500


# --------------------------------------------------------------------------- #
# REDIRECT URI MANAGEMENT API
# --------------------------------------------------------------------------- #
@app.route("/api/redirect_uris", methods=["GET"])
@login_required
def get_redirect_uris():
    """Return saved redirect URIs and the currently active one for each service."""
    load_settings()
    # Build the default URI for each service using the current request context
    defaults = {
        "simkl": request.url_root.rstrip("/") + "/oauth/simkl",
    }
    result = {}
    for svc in ("simkl",):
        saved = list(REDIRECT_URIS.get(svc, {}).get("saved", []))
        active = REDIRECT_URIS.get(svc, {}).get("active", "")
        # Ensure the default URI is always present in the list
        if defaults[svc] not in saved:
            saved.insert(0, defaults[svc])
        # Also include the env var value if set and not already listed
        env_uri = os.environ.get(f"{svc.upper()}_REDIRECT_URI", "")
        if env_uri and env_uri not in saved:
            saved.insert(0, env_uri)
        result[svc] = {"saved": saved, "active": active, "default": defaults[svc]}
    return jsonify(result)


@app.route("/api/redirect_uris", methods=["POST"])
@login_required
def save_redirect_uris_api():
    """Save a new redirect URI or set the active one for a service.

    Body JSON: { "service": "simkl", "action": "add"|"remove"|"set_active", "uri": "..." }
    """
    global REDIRECT_URIS
    data = request.get_json(silent=True) or {}
    service = (data.get("service") or "").lower()
    action = data.get("action", "")
    uri = (data.get("uri") or "").strip()

    if service != "simkl":
        return jsonify({"success": False, "error": "Invalid service. Use 'simkl'."}), 400
    if not uri:
        return jsonify({"success": False, "error": "URI is required."}), 400

    saved = REDIRECT_URIS[service].get("saved", [])

    if action == "add":
        if uri in saved:
            return jsonify({"success": False, "error": "URI already exists."}), 409
        saved.append(uri)
        REDIRECT_URIS[service]["saved"] = saved
        save_settings()
        logger.info("Added redirect URI for %s: %s", service, uri)
        return jsonify({"success": True, "message": f"URI added for {service}."})

    elif action == "remove":
        if uri in saved:
            saved.remove(uri)
            REDIRECT_URIS[service]["saved"] = saved
            # If removing the active URI, clear active selection
            if REDIRECT_URIS[service].get("active") == uri:
                REDIRECT_URIS[service]["active"] = ""
            save_settings()
            logger.info("Removed redirect URI for %s: %s", service, uri)
            return jsonify({"success": True, "message": f"URI removed for {service}."})
        return jsonify({"success": False, "error": "URI not found."}), 404

    elif action == "set_active":
        REDIRECT_URIS[service]["active"] = uri
        # Also ensure it's saved
        if uri not in saved:
            saved.append(uri)
            REDIRECT_URIS[service]["saved"] = saved
        save_settings()
        logger.info("Set active redirect URI for %s: %s", service, uri)
        return jsonify({"success": True, "message": f"Active URI set for {service}."})

    return jsonify({"success": False, "error": "Invalid action. Use 'add', 'remove', or 'set_active'."}), 400


@app.route("/", methods=["GET", "POST"])
@login_required
def index():
    global SYNC_INTERVAL_MINUTES, SYNC_COLLECTION, SYNC_RATINGS, SYNC_WATCHED, SYNC_LIKED_LISTS, SYNC_WATCHLISTS, SYNC_PLAYBACK, SYNC_RECOMMENDATIONS, LIVE_SYNC
    global HISTORY_SYNC_DIRECTION, LISTS_SYNC_DIRECTION, WATCHLISTS_SYNC_DIRECTION, RATINGS_SYNC_DIRECTION, COLLECTION_SYNC_DIRECTION

    load_simkl_tokens()
    load_provider()
    load_settings()

    # Change interval and start sync when requested
    if request.method == "POST":
        minutes = int(request.form.get("minutes", 60))
        SYNC_INTERVAL_MINUTES = minutes
        SYNC_COLLECTION = request.form.get("collection") is not None
        SYNC_RATINGS = request.form.get("ratings") is not None
        SYNC_WATCHED = request.form.get("watched") is not None
        SYNC_LIKED_LISTS = request.form.get("liked_lists") is not None
        SYNC_WATCHLISTS = request.form.get("watchlists") is not None
        SYNC_PLAYBACK = request.form.get("playback") is not None
        SYNC_RECOMMENDATIONS = request.form.get("recommendations") is not None
        LIVE_SYNC = request.form.get("live_sync") is not None

        HISTORY_SYNC_DIRECTION = request.form.get("history_direction", DIRECTION_BOTH)
        LISTS_SYNC_DIRECTION = request.form.get("lists_direction", DIRECTION_BOTH)
        WATCHLISTS_SYNC_DIRECTION = request.form.get("watchlists_direction", DIRECTION_BOTH)
        RATINGS_SYNC_DIRECTION = request.form.get("ratings_direction", DIRECTION_BOTH)
        COLLECTION_SYNC_DIRECTION = request.form.get("collection_direction", DIRECTION_BOTH)

        # Check if a managed user is selected and restrict options
        selected_user = load_selected_user()
        if selected_user and not selected_user.get("is_owner", False):
            # For managed users force Plex -> service direction and disable restricted options
            SYNC_COLLECTION = False
            SYNC_LIKED_LISTS = False
            SYNC_WATCHLISTS = False
            HISTORY_SYNC_DIRECTION = DIRECTION_PLEX_TO_SERVICE
            LISTS_SYNC_DIRECTION = DIRECTION_PLEX_TO_SERVICE
            WATCHLISTS_SYNC_DIRECTION = DIRECTION_PLEX_TO_SERVICE
            RATINGS_SYNC_DIRECTION = DIRECTION_PLEX_TO_SERVICE
            COLLECTION_SYNC_DIRECTION = DIRECTION_PLEX_TO_SERVICE
            logger.info(
                "Restricted sync options disabled for managed user: %s",
                selected_user.get("username", "Unknown"),
            )

        if SYNC_PROVIDER == "simkl":
            # Simkl collection sync is one-way because its public API only
            # exposes the five watchlist statuses, not ownership collections.
            COLLECTION_SYNC_DIRECTION = DIRECTION_PLEX_TO_SERVICE
            SYNC_LIKED_LISTS = False

        # Persist final settings to disk after applying restrictions
        save_settings()
        
        # Only start scheduler when manually requested from sync tab
        # Check if a user is selected first
        selected_user = load_selected_user()
        if not selected_user:
            return redirect(
                url_for("index", message="Please select a user first in the Users tab before starting sync!", mtype="error")
            )
        
        start_scheduler()
        
        # Trigger an immediate sync by updating the next run time
        job = scheduler.get_job("sync_job")
        if job:
            scheduler.modify_job("sync_job", next_run_time=datetime.now())
        return redirect(
            url_for("index", message=f"Sync started successfully for user: {selected_user['username']} ({selected_user['role']})!", mtype="success")
        )

    message = request.args.get("message")
    mtype = request.args.get("mtype", "success") if message else None
    next_run = None
    job = scheduler.get_job("sync_job")
    if job:
        next_run = job.next_run_time
    
    selected_user = load_selected_user()
    display_collection = SYNC_COLLECTION
    display_ratings = SYNC_RATINGS
    display_liked_lists = SYNC_LIKED_LISTS
    display_watchlists = SYNC_WATCHLISTS
    display_playback = SYNC_PLAYBACK
    display_recommendations = SYNC_RECOMMENDATIONS
    display_live_sync = LIVE_SYNC

    if SYNC_PROVIDER == "simkl":
        # Liked/custom lists are not supported by Simkl. Collection adds missing Plex
        # library titles to Simkl Plan to Watch without changing existing ones.
        display_liked_lists = False

    if selected_user and not selected_user.get("is_owner", False):
        # Disable restricted options in the UI for managed users
        display_collection = False
        display_liked_lists = False
        display_watchlists = False
    
    return render_template(
        "index.html",
        minutes=SYNC_INTERVAL_MINUTES,
        collection=display_collection,
        ratings=display_ratings,
        watched=SYNC_WATCHED,
        liked_lists=display_liked_lists,
        watchlists=display_watchlists,
        playback=display_playback,
        recommendations=display_recommendations,
        live_sync=display_live_sync,
        history_direction=HISTORY_SYNC_DIRECTION,
        lists_direction=LISTS_SYNC_DIRECTION,
        watchlists_direction=WATCHLISTS_SYNC_DIRECTION,
        ratings_direction=RATINGS_SYNC_DIRECTION,
        collection_direction=COLLECTION_SYNC_DIRECTION,
        provider=SYNC_PROVIDER,
        message=message,
        mtype=mtype,
        next_run=next_run,
    )


@app.route("/sync_once", methods=["POST"])
@login_required
def sync_once():
    global SYNC_INTERVAL_MINUTES, SYNC_COLLECTION, SYNC_RATINGS, SYNC_WATCHED, SYNC_LIKED_LISTS, SYNC_WATCHLISTS, SYNC_PLAYBACK, SYNC_RECOMMENDATIONS, LIVE_SYNC
    global HISTORY_SYNC_DIRECTION, LISTS_SYNC_DIRECTION, WATCHLISTS_SYNC_DIRECTION, RATINGS_SYNC_DIRECTION, COLLECTION_SYNC_DIRECTION

    load_simkl_tokens()
    load_provider()
    load_settings()

    minutes = int(request.form.get("minutes", 60))
    SYNC_INTERVAL_MINUTES = minutes
    SYNC_COLLECTION = request.form.get("collection") is not None
    SYNC_RATINGS = request.form.get("ratings") is not None
    SYNC_WATCHED = request.form.get("watched") is not None
    SYNC_LIKED_LISTS = request.form.get("liked_lists") is not None
    SYNC_WATCHLISTS = request.form.get("watchlists") is not None
    SYNC_PLAYBACK = request.form.get("playback") is not None
    SYNC_RECOMMENDATIONS = request.form.get("recommendations") is not None
    LIVE_SYNC = request.form.get("live_sync") is not None

    HISTORY_SYNC_DIRECTION = request.form.get("history_direction", DIRECTION_BOTH)
    LISTS_SYNC_DIRECTION = request.form.get("lists_direction", DIRECTION_BOTH)
    WATCHLISTS_SYNC_DIRECTION = request.form.get("watchlists_direction", DIRECTION_BOTH)
    RATINGS_SYNC_DIRECTION = request.form.get("ratings_direction", DIRECTION_BOTH)
    COLLECTION_SYNC_DIRECTION = request.form.get("collection_direction", DIRECTION_BOTH)

    selected_user = load_selected_user()
    if selected_user and not selected_user.get("is_owner", False):
        SYNC_COLLECTION = False
        SYNC_LIKED_LISTS = False
        SYNC_WATCHLISTS = False
        HISTORY_SYNC_DIRECTION = DIRECTION_PLEX_TO_SERVICE
        LISTS_SYNC_DIRECTION = DIRECTION_PLEX_TO_SERVICE
        WATCHLISTS_SYNC_DIRECTION = DIRECTION_PLEX_TO_SERVICE
        RATINGS_SYNC_DIRECTION = DIRECTION_PLEX_TO_SERVICE
        COLLECTION_SYNC_DIRECTION = DIRECTION_PLEX_TO_SERVICE
        logger.info(
            "Restricted sync options disabled for managed user: %s",
            selected_user.get("username", "Unknown"),
        )

    if SYNC_PROVIDER == "simkl":
        COLLECTION_SYNC_DIRECTION = DIRECTION_PLEX_TO_SERVICE
        SYNC_LIKED_LISTS = False

    save_settings()

    if not selected_user:
        return redirect(
            url_for("index", message="Please select a user first in the Users tab before starting sync!", mtype="error")
        )

    stop_event.clear()
    only_watchlist = SYNC_WATCHLISTS and not any(
        [SYNC_COLLECTION, SYNC_RATINGS, SYNC_WATCHED, SYNC_LIKED_LISTS]
    )
    if only_watchlist:
        Thread(target=sync_watchlists_job, kwargs={"trigger": "once"}).start()
    else:
        Thread(target=sync, kwargs={"trigger": "once"}).start()

    return redirect(
        url_for(
            "index",
            message=f"One-time sync started successfully for user: {selected_user['username']} ({selected_user['role']})!",
            mtype="success",
        )
    )


@app.route("/oauth")
@login_required
def oauth_index():
    """Landing page for OAuth callbacks."""
    return render_template("oauth.html", service=None, code=None)


@app.route("/oauth/<service>")
@login_required
def oauth_callback(service: str):
    """Handle OAuth callback: auto-exchange code for tokens when possible."""
    service = service.lower()
    if service != "simkl":
        return redirect(url_for("oauth_index"))
    code = request.args.get("code", "")
    error = None

    # The callback is reachable without a login, so only accept a code that
    # comes back with the state created when this session started authorize.
    if code and not check_oauth_state(service, request.args.get("state", "")):
        logger.warning(
            "Rejected %s OAuth callback with a missing, wrong or expired state from %s",
            service, _client_ip(),
        )
        return render_template(
            "oauth.html",
            service=service.capitalize(),
            code=None,
            error=(
                "The authorization state is missing, invalid, expired or already "
                "used. Start the connection again from the Tracker Login page."
            ),
        ), 400

    # Auto-exchange the code for tokens immediately
    if code:
        logger.info("Received OAuth callback for %s with authorization code", service)
        if service == "simkl":
            try:
                result = exchange_code_for_simkl_tokens(code)
            except simkl_auth.SimklAuthError as exc:
                logger.error("Simkl authorization failed: %s", exc)
                result, error = None, str(exc)
            if result:
                if SYNC_PROVIDER == "none":
                    save_provider("simkl")
                logger.info("Simkl authorization completed successfully via OAuth callback")
                return redirect(url_for("config_page"))
            else:
                logger.warning("Auto-exchange failed for Simkl, showing code for manual entry")

    return render_template(
        "oauth.html",
        service=service.capitalize(),
        code=code,
        error=error,
    )


@app.route("/simkl")
@login_required
def simkl_callback():
    target = url_for("oauth_callback", service="simkl")
    if request.query_string:
        target += "?" + request.query_string.decode("latin-1")
    return redirect(target)


@app.route("/config", methods=["GET", "POST"])
@login_required
def config_page():
    """Display configuration status for Simkl."""
    load_simkl_tokens()
    load_provider()
    load_settings()
    if request.method == "POST":
        provider = request.form.get("provider", "none")
        if provider not in ("none", "simkl"):
            provider = "none"
        save_provider(provider)
        if provider == "none":
            stop_scheduler()
        # Removed automatic scheduler start - only manual start from sync tab
        return redirect(url_for("config_page"))
    simkl_configured = bool(os.environ.get("SIMKL_ACCESS_TOKEN"))
    simkl_error = None
    if simkl_auth.v2_enabled():
        try:
            simkl_auth.require_v2_credentials()
        except simkl_auth.SimklAuthError as exc:
            simkl_error = str(exc)
    return render_template(
        "config.html",
        simkl_configured=simkl_configured,
        simkl_error=simkl_error,
        provider=SYNC_PROVIDER,
    )


@app.route("/settings")
@login_required
def settings_page():
    """Display settings page with security and redirect URI management."""
    load_settings()
    return render_template(
        "settings.html",
        simkl_redirect_uri=get_simkl_redirect_uri(),
        min_password_length=MIN_PASSWORD_LENGTH,
    )


@app.route("/authorize/<service>", methods=["GET", "POST"])
@login_required
def authorize_service(service: str):
    """Handle authorization for Simkl."""
    service = service.lower()
    prefill = request.args.get("code", "").strip()
    error = None
    if request.method == "POST":
        code = request.form.get("code", "").strip()
        if service == "simkl" and code:
            try:
                connected = exchange_code_for_simkl_tokens(code)
            except simkl_auth.SimklAuthError as exc:
                logger.error("Simkl authorization failed: %s", exc)
                connected, error = None, str(exc)
            if connected:
                if SYNC_PROVIDER == "none":
                    save_provider("simkl")
                # Removed automatic scheduler start - only manual start from sync tab
                return redirect(url_for("config_page"))

    if service == "simkl":
        auth_url = ""
        if simkl_auth.v2_enabled():
            try:
                client_id, _secret = simkl_auth.require_v2_credentials()
            except simkl_auth.SimklAuthError as exc:
                error = str(exc)
            else:
                verifier, challenge = simkl_auth.new_pkce_pair()
                state = start_oauth_state("simkl")
                session["simkl_oauth"] = {"verifier": verifier}
                auth_url = simkl_auth.build_authorize_url(
                    client_id, get_simkl_redirect_uri(), state, challenge
                )
        else:
            auth_url = (
                "https://simkl.com/oauth/authorize"
                f"?response_type=code&client_id={os.environ.get('SIMKL_CLIENT_ID')}"
                f"&redirect_uri={get_simkl_redirect_uri()}"
                f"&state={quote(start_oauth_state('simkl'))}"
            )
    else:
        return redirect(url_for("config_page"))

    return render_template(
        "authorize.html",
        auth_url=auth_url,
        service=service.capitalize(),
        code=prefill,
        error=error,
    )


@app.route("/clear/<service>", methods=["POST"])
@login_required
def clear_service(service: str):
    """Remove stored tokens for the given service."""
    service = service.lower()
    if service == "simkl":
        os.environ.pop("SIMKL_ACCESS_TOKEN", None)
        auth = load_auth()
        auth.pop("simkl", None)
        save_auth(auth)
        logger.info("Removed Simkl token")
        if SYNC_PROVIDER == "simkl":
            save_provider("none")
    else:
        return jsonify({"success": False, "error": "Unknown service"})
    return redirect(url_for("config_page"))


@app.route("/stop", methods=["POST"])
@login_required
def stop():
    stop_scheduler()
    return redirect(
        url_for("index", message="Sync stopped successfully!", mtype="stopped")
    )


@app.route("/api/sync_status")
@login_required
def api_sync_status():
    """Report the scheduled job and the state of the most recent sync run."""
    job = scheduler.get_job("sync_job")
    next_run = None
    interval_minutes = None
    if job is not None:
        if job.next_run_time is not None:
            next_run = job.next_run_time.isoformat()
        interval = getattr(getattr(job, "trigger", None), "interval", None)
        if interval is not None:
            interval_minutes = int(interval.total_seconds() // 60)

    with _sync_state_lock:
        state = dict(SYNC_STATE)

    resp = jsonify(
        {
            "scheduled": job is not None,
            "interval_minutes": interval_minutes
            if interval_minutes is not None
            else SYNC_INTERVAL_MINUTES,
            "next_run": next_run,
            "running": state["running"],
            "trigger": state["trigger"],
            "mode": state["mode"],
            "started_at": state["started_at"],
            "finished_at": state["finished_at"],
            "result": state["result"],
            "server_time": datetime.now(timezone.utc).isoformat(),
        }
    )
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    return resp


@app.route("/logs")
@login_required
def logs_page():
    """Render the live logs viewer."""
    return render_template("logs.html")


@app.route("/api/logs")
@login_required
def api_logs():
    """Return buffered log entries newer than the ``since`` id (long-poll friendly)."""
    try:
        since = int(request.args.get("since", "0"))
    except (TypeError, ValueError):
        since = 0
    entries = log_buffer_handler.get_since(since, limit=1000)
    resp = jsonify(
        {
            "entries": entries,
            "last_id": log_buffer_handler.latest_id(),
        }
    )
    # Defeat any browser/reverse-proxy caching so the live stream keeps flowing.
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp


@app.route("/webhook", methods=["POST"])
def plex_webhook():
    """Handle Plex webhook events for live synchronization."""
    # Optional shared-secret gate. Only enforced when SIMKLARR_WEBHOOK_TOKEN
    # is configured, so existing setups keep working unchanged.
    if WEBHOOK_TOKEN:
        provided = request.args.get("token") or request.headers.get(
            "X-Webhook-Token", ""
        )
        if not hmac.compare_digest(provided, WEBHOOK_TOKEN):
            logger.warning("Rejected webhook with invalid token from %s", _client_ip())
            return ("", 403)
    if LIVE_SYNC:
        # Trigger a one-off sync immediately
        stop_event.clear()

        if SYNC_PROVIDER == "simkl":
            client_id = get_simkl_client_id()
            token = os.environ.get("SIMKL_ACCESS_TOKEN")
            if client_id and token:
                url = (
                    f"https://api.simkl.com/sync/plex/webhook?client_id={client_id}&token={token}"
                )
                try:
                    requests.post(
                        url,
                        data=request.data,
                        headers={
                            "Content-Type": request.content_type
                            or "application/json"
                        },
                        timeout=10,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Failed to forward webhook to Simkl: %s", exc)
            else:
                logger.warning(
                    "Missing Simkl client ID or access token; cannot forward webhook."
                )

        only_watchlist = SYNC_WATCHLISTS and not any(
            [SYNC_COLLECTION, SYNC_RATINGS, SYNC_WATCHED, SYNC_LIKED_LISTS]
        )
        job_func = sync_watchlists_job if only_watchlist else sync
        scheduler.add_job(
            job_func, "date", run_date=datetime.now(), kwargs={"trigger": "live"}
        )
    return "", 204


@app.route("/users")
@login_required
def users_page():
    """Display Plex users and optional play history counts."""
    # Don't auto-connect here; the page drives authentication interactively.
    # Only attempt an automatic connection when credentials are preconfigured.
    email = os.environ.get("PLEX_EMAIL")
    password = os.environ.get("PLEX_PASSWORD")

    owner = None
    users = []
    watch_counts = None

    if email and password:
        # Only try an automatic connection when credentials are preconfigured.
        try:
            plex_server = get_plex_server()
            account = get_plex_account()

            if plex_server and account:
                # Build the owner entry from the myPlex account.
                owner = {
                    "id": account.id,
                    "username": account.username,
                    "role": "owner",
                    "selectable": True,
                    "is_owner": True,
                }

                # Enumerate managed users (home users).
                try:
                    for user in account.users():
                        logger.debug("MyPlexUser: ID=%s, username=%s, title=%s, home=%s, friend=%s", 
                                    getattr(user, 'id', 'N/A'), 
                                    getattr(user, 'username', 'N/A'), 
                                    getattr(user, 'title', 'N/A'),
                                    getattr(user, 'home', 'N/A'),
                                    getattr(user, 'friend', 'N/A'))
                        
                        # Determine the user's role.
                        if hasattr(user, 'home') and user.home:
                            role = "managed user"
                            selectable = True  # managed users are selectable
                        elif hasattr(user, 'friend') and user.friend:
                            role = "friend"
                            selectable = False  # friends can't be selected for history
                        else:
                            role = "user"
                            selectable = False
                        
                        users.append({
                            "id": user.id,
                            "username": user.username or user.title,
                            "role": role,
                            "selectable": selectable,
                            "home": getattr(user, 'home', False),
                            "friend": getattr(user, 'friend', False),
                            "is_owner": False,
                        })
                    logger.info("Found %d myPlex users", len(users))
                except Exception as exc:
                    logger.error("Failed to get myPlex users: %s", exc)

                selected_id = request.args.get("user")
                if selected_id:
                    try:
                        uid = int(selected_id)
                    except ValueError:
                        logger.warning("Invalid user ID format: %s", selected_id)
                        uid = None
                    
                    if uid is not None:
                        try:
                            # Fetch the play history for the selected user.
                            if uid == account.id:
                                logger.info("Fetching viewing data for owner (account ID: %s)", uid)
                                # Owner: fetch the global history.
                                watch_counts = get_owner_watch_counts(account)
                            else:
                                logger.info("Fetching viewing data for managed user ID: %s", uid)
                                # Managed user: use account.user().
                                watch_counts = get_managed_user_watch_counts(account, uid)
                            
                            logger.info("Successfully fetched watch counts for user %s: %d movies, %d episodes", 
                                       uid, watch_counts["movies"], watch_counts["episodes"])
                                
                        except Exception as exc:
                            logger.error("Failed to fetch history for user ID %s: %s", uid, exc)
                            watch_counts = {
                                "movies": 0,
                                "episodes": 0,
                                "total": 0,
                                "error": str(exc)
                            }
        except Exception as exc:
            logger.warning("Auto-authentication failed, will use interactive mode: %s", exc)

    return render_template(
        "users.html",
        owner=owner,
        users=users,
        watch_counts=watch_counts,
        selected_id=int(request.args.get("user")) if request.args.get("user") else None,
    )


@app.route("/api/auth/plex", methods=["POST"])
@login_required
def api_auth_plex():
    """API endpoint for Plex authentication with email/password and optional 2FA."""
    data = request.get_json()
    email = data.get("email")
    password = data.get("password")
    code = data.get("code")  # 2FA code if provided
    
    if not email or not password:
        return jsonify({"success": False, "error": "Email and password are required"})
    
    try:
        if code:
            # Authentication with 2FA
            account = MyPlexAccount(email, password, code=code)
            logger.info("Successfully authenticated with Plex using 2FA")
        else:
            # Try authentication without 2FA first
            try:
                account = MyPlexAccount(email, password)
                logger.info("Successfully authenticated with Plex (no 2FA required)")
            except Exception as first_exc:
                # Check if the error indicates 2FA is required
                error_str = str(first_exc).lower()
                logger.info("Plex authentication error: %s", error_str)
                
                # Various ways to detect 2FA requirement
                requires_2fa = any([
                    "two-factor" in error_str,
                    "2fa" in error_str,
                    "verification code" in error_str,
                    "code=\"1029\"" in error_str,
                    "1029" in error_str and ("verification" in error_str or "unauthorized" in error_str),
                    ("unauthorized" in error_str and "verification" in error_str),
                    "please enter the verification" in error_str,
                    "enter the verification code" in error_str
                ])
                
                if requires_2fa:
                    logger.info("2FA required - detected from error: %s", error_str)
                    return jsonify({"success": True, "requires_2fa": True})
                else:
                    raise first_exc
        
        # Store authentication in session
        session['plex_email'] = email
        session['plex_password'] = password
        session['plex_token'] = account.authToken  # Store the authentication token
        baseurl = normalize_baseurl(os.environ.get("PLEX_BASEURL"))
        if baseurl:
            session['plex_baseurl'] = baseurl
        if code:
            session['plex_2fa_code'] = code
        session['plex_account_id'] = account.id
        session['plex_username'] = account.username

        # Also save token and base URL for scheduler access
        save_session_credentials(account.authToken, baseurl)
        
        # Update environment variable so scheduler and sync threads can find it
        os.environ["PLEX_TOKEN"] = account.authToken
        
        # Persist Plex token to auth.json so it survives container restarts
        save_plex_token(account.authToken, baseurl or "")
        
        # Reset global Plex variables to force re-authentication with new credentials
        global plex, plex_account, _plex_connection_ok
        plex = None
        plex_account = account
        _plex_connection_ok = False
        
        return jsonify({
            "success": True, 
            "requires_2fa": False,
            "token": f"session_{account.id}",  # Simple session-based token
            "username": account.username,
            "two_factor_enabled": account.twoFactorEnabled
        })
        
    except Exception as exc:
        logger.error("Plex authentication failed: %s", exc)
        return jsonify({"success": False, "error": str(exc)})


@app.route("/api/plex/servers", methods=["GET"])
@login_required
def api_get_servers():
    """API endpoint to get available Plex servers for authenticated user."""
    auth_header = request.headers.get('Authorization')
    if not auth_header or not auth_header.startswith('Bearer '):
        return jsonify({"success": False, "error": "Authorization required"})
    
    # Get account from session - try to reuse existing account object
    account_id = session.get('plex_account_id')
    email = session.get('plex_email')
    password = session.get('plex_password')
    code = session.get('plex_2fa_code')
    
    if not email or not password:
        return jsonify({"success": False, "error": "Authentication session expired"})
    
    try:
        # Try to reuse the global plex_account if it exists and matches
        global plex_account
        if plex_account and hasattr(plex_account, 'id') and plex_account.id == account_id:
            account = plex_account
            logger.info("Reusing existing Plex account session")
        else:
            # Only re-authenticate if we don't have a valid session
            # For 2FA users, avoid re-authentication with same code
            if code:
                # Don't re-authenticate with 2FA code as it's single-use
                # Try without code first, this might work if session is still valid
                try:
                    account = MyPlexAccount(email, password)
                    logger.info("Successfully authenticated with Plex (2FA session still valid)")
                except Exception:
                    # If that fails, we need user to re-authenticate
                    logger.error("2FA session expired, user needs to re-authenticate")
                    return jsonify({"success": False, "error": "2FA session expired, please re-authenticate"})
            else:
                account = MyPlexAccount(email, password)
                logger.info("Successfully authenticated with Plex")
            
            # Update global account reference
            plex_account = account
        
        # Get available servers
        resources = account.resources()
        plex_servers = [r for r in resources if r.product == 'Plex Media Server']
        
        servers = []
        for server in plex_servers:
            server_info = {
                "name": server.name,
                "product": server.product,
            }
            
            # Add optional attributes if they exist
            if hasattr(server, 'version'):
                server_info["version"] = server.version
            if hasattr(server, 'owner'):
                server_info["owner"] = server.owner
            if hasattr(server, 'owned'):
                server_info["owned"] = server.owned
            
            servers.append(server_info)
        
        return jsonify({"success": True, "servers": servers})
        
    except Exception as exc:
        logger.error("Failed to get Plex servers: %s", exc)
        return jsonify({"success": False, "error": str(exc)})


@app.route("/api/plex/users", methods=["GET"])
@login_required
def api_get_users():
    """API endpoint to get users for a specific Plex server."""
    auth_header = request.headers.get('Authorization')
    if not auth_header or not auth_header.startswith('Bearer '):
        return jsonify({"success": False, "error": "Authorization required"})
    
    server_name = request.args.get('server')
    user_id = request.args.get('user')
    
    if not server_name:
        return jsonify({"success": False, "error": "Server name required"})
    
    # Get account from session - try to reuse existing account object
    account_id = session.get('plex_account_id')
    email = session.get('plex_email')
    password = session.get('plex_password')
    code = session.get('plex_2fa_code')
    
    if not email or not password:
        return jsonify({"success": False, "error": "Authentication session expired"})
    
    try:
        # Try to reuse the global plex_account if it exists and matches
        global plex_account
        if plex_account and hasattr(plex_account, 'id') and plex_account.id == account_id:
            account = plex_account
            logger.info("Reusing existing Plex account session")
        else:
            # Only re-authenticate if we don't have a valid session
            # For 2FA users, avoid re-authentication with same code
            if code:
                # Don't re-authenticate with 2FA code as it's single-use
                # Try without code first, this might work if session is still valid
                try:
                    account = MyPlexAccount(email, password)
                    logger.info("Successfully authenticated with Plex (2FA session still valid)")
                except Exception:
                    # If that fails, we need user to re-authenticate
                    logger.error("2FA session expired, user needs to re-authenticate")
                    return jsonify({"success": False, "error": "2FA session expired, please re-authenticate"})
            else:
                account = MyPlexAccount(email, password)
                logger.info("Successfully authenticated with Plex")
            
            # Update global account reference
            plex_account = account
        
        server_name = request.args.get('server')
        user_id = request.args.get('user')
        
        # Get owner info
        owner = {
            "id": account.id,
            "username": account.username,
            "role": "owner",
            "selectable": True,
            "is_owner": True,
        }
        
        # Get managed users
        users = []
        for user in account.users():
            # Determine user role and selectability
            if hasattr(user, 'home') and user.home:
                role = "managed user"
                selectable = True
            elif hasattr(user, 'friend') and user.friend:
                role = "friend"
                selectable = False
            else:
                role = "user"
                selectable = False
            
            users.append({
                "id": user.id,
                "username": user.username or user.title,
                "role": role,
                "selectable": selectable,
                "home": getattr(user, 'home', False),
                "friend": getattr(user, 'friend', False),
                "is_owner": False,
            })
        
        return jsonify({
            "success": True, 
            "owner": owner,
            "users": users,
            "server_name": server_name
        })
        
    except Exception as exc:
        logger.error("Failed to get Plex users: %s", exc)
        return jsonify({"success": False, "error": str(exc)})


@app.route("/api/plex/history", methods=["GET"])
@login_required
def api_get_user_history():
    """API endpoint to get viewing history for a specific user."""
    auth_header = request.headers.get('Authorization')
    if not auth_header or not auth_header.startswith('Bearer '):
        return jsonify({"success": False, "error": "Authorization required"})
    
    server_name = request.args.get('server')
    user_id = request.args.get('user')
    
    if not server_name or not user_id:
        return jsonify({"success": False, "error": "Server name and user ID required"})
    
    # Get account from session - try to reuse existing account object
    account_id = session.get('plex_account_id')
    email = session.get('plex_email')
    password = session.get('plex_password')
    code = session.get('plex_2fa_code')
    
    if not email or not password:
        return jsonify({"success": False, "error": "Authentication session expired"})
    
    try:
        # Try to reuse the global plex_account if it exists and matches
        global plex_account
        if plex_account and hasattr(plex_account, 'id') and plex_account.id == account_id:
            account = plex_account
            logger.info("Reusing existing Plex account session")
        else:
            # Only re-authenticate if we don't have a valid session
            # For 2FA users, avoid re-authentication with same code
            if code:
                # Don't re-authenticate with 2FA code as it's single-use
                # Try without code first, this might work if session is still valid
                try:
                    account = MyPlexAccount(email, password)
                    logger.info("Successfully authenticated with Plex (2FA session still valid)")
                except Exception:
                    # If that fails, we need user to re-authenticate
                    logger.error("2FA session expired, user needs to re-authenticate")
                    return jsonify({"success": False, "error": "2FA session expired, please re-authenticate"})
            else:
                account = MyPlexAccount(email, password)
                logger.info("Successfully authenticated with Plex")
            
            # Update global account reference
            plex_account = account
        
        user_id_int = int(user_id)
        
        # Get viewing history based on user type
        if user_id_int == account.id:
            # Owner history
            movies, episodes = get_owner_plex_history(account)
        else:
            # Managed user history
            movies, episodes = get_managed_user_plex_history(account, user_id_int, server_name)
        
        # Prepare history data
        history_items = []
        
        # Add movies to history
        for movie_data in list(movies.values())[:50]:  # Limit to 50 recent items
            history_items.append({
                "title": movie_data.get("title", "Unknown"),
                "year": movie_data.get("year"),
                "type": "movie",
                "watched_at": movie_data.get("watched_at"),
                "guid": movie_data.get("guid")
            })
        
        # Add episodes to history
        for episode_data in list(episodes.values())[:50]:  # Limit to 50 recent items
            history_items.append({
                "title": episode_data.get("title", "Unknown"),
                "show_title": episode_data.get("show_title"),
                "season": episode_data.get("season"),
                "episode": episode_data.get("episode"),
                "type": "episode",
                "watched_at": episode_data.get("watched_at"),
                "guid": episode_data.get("guid")
            })
        
        # Sort by watched date (most recent first)
        history_items.sort(key=lambda x: x.get("watched_at") or "", reverse=True)
        
        stats = {
            "movies": len(movies),
            "episodes": len(episodes),
            "total": len(movies) + len(episodes)
        }
        
        return jsonify({
            "success": True,
            "stats": stats,
            "history": history_items[:100],  # Return up to 100 items
            "user_id": user_id_int,
            "server_name": server_name
        })
        
    except Exception as exc:
        logger.error("Failed to get user history: %s", exc)
        return jsonify({"success": False, "error": str(exc)})


@app.route("/logout", methods=["POST"])
def logout():
    """Log out from Simklarr session only. Does NOT disconnect from Plex/Simkl."""
    session.pop("authenticated", None)
    session.pop("auth_user", None)
    return jsonify({"success": True, "message": "Successfully logged out", "redirect": "/login"})


# --------------------------------------------------------------------------- #
# SCHEDULER STARTUP
# --------------------------------------------------------------------------- #
def test_connections() -> bool:
    global plex, _plex_connection_ok
    _plex_connection_ok = False
    # Check session first, then fall back to stored credentials and environment variables
    from flask import has_request_context, session

    plex_token = None
    plex_baseurl = None

    if has_request_context():
        plex_token = session.get('plex_token')
        plex_baseurl = session.get('plex_baseurl')

    if not plex_token or not plex_baseurl:
        stored_token, stored_baseurl = get_session_credentials()
        plex_token = plex_token or stored_token
        plex_baseurl = plex_baseurl or stored_baseurl

    if not plex_token:
        plex_token = os.environ.get("PLEX_TOKEN")
    if not plex_baseurl:
        plex_baseurl = os.environ.get("PLEX_BASEURL")

    plex_baseurl = normalize_baseurl(plex_baseurl)

    simkl_token = os.environ.get("SIMKL_ACCESS_TOKEN")
    simkl_client_id = get_simkl_client_id()
    simkl_enabled = SYNC_PROVIDER == "simkl" and bool(simkl_token and simkl_client_id)

    # Require token and base URL for Plex connection
    if not plex_token or not plex_baseurl:
        logger.error("Missing Plex authentication. Provide a token via the web interface or PLEX_TOKEN along with PLEX_BASEURL.")
        return False
    if not simkl_enabled:
        logger.error("Missing environment variables for selected provider.")
        return False

    try:
        plex = get_plex_server()
        if plex is None:
            logger.error("Failed to create Plex server connection")
            return False
        # Test connection by accessing server account info
        plex.account()
        _plex_connection_ok = True
        logger.info("Successfully connected to Plex server.")
    except Exception as exc:
        logger.error("Failed to connect to Plex: %s", exc)
        plex = None
        _plex_connection_ok = False
        return False

    if simkl_enabled:
        headers = {
            "Authorization": f"Bearer {simkl_token}",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            "simkl-api-key": simkl_client_id,
        }
        try:
            simkl_request("GET", "/sync/activities", headers)
            logger.info("Successfully connected to Simkl.")
        except Exception as exc:
            logger.error("Failed to connect to Simkl: %s", exc)
            return False

    return True


def _set_scheduler_boot_state(state: str) -> None:
    global _scheduler_boot_state
    _scheduler_boot_state = state


def _scheduler_is_running() -> bool:
    try:
        return bool(scheduler.running)
    except Exception:  # noqa: BLE001 - scheduler may be mid-rebuild
        return False


def _schedule_sync_job() -> None:
    """Replace any existing interval job with a single sync job."""
    for job in scheduler.get_jobs():
        scheduler.remove_job(job.id)
    logger.info("Removed existing scheduled job(s)")

    only_watchlist = SYNC_WATCHLISTS and not any(
        [SYNC_COLLECTION, SYNC_RATINGS, SYNC_WATCHED, SYNC_LIKED_LISTS]
    )
    job_func = sync_watchlists_job if only_watchlist else sync
    scheduler.add_job(
        job_func,
        "interval",
        minutes=SYNC_INTERVAL_MINUTES,
        id="sync_job",
        replace_existing=True,
        kwargs={"trigger": "scheduled"},
    )
    logger.info(
        "%s job scheduled with interval %d minutes",
        "Watchlist" if only_watchlist else "Sync",
        SYNC_INTERVAL_MINUTES,
    )


def _start_scheduler_now() -> bool:
    """Start the scheduler after a successful connection test.

    Returns True when the scheduler is running with a sync job. Safe to call
    from the startup retry thread and from the UI: a lock prevents a second
    BackgroundScheduler from being started.
    """
    global scheduler, _scheduler_expected
    stop_event.clear()
    with _scheduler_lock:
        if scheduler.state == STATE_STOPPED:
            scheduler = BackgroundScheduler()
        already_running = scheduler.running

    if not already_running:
        if not test_connections():
            return False
        with _scheduler_lock:
            if scheduler.state == STATE_STOPPED:
                scheduler = BackgroundScheduler()
            if not scheduler.running:
                scheduler.start()
                logger.info("Scheduler started")
            _schedule_sync_job()
    else:
        with _scheduler_lock:
            _schedule_sync_job()

    _scheduler_expected = True
    _set_scheduler_boot_state("running")
    return True


def start_scheduler():
    """Start or restart the scheduler, guaranteeing a single active job.

    1. If the scheduler isn't running, start it after the connection test.
    2. Remove every existing job before adding the new one to avoid duplicates.
    """
    if _start_scheduler_now():
        # A manual start supersedes the boot retry loop.
        _stop_startup_retry()
        return
    logger.error("Connection test failed. Scheduler will not start.")


def _startup_retry_loop() -> None:
    """Retry the startup Plex connection with capped exponential backoff."""
    delay = STARTUP_RETRY_INITIAL_DELAY
    attempt = 0
    _set_scheduler_boot_state("retrying")
    while not _startup_retry_stop.is_set():
        attempt += 1
        try:
            if _start_scheduler_now():
                if attempt > 1:
                    logger.info(
                        "Startup Plex connection succeeded on attempt %d; scheduler started.",
                        attempt,
                    )
                return
        except Exception as exc:  # noqa: BLE001 - keep retrying after unexpected errors
            logger.error("Startup scheduler attempt %d failed: %s", attempt, exc)
        logger.warning(
            "Startup Plex connection failed (attempt %d); retrying in %.0fs.",
            attempt,
            delay,
        )
        if _startup_retry_stop.wait(delay):
            break
        delay = min(delay * 2, STARTUP_RETRY_MAX_DELAY)
    if not _scheduler_is_running() and _scheduler_expected:
        # Shutdown or an explicit stop interrupted retries.
        if _scheduler_boot_state == "retrying":
            _set_scheduler_boot_state("stopped")


def _stop_startup_retry(*, wait: bool = True) -> None:
    """Signal the startup retry thread to exit and optionally join it."""
    global _startup_retry_thread
    _startup_retry_stop.set()
    thread = _startup_retry_thread
    if (
        wait
        and thread is not None
        and thread is not threading.current_thread()
        and thread.is_alive()
    ):
        thread.join(timeout=5)
    if thread is not None and not thread.is_alive():
        _startup_retry_thread = None


def _begin_startup_scheduler_retry() -> None:
    """Start a background retry loop so WSGI boot is not blocked on Plex."""
    global _startup_retry_thread, _scheduler_expected
    with _scheduler_lock:
        if _scheduler_is_running():
            _set_scheduler_boot_state("running")
            return
        if _startup_retry_thread is not None and _startup_retry_thread.is_alive():
            return
        _scheduler_expected = True
        _set_scheduler_boot_state("starting")
        _startup_retry_stop.clear()
        thread = Thread(
            target=_startup_retry_loop,
            name="plex-startup-retry",
            daemon=True,
        )
        _startup_retry_thread = thread
        thread.start()
    logger.info("Scheduler startup deferred until Plex is reachable.")


def stop_scheduler():
    """Stop and remove the sync job, leaving the scheduler clean."""
    global scheduler, _scheduler_expected
    _stop_startup_retry()
    stop_event.set()
    with _scheduler_lock:
        for job in scheduler.get_jobs():
            scheduler.remove_job(job.id)
        if scheduler.running and not scheduler.get_jobs():
            # Shut the scheduler down when no active jobs remain.
            scheduler.shutdown(wait=False)
            scheduler = BackgroundScheduler()
    _scheduler_expected = False
    _set_scheduler_boot_state("stopped")
    logger.info("Synchronization job(s) stopped")


def scheduler_health() -> Tuple[dict, int]:
    """Return a public health payload and HTTP status for ``/health``.

    The JSON body never includes tokens, usernames, or internal URLs.
    """
    running = _scheduler_is_running()
    retry_alive = (
        _startup_retry_thread is not None and _startup_retry_thread.is_alive()
    )
    state = _scheduler_boot_state
    if running:
        return {"status": "ok", "scheduler": "running"}, 200
    if state in ("starting", "retrying") or retry_alive:
        return {"status": "starting", "scheduler": "retrying"}, 200
    if _scheduler_expected:
        return {"status": "unhealthy", "scheduler": "stopped"}, 503
    scheduler_label = "stopped" if state == "stopped" else "idle"
    return {"status": "ok", "scheduler": scheduler_label}, 200


def _shutdown_runtime() -> None:
    """Stop retry loops and the scheduler when the process exits."""
    try:
        retry_alive = (
            _startup_retry_thread is not None and _startup_retry_thread.is_alive()
        )
        if retry_alive or _scheduler_is_running():
            stop_scheduler()
        else:
            _stop_startup_retry()
    except Exception:  # noqa: BLE001 - never raise from interpreter shutdown
        pass


atexit.register(_shutdown_runtime)


# --------------------------------------------------------------------------- #
# USER SELECTION FOR SYNC
# --------------------------------------------------------------------------- #

def load_selected_user():
    """Load selected user information from file."""
    try:
        if os.path.exists(SELECTED_USER_FILE):
            with open(SELECTED_USER_FILE, 'r') as f:
                return json.load(f)
    except (json.JSONDecodeError, FileNotFoundError):
        pass
    return None

def save_selected_user(user_data):
    """Save selected user information to file."""
    try:
        with open(SELECTED_USER_FILE, 'w') as f:
            json.dump(user_data, f, indent=2)
        return True
    except Exception as exc:
        logger.error("Failed to save selected user: %s", exc)
        return False

def get_selected_user_history(mindate: Optional[str] = None):
    """Get history for the currently selected user."""
    selected_user = load_selected_user()
    if not selected_user:
        logger.warning("No user selected for sync")
        return {}, {}

    account = get_plex_account()
    if not account:
        logger.error("No Plex account available")
        return {}, {}

    if mindate is None:
        mindate = load_last_plex_sync()
        if mindate is None and SAFE_MODE:
            logger.warning(
                "SAFE-MODE active: skipping full Plex history sync"
            )
            return {}, {}

    if selected_user["is_owner"]:
        logger.debug(
            "Getting history for owner since %s", mindate or "beginning"
        )
        return get_owner_plex_history(account, mindate=mindate)
    else:
        logger.debug(
            "Getting history for managed user %s since %s",
            selected_user["username"],
            mindate or "beginning",
        )
        return get_managed_user_plex_history(
            account, selected_user["id"], mindate=mindate
        )

# Cache for users to avoid repeated API calls
_cached_users = None
_cached_users_timestamp = None
CACHE_DURATION = 300  # 5 minutes

def reset_cache():
    """Reset all cached data to ensure fresh data on sync start"""
    global _cached_users, _cached_users_timestamp, plex, plex_account, _plex_connection_ok
    _cached_users = None
    _cached_users_timestamp = None
    
    # Reset Plex connection to force re-authentication with current credentials
    plex = None
    plex_account = None
    _plex_connection_ok = False
    
    # Reset sections cache from utils.py
    from utils import reset_sections_cache
    reset_sections_cache()
    
    # Reset movie and show GUID caches from plex_utils.py
    from plex_utils import reset_movie_guid_cache, reset_show_guid_cache
    reset_movie_guid_cache()
    reset_show_guid_cache()
    
    logger.debug("Cache reset - all cached data cleared (users, sections, movie GUIDs, show GUIDs, and Plex connection)")

def get_cached_users(account):
    """Get cached users list to avoid repeated API calls"""
    global _cached_users, _cached_users_timestamp
    current_time = time.time()
    
    if (_cached_users is None or 
        _cached_users_timestamp is None or 
        current_time - _cached_users_timestamp > CACHE_DURATION):
        _cached_users = account.users()
        _cached_users_timestamp = current_time
        logger.debug("Refreshed user cache with %d users", len(_cached_users))
    
    return _cached_users

def mark_as_watched_for_user(
    item_guid,
    item_type,
    user_data,
    *,
    title=None,
    year=None,
    show_title=None,
    code=None,
):
    """
    Mark an item as watched for the selected user.
    Uses scrobble for managed users, direct marking for owner.
    """
    start_time = time.time()
    try:
        plex_server = get_plex_server()
        account = get_plex_account()
        
        if not plex_server or not account:
            logger.error("Plex connection not available")
            return False
        
        # Find the item in Plex
        search_start = time.time()
        item = find_item_by_guid(plex_server, item_guid)
        search_duration = time.time() - search_start

        if not item:
            logger.debug(
                "Item not found by GUID in Plex: %s (type: %s) - search took %.2fs",
                item_guid,
                item_type,
                search_duration,
            )

            # Fallback search by title/year or show/code
            if item_type == "movie" and title:
                for section in plex_server.library.sections():
                    if section.type != "movie":
                        continue
                    try:
                        results = section.search(title=title)
                        for candidate in results:
                            if year is None or normalize_year(getattr(candidate, "year", None)) == normalize_year(year):
                                item = candidate
                                break
                        if item:
                            break
                    except Exception:
                        continue
            elif item_type == "episode" and show_title and code:
                try:
                    season_num, episode_num = map(int, code.upper().lstrip("S").split("E"))
                except ValueError:
                    season_num = episode_num = None
                show_obj = get_show_from_library(plex_server, show_title)
                if show_obj and season_num is not None and episode_num is not None:
                    try:
                        item = show_obj.episode(season=season_num, episode=episode_num)
                    except Exception:
                        item = None

            if not item:
                return False
        
        # Validate item type matches expectation
        actual_type = getattr(item, 'TYPE', 'unknown')
        if item_type == "movie" and actual_type != "movie":
            logger.warning(
                "Type mismatch: expected movie but found %s for %s. Skipping",
                actual_type,
                item.title,
            )
            return False
        elif item_type == "episode" and actual_type != "episode":
            logger.warning(
                "Type mismatch: expected episode but found %s for %s. Skipping",
                actual_type,
                item.title,
            )
            return False
            
        # Check if already watched
        if hasattr(item, 'isWatched') and item.isWatched:
            logger.debug("Item %s is already marked as watched, skipping", item.title)
            return True
            
        if user_data["is_owner"]:
            # For owner, mark directly
            mark_start = time.time()
            try:
                # Double-check that the item can be marked as watched
                if hasattr(item, 'markWatched'):
                    item.markWatched()
                    mark_duration = time.time() - mark_start
                    total_duration = time.time() - start_time
                    logger.debug("Marked %s as watched for owner: %s (search: %.2fs, mark: %.2fs, total: %.2fs)", 
                                item_type, item.title, search_duration, mark_duration, total_duration)
                    
                    # Verify the item is now marked as watched
                    try:
                        # Refresh item data to get latest status
                        item.reload()
                        if hasattr(item, 'isWatched') and item.isWatched:
                            logger.debug("Verified %s is now marked as watched: %s", item_type, item.title)
                        else:
                            logger.warning("Item may not have been properly marked as watched: %s", item.title)
                    except Exception as verify_exc:
                        logger.debug("Could not verify watched status: %s", verify_exc)
                    
                    return True
                else:
                    logger.error("Item %s does not support markWatched method", item.title)
                    return False
            except Exception as mark_exc:
                logger.error("Failed to mark %s as watched for owner: %s - %s", item_type, item.title, mark_exc)
                return False
        else:
            # For managed users, use scrobble method
            try:
                # Get the managed user object using cached users
                user_lookup_start = time.time()
                managed_user = None
                cached_users = get_cached_users(account)
                for user in cached_users:
                    if str(user.id) == str(user_data["id"]):
                        managed_user = user
                        break
                user_lookup_duration = time.time() - user_lookup_start
                
                if managed_user:
                    # Switch to the managed user's account for marking as watched
                    try:
                        user_account = account.switchHomeUser(managed_user.title)
                        if user_account:
                            # Connect to server with managed user account strictly via configured base URL
                            try:
                                from plexapi.server import PlexServer as _PlexServer
                                managed_baseurl = normalize_baseurl(os.environ.get("PLEX_BASEURL"))
                                managed_token = getattr(user_account, 'authToken', None)
                                if not managed_baseurl or not managed_token:
                                    raise RuntimeError("Missing PLEX_BASEURL or managed user token")
                                user_plex = _PlexServer(managed_baseurl, managed_token)
                            except Exception as connect_exc:
                                logger.error("Failed to connect to Plex as managed user strictly via PLEX_BASEURL: %s", connect_exc)
                                return False
                            
                            # Find the item from the managed user's perspective
                            user_item = find_item_by_guid(user_plex, item_guid)
                            if not user_item:
                                if item_type == "movie" and title:
                                    for section in user_plex.library.sections():
                                        if section.type != "movie":
                                            continue
                                        try:
                                            results = section.search(title=title)
                                            for candidate in results:
                                                if year is None or normalize_year(getattr(candidate, "year", None)) == normalize_year(year):
                                                    user_item = candidate
                                                    break
                                            if user_item:
                                                break
                                        except Exception:
                                            continue
                                elif item_type == "episode" and show_title and code:
                                    try:
                                        season_num, episode_num = map(int, code.upper().lstrip("S").split("E"))
                                    except ValueError:
                                        season_num = episode_num = None
                                    show_obj = get_show_from_library(user_plex, show_title)
                                    if show_obj and season_num is not None and episode_num is not None:
                                        try:
                                            user_item = show_obj.episode(season=season_num, episode=episode_num)
                                        except Exception:
                                            user_item = None

                            if user_item:
                                user_item.markWatched()
                                logger.info(
                                    "Marked %s as watched for managed user %s: %s",
                                    item_type,
                                    user_data["username"],
                                    item.title,
                                )
                                return True
                            else:
                                # Alternative: mark as watched from main server for this user
                                logger.warning(
                                    "Item not accessible from managed user perspective, marking via main server"
                                )
                                item.markWatched()
                                logger.info(
                                    "Marked %s as watched for managed user %s via main server: %s",
                                    item_type,
                                    user_data["username"],
                                    item.title,
                                )
                                return True
                        else:
                            logger.error("Could not switch to managed user: %s", user_data["username"])
                            return False
                    except Exception as switch_exc:
                        logger.error("Failed to switch to managed user %s: %s", user_data["username"], switch_exc)
                        # Fallback: try to mark as watched from main server
                        try:
                            item.markWatched()
                            logger.info("Fallback mark as watched successful for %s: %s", user_data["username"], item.title)
                            return True
                        except Exception as mark_exc:
                            logger.error("Fallback mark as watched also failed: %s", mark_exc)
                            return False
                else:
                    logger.error("Managed user not found: %s", user_data["username"])
                    return False
            except Exception as exc:
                logger.error("Failed to mark as watched for managed user %s: %s", 
                           user_data["username"], exc)
                # Fallback: try marking as watched from main server
                try:
                    item.markWatched()
                    logger.info("Fallback mark as watched successful for %s: %s", user_data["username"], item.title)
                    return True
                except Exception as mark_exc:
                    logger.error("Fallback mark as watched also failed: %s", mark_exc)
                    return False
                
    except Exception as exc:
        logger.error("Failed to mark as watched: %s", exc)
        return False


@app.route("/api/select_user", methods=["POST"])
@login_required
def select_user():
    """API endpoint to select a user for sync operations."""
    try:
        data = request.json
        user_id = data.get("user_id")
        username = data.get("username")
        role = data.get("role")
        is_owner = data.get("is_owner", False)
        
        if not user_id or not username:
            return jsonify({"success": False, "error": "Missing user data"})
        
        user_data = {
            "id": user_id,
            "username": username,
            "role": role,
            "is_owner": is_owner,
            "selected_at": datetime.now().isoformat()
        }
        
        if save_selected_user(user_data):
            logger.info("Selected user for sync: %s (%s)", username, role)
            message = f"Selected {username} for sync"
            return jsonify({"success": True, "message": message})
        else:
            return jsonify({"success": False, "error": "Failed to save user selection"})
            
    except Exception as exc:
        logger.error("Failed to select user: %s", exc)
        return jsonify({"success": False, "error": str(exc)})

@app.route("/api/get_selected_user")
@login_required
def get_selected_user_api():
    """API endpoint to get currently selected user."""
    selected_user = load_selected_user()
    if selected_user:
        return jsonify({"success": True, "user": selected_user})
    else:
        return jsonify({"success": False, "user": None})

# --------------------------------------------------------------------------- #
# SESSION CREDENTIALS MANAGEMENT
# --------------------------------------------------------------------------- #
def save_session_credentials(token=None, baseurl=None):
    """Save Plex token and base URL for scheduler access."""
    global session_plex_credentials
    session_plex_credentials['token'] = token
    session_plex_credentials['baseurl'] = normalize_baseurl(baseurl)
    logger.info("Session credentials saved for scheduler access")

def get_session_credentials():
    """Get Plex token and base URL from session storage."""
    global session_plex_credentials
    return (
        session_plex_credentials.get('token'),
        session_plex_credentials.get('baseurl')
    )

def clear_session_credentials():
    """Clear stored session credentials."""
    global session_plex_credentials
    session_plex_credentials = {'token': None, 'baseurl': None}
    logger.info("Session credentials cleared")


# --------------------------------------------------------------------------- #
# MAIN
# --------------------------------------------------------------------------- #
def _log_exposure_warnings() -> None:
    """Warn about weak configuration before the app is exposed publicly."""
    warnings = []
    if not os.environ.get("FLASK_SECRET_KEY"):
        warnings.append(
            "FLASK_SECRET_KEY is not set: a random key is generated per start, so "
            "every restart logs all users out and multiple workers can't share "
            "sessions. Set a persistent 64-char hex secret."
        )
    if not SECURE_COOKIES:
        warnings.append(
            "SIMKLARR_SECURE_COOKIES is off: enable it when serving over HTTPS "
            "so session/CSRF cookies get the Secure flag."
        )
    if TRUSTED_PROXY_COUNT == 0:
        warnings.append(
            "SIMKLARR_TRUSTED_PROXY_COUNT is 0: behind a reverse proxy set it to "
            "the number of proxies so login rate-limiting sees the real client IP."
        )
    if not ALLOWED_HOSTS:
        warnings.append(
            "SIMKLARR_ALLOWED_HOSTS is unset: set it to your domain to reject "
            "Host-header spoofing. Also ensure only the proxy can reach the app."
        )
    if not WEBHOOK_TOKEN:
        warnings.append(
            "SIMKLARR_WEBHOOK_TOKEN is unset: the /webhook endpoint is open. Set "
            "a token so only your Plex server can trigger live syncs."
        )
    creds = load_credentials()
    if creds.get("is_default"):
        warnings.append(
            "Default admin/admin credentials are still active: sign in and change "
            "the password before exposing the app."
        )
    if warnings:
        logger.warning("──── SECURITY: review before public exposure ────")
        for w in warnings:
            logger.warning("  • %s", w)
        logger.warning("─────────────────────────────────────────────────")
    else:
        logger.info("Security self-check passed for public exposure.")


def startup_init() -> None:
    """Run one-time startup initialization.

    Shared by the ``python app.py`` dev entrypoint and the production WSGI
    entrypoint (``wsgi.py`` served by waitress) so both perform the same
    volume/credential/token setup and security self-check.
    """
    global SAFE_MODE
    logger.info("Starting Simklarr application")
    ensure_directory(CONFIG_DIR)
    ensure_directory(STATE_DIR)
    verify_volume(CONFIG_DIR, "config")
    migrate_legacy_state()
    verify_volume(STATE_DIR, "state")
    state_data = load_state()
    ensure_default_credentials()
    load_simkl_tokens()
    load_plex_token()
    load_provider()
    load_settings()
    _log_exposure_warnings()
    if state_data.get("lastSync") is None and not SYNC_WATCHED:
        SAFE_MODE = True
        logger.warning(
            "No last sync timestamp and history sync disabled; entering SAFE-MODE"
        )
    # Auto-resume the periodic sync job on boot. Upstream only starts the
    # scheduler from the manual "Schedule Sync" button (session-scoped), so a
    # container restart/recreate silently drops the interval job. If a user
    # was already selected on a previous run, that's a signal sync was
    # deliberately enabled -- restore it without requiring a UI click.
    if not SAFE_MODE and load_selected_user():
        _begin_startup_scheduler_retry()


if __name__ == "__main__":
    startup_init()
    # Development entrypoint (Werkzeug). Production deployments should use the
    # waitress WSGI server via wsgi.py (see the Dockerfile).
    app.run(host="0.0.0.0", port=5030, use_reloader=False)
