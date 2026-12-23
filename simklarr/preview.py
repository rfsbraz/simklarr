"""Preview what one sync would do. Read-only.

It reads Plex and Simkl and reports the changes a full sync would make, with a
reason for each. History uses the same diff as the sync
(utils.episodes_missing_from). The ratings and watchlist syncs run their own
code with every write intercepted: Simkl writes (anything but GET) are recorded
instead of sent, and Plex watchlist writes go to a recorder. Nothing is saved
locally and no token is refreshed.
"""

import contextlib
import os
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Dict, Iterator, List, Optional

import simkl_utils
from plex_utils import _is_watched
from simklarr.validate import _scrub, plex_credentials, simkl_credentials
from utils import best_guid, env_get, episodes_missing_from, find_item_by_guid, get_show_from_library, valid_guid

DIRECTIONS_FROM_PLEX = ("both", "plex_to_service")
DIRECTIONS_TO_PLEX = ("both", "service_to_plex")


# --- write interception -------------------------------------------------------


@contextlib.contextmanager
def _simkl_writes_recorded() -> Iterator[List[dict]]:
    """Let Simkl reads through and record every other request instead of sending it."""
    original = simkl_utils.simkl_request
    recorded: List[dict] = []

    def guarded(method, endpoint, headers, **kwargs):
        if method.upper() == "GET":
            return original(method, endpoint, headers, **kwargs)
        recorded.append({"method": method.upper(), "endpoint": endpoint, "payload": kwargs.get("json")})
        return SimpleNamespace(content=b"", status_code=200, json=lambda: {})

    simkl_utils.simkl_request = guarded
    try:
        yield recorded
    finally:
        simkl_utils.simkl_request = original


