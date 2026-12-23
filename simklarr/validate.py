"""Check a Simklarr setup. Read-only: it never syncs, writes, or refreshes a token."""

import json
import os
import time
from typing import List, Optional, Tuple

from plexapi.myplex import MyPlexAccount
from plexapi.server import PlexServer

import config_schema
import simkl_auth
from simkl_utils import USER_AGENT, simkl_request
from utils import env_get


def _check(checks: List[dict], path: str, level: str, message: str) -> None:
    checks.append({"path": path, "level": level, "message": message})


_MISSING = object()


def _read_json(path: str) -> Tuple[object, Optional[str]]:
    """Return (data, error). A missing file gives (_MISSING, None), a JSON null gives (None, None)."""
    if not os.path.exists(path):
        return _MISSING, None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f), None
    except (OSError, ValueError) as exc:
        return _MISSING, str(exc)


def _read_auth(config_dir: str) -> Tuple[dict, List[Tuple[str, str]]]:
    """Return auth.json as the app would use it, and the problems found, as (path, message)."""
    data, error = _read_json(os.path.join(config_dir, "auth.json"))
    if error:
        return {}, [("auth", f"auth.json is not valid JSON, the app ignores it: {error}")]
    if data is _MISSING:
        return {}, []
    if not isinstance(data, dict):
        return {}, [("auth", "auth.json must be a JSON object")]
    problems = []
    clean = dict(data)
    for section in ("plex", "simkl"):
        if section in clean and not isinstance(clean[section], dict):
            problems.append((f"auth.{section}", "must be an object"))
            del clean[section]
    return clean, problems


def _scrub(text: str, *secrets: Optional[str]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text


def _check_dirs(checks: List[dict], config_dir: str, state_dir: str) -> None:
    for path, directory in (("config_dir", config_dir), ("state_dir", state_dir)):
        if not os.path.isdir(directory):
            _check(checks, path, "error", f"{directory} does not exist")
        elif not os.path.ismount(directory):
            _check(checks, path, "error", f"{directory} must be a mounted volume, the app refuses to start without it")
        elif not os.access(directory, os.W_OK):
            _check(checks, path, "error", f"{directory} is not writable")
        else:
            _check(checks, path, "ok", directory)


def _check_selected_user(checks: List[dict], config_dir: str) -> None:
    user, _ = _read_json(os.path.join(config_dir, "selected_user.json"))
    if not user or user is _MISSING:
        _check(checks, "selected_user", "error", "no Plex user selected, a full sync stops without one. Pick one on the Users page")
        return
    if not isinstance(user, dict):
        _check(checks, "selected_user", "error", "selected_user.json must be a JSON object, pick the user again on the Users page")
        return
    required = ["username", "role", "is_owner"] + ([] if user.get("is_owner") is True else ["id"])
    missing = [key for key in required if key not in user]
    if missing:
        _check(checks, "selected_user", "error",
               f"missing {', '.join(missing)}, a sync would fail. Pick the user again on the Users page")
    else:
        _check(checks, "selected_user", "ok", "a Plex user is selected")


def _check_env(checks: List[dict]) -> None:
    _, problems = config_schema.coerce_env(os.environ, config_schema.load_schema("env"))
    for p in problems:
        level = "warning" if p.kind == "unknown_key" else "error"
        _check(checks, f"env.{p.path}", level, p.message)
    if not problems:
        _check(checks, "env", "ok", "environment variables are valid")


def _check_settings(checks: List[dict], config_dir: str) -> None:
    data, error = _read_json(os.path.join(config_dir, "settings.json"))
    if error:
        _check(checks, "settings", "error", f"settings.json is not valid JSON, the app ignores it: {error}")
        return
    if data is _MISSING:
        _check(checks, "settings", "ok", "no settings.json, defaults apply")
        return
    problems = config_schema.validate(data, config_schema.load_schema("settings"))
    for p in problems:
        level = "warning" if p.kind == "unknown_key" else "error"
        _check(checks, f"settings.{p.path}" if p.path else "settings", level, p.message)
    if not problems:
        _check(checks, "settings", "ok", "settings.json is valid")


def plex_credentials(config_dir: str) -> Tuple[Optional[str], Optional[str]]:
    """Return (token, base URL) the way the app picks them: saved login first, then env."""
    auth, _ = _read_auth(config_dir)
    saved = auth.get("plex") or {}
    token = saved.get("token") or os.environ.get("PLEX_TOKEN")
    baseurl = saved.get("baseurl") or os.environ.get("PLEX_BASEURL")
    return token or None, baseurl or None


def simkl_credentials(config_dir: str) -> Tuple[dict, Optional[str]]:
    """Return (stored Simkl tokens, client id). A V2 token carries its own client id."""
    auth, _ = _read_auth(config_dir)
    tokens = auth.get("simkl") or {}
    if tokens.get("auth_version") == 2 and tokens.get("client_id"):
        return tokens, tokens["client_id"]
    return tokens, os.environ.get("SIMKL_CLIENT_ID") or None


def _check_token_state(checks: List[dict], tokens: dict) -> None:
    if tokens.get("auth_version") != 2:
        _check(checks, "simkl.token", "ok", "V1 token, it does not expire")
        return
    expires_at = tokens.get("expires_at")
    if not expires_at:
        _check(checks, "simkl.token", "ok", "V2 token, no expiry recorded")
        return
    try:
        left = int(expires_at) - time.time()
    except (TypeError, ValueError):
        _check(checks, "simkl.expires_at", "error", "must be a Unix timestamp in seconds")
        return
    if left >= simkl_auth.REFRESH_MARGIN_SECONDS:
        _check(checks, "simkl.token", "ok", f"V2 token, expires in {left / 86400:.1f} days")
    elif not tokens.get("refresh_token"):
        level = "error" if left <= 0 else "warning"
        state = "expired" if left <= 0 else "about to expire"
        _check(checks, "simkl.token", level, f"V2 token {state} and there is no refresh token, connect Simkl again")
    elif not simkl_auth.v2_client_secret():
        _check(checks, "simkl.token", "error", "V2 token needs a refresh but SIMKL_V2_CLIENT_SECRET is not set")
    elif simkl_auth.v2_client_id() != tokens.get("client_id"):
        _check(checks, "simkl.token", "error",
               "V2 token needs a refresh but SIMKL_V2_CLIENT_ID is not the app that issued it, connect Simkl again")
    else:
        when = "has expired" if left <= 0 else f"expires in {left / 3600:.1f} hours"
        _check(checks, "simkl.token", "warning", f"V2 token {when}. The next sync refreshes it, this check does not")


def _check_plex_connection(checks: List[dict], baseurl: str, token: str) -> None:
    from app import _build_plex_session, normalize_baseurl

    try:
        PlexServer(normalize_baseurl(baseurl), token, session=_build_plex_session(baseurl)).account()
        _check(checks, "connectivity.plex", "ok", "connected to the Plex server")
    except Exception as exc:  # noqa: BLE001
        _check(checks, "connectivity.plex", "error", _scrub(f"cannot connect to Plex: {exc}", token))


def _check_plex_tv(checks: List[dict], token: str) -> None:
    """History and the watchlist need the plex.tv account. Without it the app logs a warning and skips them."""
    try:
        MyPlexAccount(token=token)
        _check(checks, "connectivity.plex_tv", "ok", "plex.tv account reachable")
    except Exception as exc:  # noqa: BLE001
        _check(checks, "connectivity.plex_tv", "error",
               _scrub(f"cannot reach plex.tv: {exc}. A sync would skip history and the watchlist", token))


def _check_simkl_connection(checks: List[dict], access_token: str, client_id: str) -> None:
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
        "simkl-api-key": client_id,
    }
    try:
        simkl_request("GET", "/sync/activities", headers)
        _check(checks, "connectivity.simkl", "ok", "connected to Simkl")
    except Exception as exc:  # noqa: BLE001
        status = getattr(getattr(exc, "response", None), "status_code", None)
        detail = f"Simkl answered {status}" if status else str(exc)
        _check(checks, "connectivity.simkl", "error", _scrub(f"cannot use Simkl: {detail}", access_token, client_id))