class _RecordingAccount:
    """Reads go to the real Plex account. Watchlist writes are recorded."""

    def __init__(self, real, recorded: List[tuple]):
        self._real, self._recorded = real, recorded
        self.read_error: Optional[Exception] = None

    def watchlist(self, *args, **kwargs):
        """The sync code swallows a failed read and carries on with an empty list. Remember it."""
        try:
            return self._real.watchlist(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            self.read_error = exc
            raise

    def addToWatchlist(self, items):
        self._recorded.append(("add", items))

    def removeFromWatchlist(self, items):
        self._recorded.append(("remove", items))

    def __getattr__(self, name):
        return getattr(self._real, name)


class _RecordingPlex:
    def __init__(self, real, recorded: List[tuple]):
        self._real, self._recorded = real, recorded
        self.account: Optional[_RecordingAccount] = None

    def myPlexAccount(self):
        if self.account is None:
            self.account = _RecordingAccount(self._real.myPlexAccount(), self._recorded)
        return self.account

    def __getattr__(self, name):
        return getattr(self._real, name)


# --- helpers ----------------------------------------------------------------------


def _ident(key) -> str:
    return key if isinstance(key, str) else "|".join(map(str, key))


def _section(enabled: bool, direction: str, **sides) -> dict:
    return {"enabled": enabled, "direction": direction, **sides}


def _side(skipped: Optional[str] = None, **lists) -> dict:
    return {**lists, "skipped": skipped}


def _guid_from_ids(ids: dict) -> Optional[str]:
    for key in ("imdb", "tmdb", "tvdb"):
        if ids.get(key):
            return f"{key}://{ids[key]}"
    return None


def _tokens(kind: str, ids: dict) -> set:
    return {f"{kind}:{k}:{ids[k]}" for k in ("imdb", "tmdb", "tvdb", "anidb") if ids.get(k)}


# --- sections -------------------------------------------------------------------------


def _history(app, plex, headers, plex_user_is_owner: bool, last_sync) -> dict:
    direction = app.HISTORY_SYNC_DIRECTION
    simkl_movies, simkl_episodes = simkl_utils.get_simkl_history(
        headers, date_from=simkl_utils.simkl_history_since(last_sync)
    )
    plex_movies, plex_episodes = app.get_selected_user_history(mindate=last_sync)
    plex_eps = {k: (v["show"], v["code"]) for k, v in plex_episodes.items()}
    simkl_eps = {k: (v[0], v[1]) for k, v in simkl_episodes.items()}

    to_simkl = _side(movies=[], episodes=[])
    if not app.SYNC_WATCHED:
        to_simkl["skipped"] = "history sync is off"
    elif direction not in DIRECTIONS_FROM_PLEX:
        to_simkl["skipped"] = f"history direction is {direction}"
    else:
        for key in sorted(set(plex_movies) - set(simkl_movies), key=str):
            m = plex_movies[key]
            to_simkl["movies"].append({
                "title": m.get("title"), "year": m.get("year"), "id": key,
                "watched_at": m.get("watched_at"), "reason": "watched on Plex, not in Simkl history",
            })
        for key in sorted(episodes_missing_from(plex_eps, simkl_eps), key=str):
            e = plex_episodes[key]
            to_simkl["episodes"].append({
                "show": e["show"], "code": e["code"], "id": _ident(key),
                "watched_at": e.get("watched_at"), "reason": "watched on Plex, not in Simkl history",
            })

    to_plex = _side(movies=[], episodes=[], skipped_not_in_library=0, skipped_already_watched=0)
    if direction not in DIRECTIONS_TO_PLEX:
        to_plex["skipped"] = f"history direction is {direction}"
    elif not plex_user_is_owner:
        to_plex["skipped"] = "managed user, Simkl history is only written to the owner account"
    elif not app._plex_connection_ok:
        to_plex["skipped"] = "the Plex connection was not verified"
    elif last_sync is None and not plex_movies and not plex_episodes and (simkl_movies or simkl_episodes):
        to_plex["skipped"] = (
            f"Plex returned 0 items while Simkl has {len(simkl_movies) + len(simkl_episodes)}, "
            "a sync skips this as a likely Plex connection problem"
        )
    else:
        for key in sorted(set(simkl_movies) - set(plex_movies), key=str):
            title, year, watched_at = simkl_movies[key]
            item = find_item_by_guid(plex, key) if valid_guid(key) else None
            if item is None or getattr(item, "type", "movie") != "movie":
                to_plex["skipped_not_in_library"] += 1
            elif _is_watched(item):
                to_plex["skipped_already_watched"] += 1
            else:
                to_plex["movies"].append({
                    "title": title, "year": year, "id": key, "watched_at": watched_at,
                    "reason": "in Simkl history, in your Plex library, not watched on Plex",
                })
        for key in sorted(episodes_missing_from(simkl_eps, plex_eps), key=str):
            show, code, watched_at = simkl_episodes[key]
            if isinstance(key, tuple):
                in_library = find_item_by_guid(plex, key[0]) is not None
            else:
                in_library = get_show_from_library(plex, show) is not None
            if not in_library:
                to_plex["skipped_not_in_library"] += 1
                continue
            to_plex["episodes"].append({
                "show": show, "code": code, "id": _ident(key), "watched_at": watched_at,
                "reason": "in Simkl history, show is in your Plex library, not watched on Plex",
            })
    return _section(bool(app.SYNC_WATCHED) or direction in DIRECTIONS_TO_PLEX, direction,
                    plex_to_simkl=to_simkl, simkl_to_plex=to_plex)


def _read_simkl_ratings(headers) -> List[dict]:
    """Read Simkl ratings, raising on failure (fetch_simkl_ratings logs it and returns nothing)."""
    resp = simkl_utils.simkl_request("GET", "/sync/ratings", headers)
    data = resp.json() if resp.content else {}
    return [
        {"type": kind, "ids": entry.get("ids", {}), "rating": entry.get("rating")}
        for kind, bucket in (("movie", "movies"), ("show", "shows"))
        for entry in data.get(bucket, [])
    ]


def _ratings(app, plex, headers, plex_user_is_owner: bool) -> dict:
    direction = app.RATINGS_SYNC_DIRECTION
    enabled = bool(app.SYNC_RATINGS)
    to_simkl = _side(items=[], unchanged=0)
    to_plex = _side(items=[], unchanged=0)
    if not enabled:
        reason = "ratings sync is off"
        return _section(False, direction, plex_to_simkl=_side(reason, items=[], unchanged=0),
                        simkl_to_plex=_side(reason, items=[], unchanged=0))

    simkl_ratings = _read_simkl_ratings(headers)
    exported: List[tuple] = []

    if direction not in DIRECTIONS_FROM_PLEX:
        to_simkl["skipped"] = f"ratings direction is {direction}"
    else:
        with _simkl_writes_recorded() as writes:
            simkl_utils.sync_simkl_ratings(plex, headers)
        for write in writes:
            if write["endpoint"] != "/sync/ratings":
                continue
            for kind, entries in (("movie", write["payload"].get("movies", [])), ("show", write["payload"].get("shows", []))):
                for entry in entries:
                    mine = _tokens(kind, entry.get("ids") or {})
                    exported.append((kind, mine, entry["rating"]))
                    theirs = next((r["rating"] for r in simkl_ratings
                                   if r["type"] == kind and mine & _tokens(kind, r.get("ids") or {})), None)
                    if theirs is not None and int(theirs) == entry["rating"]:
                        to_simkl["unchanged"] += 1
                        continue
                    why = (f"rated {entry['rating']} on Plex, not rated on Simkl" if theirs is None
                           else f"rated {entry['rating']} on Plex, {theirs} on Simkl")
                    to_simkl["items"].append({
                        "title": entry.get("title"), "year": entry.get("year"), "type": kind,
                        "rating": entry["rating"], "simkl_rating": theirs, "reason": why,
                    })

    if direction not in DIRECTIONS_TO_PLEX:
        to_plex["skipped"] = f"ratings direction is {direction}"
    elif not plex_user_is_owner:
        to_plex["skipped"] = "managed user, Simkl ratings are only written to the owner account"
    else:
        # A real sync exports first, so Simkl already holds the Plex ratings when it imports.
        for rating in simkl_ratings:
            for kind, mine, value in exported:
                if rating["type"] == kind and mine & _tokens(kind, rating.get("ids") or {}):
                    rating["rating"] = value
        for rating in simkl_ratings:
            if rating.get("rating") is None:
                continue
            guid = _guid_from_ids(rating.get("ids") or {})
            item = simkl_utils.find_item_by_guid(plex, guid) if guid else None
            if item is None:
                continue
            current = getattr(item, "userRating", None)
            if current is not None and float(current) == float(rating["rating"]):
                to_plex["unchanged"] += 1
                continue
            why = (f"rated {rating['rating']} on Simkl, not rated on Plex" if current is None
                   else f"rated {rating['rating']} on Simkl, {current:g} on Plex")
            to_plex["items"].append({
                "title": getattr(item, "title", None), "type": rating["type"], "id": guid,
                "rating": rating["rating"], "plex_rating": current, "reason": why,
            })
    return _section(True, direction, plex_to_simkl=to_simkl, simkl_to_plex=to_plex)


def _watchlist(app, plex, headers) -> dict:
    direction = app.WATCHLISTS_SYNC_DIRECTION
    to_simkl = _side(items=[])
    to_plex = _side(items=[])
    if not app.SYNC_WATCHLISTS:
        reason = "watchlist sync is off"
        return _section(False, direction, plex_to_simkl=_side(reason, items=[]), simkl_to_plex=_side(reason, items=[]))

    plex_writes: List[tuple] = []
    recording_plex = _RecordingPlex(plex, plex_writes)
    with _simkl_writes_recorded() as simkl_writes:
        simkl_utils.sync_watchlist_plex_simkl(recording_plex, headers, direction=direction)
    if recording_plex.account is not None and recording_plex.account.read_error is not None:
        raise RuntimeError(f"could not read the Plex watchlist: {recording_plex.account.read_error}")
    for write in simkl_writes:
        if write["endpoint"] != "/sync/add-to-list":
            continue
        for kind in ("movies", "shows"):
            for entry in write["payload"].get(kind, []):
                to_simkl["items"].append({
                    "title": entry.get("title"), "year": entry.get("year"), "ids": entry.get("ids"),
                    "type": "movie" if kind == "movies" else "show",
                    "reason": "on the Plex watchlist, not tracked on Simkl",
                })
    for action, items in plex_writes:
        if action != "add":
            continue
        for item in items:
            to_plex["items"].append({
                "title": getattr(item, "title", None), "year": getattr(item, "year", None),
                "id": best_guid(item), "type": getattr(item, "type", None),
                "reason": "on Simkl plan-to-watch, not on the Plex watchlist",
            })
    if direction not in DIRECTIONS_FROM_PLEX:
        to_simkl["skipped"] = f"watchlist direction is {direction}"
    if direction not in DIRECTIONS_TO_PLEX:
        to_plex["skipped"] = f"watchlist direction is {direction}"
    return _section(True, direction, plex_to_simkl=to_simkl, simkl_to_plex=to_plex)


# --- entry point ------------------------------------------------------------------------


def _count(section: dict, side: str) -> int:
    return sum(len(v) for k, v in section[side].items() if isinstance(v, list))


def run() -> dict:
    """Return the preview report. It never raises for a bad setup, see "blocked" and "errors"."""
    report: Dict[str, object] = {
        "dry_run": True,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "blocked": None,
        "errors": [],
        "history": None,
        "ratings": None,
        "watchlist": None,
        "not_previewed": [],
        "summary": {},
        "notes": [
            "Simkl ratings are skipped by a real sync when Simkl reports no rating change since the last sync. This preview always lists them.",
            "Simkl history counts for Plex only when the title is in your Plex library and not watched. Episode watched state is not checked.",
            "Each service is read once. A real sync runs history first, which can change what the watchlist step sees.",
            "Plex history reads that fail inside the app are logged, not raised, so an incomplete read can look like an empty one.",
        ],
    }

    def blocked(reason: str) -> dict:
        report["blocked"] = reason
        return report

    import app

    config_dir = env_get("SIMKLARR_CONFIG_DIR", "/config")
    app.load_provider()
    app.load_settings()
    if app.SYNC_PROVIDER != "simkl":
        return blocked("no provider selected, nothing syncs. Choose Simkl on the Config page")
    plex_token, plex_baseurl = plex_credentials(config_dir)
    tokens, client_id = simkl_credentials(config_dir)
    access_token = tokens.get("access_token")
    if not (plex_token and plex_baseurl and access_token and client_id):
        return blocked("Plex or Simkl credentials are missing, run --validate for details")
    user = app.load_selected_user()
    if not user:
        return blocked("no Plex user selected, a full sync stops without one")

    secrets = (plex_token, access_token, client_id)
    app.reset_cache()
    app.save_session_credentials(plex_token, plex_baseurl)
    plex = app.get_plex_server()
    if plex is None:
        return blocked("cannot connect to Plex, run --validate for details")
    if app.get_plex_account() is None:
        report["errors"].append({
            "section": "plex",
            "message": "could not get the Plex account from plex.tv, so history and the watchlist cannot be previewed",
        })
        return report
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {access_token}",
        "simkl-api-key": client_id,
    }
    last_sync = app.load_last_plex_sync()
    app.SAFE_MODE = last_sync is None and not app.SYNC_WATCHED
    is_owner = bool(user.get("is_owner", False))

    for name, build in (
        ("history", lambda: _history(app, plex, headers, is_owner, last_sync)),
        ("ratings", lambda: _ratings(app, plex, headers, is_owner)),
        ("watchlist", lambda: _watchlist(app, plex, headers)),
    ):
        try:
            report[name] = build()
        except Exception as exc:  # noqa: BLE001
            report["errors"].append({"section": name, "message": _scrub(f"{type(exc).__name__}: {exc}", *secrets)})

    report["not_previewed"] = [
        name for name, on in (
            ("collection", app.SYNC_COLLECTION), ("playback", app.SYNC_PLAYBACK),
            ("recommendations", app.SYNC_RECOMMENDATIONS),
        ) if on
    ]
    for name in ("history", "ratings", "watchlist"):
        section = report[name]
        if section:
            report["summary"][name] = {side: _count(section, side) for side in ("plex_to_simkl", "simkl_to_plex")}
    return report


def format_summary(report: dict) -> str:
    if report["blocked"]:
        return f"blocked: {report['blocked']}"
    lines = []
    for name in ("history", "ratings", "watchlist"):
        section = report[name]
        if not section:
            continue
        for side, label in (("plex_to_simkl", "Plex -> Simkl"), ("simkl_to_plex", "Simkl -> Plex")):
            data = section[side]
            note = f" (skipped: {data['skipped']})" if data["skipped"] else ""
            for key in ("skipped_not_in_library", "skipped_already_watched"):
                if data.get(key):
                    note += f" ({data[key]} {key[len('skipped_'):].replace('_', ' ')})"
            lines.append(f"{name} {label}: {report['summary'][name][side]}{note}")
            for key, items in data.items():
                if isinstance(items, list):
                    for item in items:
                        title = item.get("title") or item.get("show")
                        lines.append(f"  {title} {item.get('code', '')}".rstrip() + f": {item['reason']}")
    for err in report["errors"]:
        lines.append(f"error in {err['section']}: {err['message']}")
    if report["not_previewed"]:
        lines.append("not previewed: " + ", ".join(report["not_previewed"]))
    return "\n".join(lines)