def run(offline: bool = False) -> dict:
    """Check the setup and return {"ok", "errors", "warnings", "checks"}."""
    config_dir = env_get("SIMKLARR_CONFIG_DIR", "/config")
    state_dir = env_get("SIMKLARR_STATE_DIR", "/state")
    checks: List[dict] = []

    _check_dirs(checks, config_dir, state_dir)
    _check_env(checks)
    _check_settings(checks, config_dir)

    provider, _ = _read_json(os.path.join(config_dir, "provider.json"))
    chosen = provider.get("provider") if isinstance(provider, dict) else None
    if chosen in ("simkl", "both"):
        _check(checks, "provider.provider", "ok", "Simkl is the selected provider")
    else:
        _check(checks, "provider.provider", "error", "no provider selected, nothing syncs. Choose Simkl on the Config page")

    _check_selected_user(checks, config_dir)

    _, auth_problems = _read_auth(config_dir)
    for path, message in auth_problems:
        _check(checks, path, "error", message)

    plex_token, plex_baseurl = plex_credentials(config_dir)
    for path, value, hint in (
        ("plex.token", plex_token, "set PLEX_TOKEN or sign in through the web UI"),
        ("plex.baseurl", plex_baseurl, "set PLEX_BASEURL or sign in through the web UI"),
    ):
        _check(checks, path, "ok" if value else "error", "set" if value else f"missing, {hint}")

    simkl_tokens, client_id = simkl_credentials(config_dir)
    access_token = simkl_tokens.get("access_token")
    _check(checks, "simkl.client_id", "ok" if client_id else "error",
           "set" if client_id else "missing, set SIMKL_CLIENT_ID (or SIMKL_V2_CLIENT_ID and connect Simkl in the web UI)")
    _check(checks, "simkl.access_token", "ok" if access_token else "error",
           "set" if access_token else "missing, connect Simkl in the web UI")
    if access_token:
        _check_token_state(checks, simkl_tokens)

    if not offline:
        if plex_token and plex_baseurl:
            _check_plex_connection(checks, plex_baseurl, plex_token)
            _check_plex_tv(checks, plex_token)
        if access_token and client_id:
            _check_simkl_connection(checks, access_token, client_id)

    errors = sum(c["level"] == "error" for c in checks)
    warnings = sum(c["level"] == "warning" for c in checks)
    return {"ok": errors == 0, "errors": errors, "warnings": warnings, "checks": checks}


def format_text(report: dict) -> str:
    lines = [f"[{c['level']}] {c['path']}: {c['message']}" for c in report["checks"]]
    lines.append(f"{report['errors']} errors, {report['warnings']} warnings")
    return "\n".join(lines)
