import hashlib
import json
import logging
import os
import time
from datetime import datetime
from typing import Dict, List, Optional, Tuple, Union

import requests
from plexapi.exceptions import BadRequest

from utils import (
    env_get,
    guid_to_ids,
    normalize_year,
    simkl_episode_key,
    to_iso_z,
    find_item_by_guid,
    refresh_guid_index,
    best_guid,
    _parse_guid_value,
    safe_timestamp_compare,
    ids_to_guid,
    match_guids_to_plex,
    sync_items_to_collection,
    is_confident_title_match,
)

logger = logging.getLogger(__name__)

APP_NAME = "Simklarr"
APP_VERSION = "v0.6.1"  # x-release-please-version
USER_AGENT = f"{APP_NAME} / {APP_VERSION}"
CONFIG_DIR = env_get("SIMKLARR_CONFIG_DIR", "/config")
STATE_DIR = env_get("SIMKLARR_STATE_DIR", "/state")
AUTH_FILE = os.path.join(CONFIG_DIR, "auth.json")
# Snapshot of the last ``/sync/activities`` payload seen during a sync, used to
# skip Simkl -> Plex pulls when a category has not changed.
ACTIVITIES_FILE = os.path.join(STATE_DIR, "simkl_activities.json")
WATCHLIST_SNAPSHOT_FILE = os.path.join(STATE_DIR, "simkl_watchlist_snapshot.json")
# Removal sync pauses when one run would remove more than this many titles, or
# more than this share of the saved titles (only checked from three removals).
MAX_REMOVALS_PER_RUN = 10
MAX_REMOVAL_SHARE = 0.25
MIN_REMOVALS_FOR_SHARE_CHECK = 3
# Which side wins when the Plex and Simkl ratings for a title differ.
RATINGS_WINNER_SIMKL = "simkl"
RATINGS_WINNER_PLEX = "plex"
RATINGS_WINNERS = (RATINGS_WINNER_SIMKL, RATINGS_WINNER_PLEX)
# Written after a full Simkl -> Plex ratings import. 0.6.0 saved the rated_at
# snapshot on every run even though it parsed no ratings, so the snapshot alone
# cannot tell whether the import ever worked. Bump the version to import again.
RATINGS_IMPORT_FILE = os.path.join(STATE_DIR, "simkl_ratings_import.json")
RATINGS_IMPORT_VERSION = 1
# Simkl caps one /sync/ratings call at 20,000 items (400 max_items), so ratings are
# fetched per type, and only for rated items (scores 1 to 10).
RATING_SCORES = ",".join(str(n) for n in range(1, 11))
SIMKL_LIST_STATUSES = {"plantowatch", "watching", "completed", "hold", "dropped"}


def load_auth() -> dict:
    if os.path.exists(AUTH_FILE):
        try:
            with open(AUTH_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to load auth file: %s", exc)
    return {}


def save_auth(data: dict) -> None:
    try:
        os.makedirs(os.path.dirname(AUTH_FILE), exist_ok=True)
        with open(AUTH_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to save auth file: %s", exc)


def load_simkl_tokens() -> bool:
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
) -> None:
    auth = load_auth()
    auth["simkl"] = {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_at": int(time.time()) + int(expires_in) if expires_in else None,
    }
    save_auth(auth)
    logger.info("Saved Simkl token to %s", AUTH_FILE)




def exchange_code_for_simkl_tokens(code: str, redirect_uri: str) -> Optional[dict]:
    client_id = os.environ.get("SIMKL_CLIENT_ID")
    client_secret = os.environ.get("SIMKL_CLIENT_SECRET")
    if not all([code, client_id, client_secret]):
        logger.error("Missing code or Simkl client credentials.")
        return None

    payload = {
        "code": code,
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }
    try:
        resp = requests.post("https://api.simkl.com/oauth/token", json=payload, timeout=30)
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


def simkl_request(method: str, endpoint: str, headers: dict, *, retries: int = 2, timeout: int = 30, **kwargs) -> requests.Response:
    url = f"https://api.simkl.com{endpoint}"

    headers.setdefault("User-Agent", USER_AGENT)

    if "timeout" in kwargs:
        timeout = kwargs.pop("timeout")
    attempt = 0
    while True:
        try:
            resp = requests.request(method, url, headers=headers, timeout=timeout, **kwargs)
            resp.raise_for_status()
            return resp
        except requests.exceptions.ReadTimeout as exc:
            if attempt >= retries:
                logger.error("Simkl ReadTimeout after %d attempts (%d s).", attempt + 1, timeout)
                raise
            attempt += 1
            timeout *= 2
            logger.warning(
                "Simkl request %s %s timed out (%s). Retrying (%d/%d) with timeout=%ds…",
                method.upper(), endpoint, exc, attempt, retries, timeout,
            )
        except requests.exceptions.RequestException:
            raise


def simkl_search_ids(headers: dict, title: str, *, is_movie: bool = True, year: Optional[int] = None) -> Dict[str, Union[str, int]]:
    """Search Simkl by title and return ids for the first confident match.

    Only reached when a direct GUID lookup already failed, so title (plus
    year, for movies) is all we have. Fetch a few candidates and take the
    first that passes is_confident_title_match(); return {} (caller skips
    the item) if none do, rather than trusting whatever Simkl ranked first.
    """
    endpoint = "/search/movies" if is_movie else "/search/shows"
    params = {"q": title, "limit": 5}
    if year and is_movie:
        params["year"] = year
    try:
        resp = simkl_request("GET", endpoint, headers, params=params)
        data = resp.json()
    except Exception as exc:
        logger.debug("Simkl search failed for '%s': %s", title, exc)
        return {}
    if not isinstance(data, list) or not data:
        return {}
    for candidate in data:
        if not is_confident_title_match(
            title,
            candidate.get("title"),
            query_year=year,
            candidate_year=candidate.get("year"),
        ):
            continue
        ids = candidate.get("ids", {}) or {}
        for k, v in list(ids.items()):
            try:
                ids[k] = int(v) if str(v).isdigit() else v
            except Exception:
                pass
        return ids
    logger.warning(
        "Simkl search for '%s'%s returned no confident match among %d candidate(s) - skipping",
        title,
        f" ({year})" if year else "",
        len(data),
    )
    return {}


def add_items_to_simkl_list(
    headers: dict,
    *,
    movies: Optional[List[dict]] = None,
    shows: Optional[List[dict]] = None,
    target_list: str = "plantowatch",
) -> dict:
    """Add movies/shows to a Simkl list via ``/sync/add-to-list``.

    Args:
        headers: Auth headers for Simkl.
        movies: Optional list of movie objects (title/year/ids).
        shows: Optional list of show objects (title/year/ids).
        target_list: One of ``SIMKL_LIST_STATUSES``.
    """
    if target_list not in SIMKL_LIST_STATUSES:
        raise ValueError(f"Invalid target list: {target_list}")

    payload: Dict[str, list] = {}

    if movies:
        payload["movies"] = []
        for m in movies:
            item = dict(m)
            item["to"] = target_list
            payload["movies"].append(item)

    if shows:
        payload["shows"] = []
        for s in shows:
            item = dict(s)
            item["to"] = target_list
            payload["shows"].append(item)

    if not payload:
        return {}

    resp = simkl_request("POST", "/sync/add-to-list", headers, json=payload)
    if not resp.content:
        return {}
    return resp.json()


def remove_items_from_simkl_list(
    headers: dict,
    *,
    movies: Optional[List[dict]] = None,
    shows: Optional[List[dict]] = None,
) -> dict:
    """Take plan-to-watch titles off Simkl with ``/sync/history/remove``.

    Simkl documents this call only as undoing watched marks, and has no
    documented call that removes a plan-to-watch title. It is used here on the
    assumption that, sent with ids only, it also drops the list entry. Callers
    must only pass titles they just read as plan-to-watch with no watch
    activity or rating, because the same call deletes watch history.
    """
    payload: Dict[str, list] = {}
    for key, items in (("movies", movies), ("shows", shows)):
        entries = [{"ids": i["ids"]} for i in items or [] if i.get("ids")]
        if entries:
            payload[key] = entries
    if not payload:
        return {}
    resp = simkl_request("POST", "/sync/history/remove", headers, json=payload)
    if not resp.content:
        return {}
    return resp.json()


def get_simkl_watchlist(headers: dict, media_type: str = "all") -> dict:
    """Fetch Simkl watchlist/all-items data.

    ``media_type`` can be ``all``, ``movies`` or ``shows``.
    """
    media_type = media_type.lower()
    if media_type == "all":
        endpoint = "/sync/all-items"
    elif media_type in {"movies", "shows", "anime"}:
        endpoint = f"/sync/all-items/{media_type}/"
    else:
        raise ValueError(f"Invalid media_type: {media_type}")

    params = {"extended": "full", "episode_watched_at": "yes"}
    resp = simkl_request("GET", endpoint, headers, params=params)
    if not resp.content:
        return {}
    data = resp.json()
    if isinstance(data, dict):
        return data
    if isinstance(data, list):
        return {media_type: data}
    return {}


def _simkl_collection_identity(media_type: str, item: dict) -> set:
    """Return stable identity tokens for a Plex or Simkl media item."""
    tokens = set()
    ids = item.get("ids", {}) or {}
    for key, value in ids.items():
        if value not in (None, ""):
            normalized_key = "simkl" if key == "simkl_id" else key
            tokens.add((media_type, "id", normalized_key, str(value)))

    title = " ".join(str(item.get("title") or "").casefold().split())
    if title:
        tokens.add(
            (media_type, "title", title, normalize_year(item.get("year")))
        )
    return tokens


def _simkl_tracked_collection_identities(data: dict) -> set:
    """Index every title already tracked by Simkl, regardless of status."""
    identities = set()
    for bucket, media_type, object_keys in (
        ("movies", "movie", ("movie",)),
        ("shows", "show", ("show",)),
        ("anime", "show", ("show", "anime")),
    ):
        for entry in data.get(bucket, []) or []:
            media = {}
            for object_key in object_keys:
                media = entry.get(object_key, {}) or {}
                if media:
                    break
            if not media and isinstance(entry, dict):
                media = entry
            identities.update(_simkl_collection_identity(media_type, media))
    return identities


def _simkl_not_found_count(response: dict) -> int:
    """Count unresolved titles in an add-to-list response."""
    not_found = response.get("not_found", {}) if isinstance(response, dict) else {}
    if not isinstance(not_found, dict):
        return 0
    count = 0
    for value in not_found.values():
        if isinstance(value, list):
            count += len(value)
        elif isinstance(value, int):
            count += value
    return count


def sync_plex_collection_to_simkl(
    plex, headers: dict, *, batch_size: int = 500
) -> int:
    """Add missing Plex library titles to Simkl's Plan to Watch list.

    Simkl's public API does not expose named Custom Lists or an ownership-style
    collection. Its supported equivalent for an unwatched library import is
    ``plantowatch``. Existing Simkl titles are skipped regardless of their
    current status so this sync never moves completed, watching, held, or
    dropped items back to Plan to Watch.

    Returns the number of titles accepted by Simkl.
    """
    tracked_identities = _simkl_tracked_collection_identities(
        get_simkl_watchlist(headers)
    )
    queued_identities = set(tracked_identities)
    queued = []

    for section in plex.library.sections():
        if section.type not in ("movie", "show"):
            continue
        for item in section.all():
            media_type = "movie" if section.type == "movie" else "show"
            payload_item: Dict[str, Union[str, int, dict]] = {
                "title": getattr(item, "title", "")
            }
            year = normalize_year(getattr(item, "year", None))
            if year is not None:
                payload_item["year"] = year
            guid = best_guid(item)
            ids = guid_to_ids(guid) if guid else {}
            if ids:
                payload_item["ids"] = ids

            identities = _simkl_collection_identity(media_type, payload_item)
            if identities & queued_identities:
                continue
            queued.append((media_type, payload_item))
            queued_identities.update(identities)

    accepted = 0
    for start in range(0, len(queued), batch_size):
        batch = queued[start:start + batch_size]
        movies = [item for media_type, item in batch if media_type == "movie"]
        shows = [item for media_type, item in batch if media_type == "show"]
        response = add_items_to_simkl_list(
            headers,
            movies=movies or None,
            shows=shows or None,
            target_list="plantowatch",
        )
        accepted += max(0, len(batch) - _simkl_not_found_count(response))

    if queued:
        logger.info(
            "Plex collection -> Simkl Plan to Watch: added %d of %d missing title(s)",
            accepted,
            len(queued),
        )
    else:
        logger.info("Plex collection -> Simkl: no missing titles")
    return accepted


def sync_plex_watchlist_to_simkl(plex, headers: dict, target_list: str = "plantowatch") -> int:
    """Mirror Plex watchlist items into a Simkl list.

    Supports both ``PlexServer`` (via ``myPlexAccount().watchlist()``)
    and mocked objects exposing ``watchlist()`` directly.
    """
    try:
        watch_items = plex.watchlist()
    except Exception:
        account = plex.myPlexAccount()
        watch_items = account.watchlist()

    if not watch_items:
        return 0

    movies: List[dict] = []
    shows: List[dict] = []

    for item in watch_items:
        guid = best_guid(item)
        ids = guid_to_ids(guid) if guid else {}
        payload_item: Dict[str, Union[str, int, dict]] = {"title": item.title}
        year = normalize_year(getattr(item, "year", None))
        if year is not None:
            payload_item["year"] = year
        if ids:
            payload_item["ids"] = ids

        if getattr(item, "type", "") == "movie":
            movies.append(payload_item)
        elif getattr(item, "type", "") in {"show", "season", "episode"}:
            # Simkl list endpoint accepts shows.
            shows.append(payload_item)

    add_items_to_simkl_list(
        headers,
        movies=movies if movies else None,
        shows=shows if shows else None,
        target_list=target_list,
    )
    return len(movies) + len(shows)


def _plex_watchlist_items(plex):
    """Return the Plex Discover watchlist items (server or account object)."""
    try:
        return plex.watchlist() or []
    except Exception:
        try:
            account = plex.myPlexAccount()
            return account.watchlist() or []
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to read Plex Discover watchlist: %s", exc)
            return []


def _id_tokens(ids: dict, media_type: str) -> set:
    """Return typed tokens such as movie:tmdb://1 for a Simkl ids dict.

    TMDB and TVDB number movies and shows separately, so the media type is
    part of the token.
    """
    return {
        f"{media_type}:{key}://{ids[key]}"
        for key in ("imdb", "tmdb", "tvdb", "anidb")
        if ids.get(key)
    }


def _plex_id_tokens(item) -> set:
    """Return typed tokens for every GUID of a Plex item, not just the preferred one."""
    media_type = "movie" if getattr(item, "type", "") == "movie" else "show"
    tokens = set()
    for g in getattr(item, "guids", []) or []:
        val = _parse_guid_value(g.id)
        if val and val.split("://", 1)[1]:
            tokens.add(f"{media_type}:{val}")
    return tokens


def _watchlist_snapshot_key(plex, headers: dict) -> Optional[str]:
    """Name the Plex account and Simkl user a snapshot belongs to.

    Uses the Plex account uuid and the Simkl account id. If Simkl does not
    give an id, a hash of the access token stands in (a new login then counts
    as a new account, which is the safe direction). Returns ``None`` when
    the accounts cannot be told apart.
    """
    try:
        account = plex.myPlexAccount()
        plex_id = getattr(account, "uuid", None) or getattr(account, "id", None)
    except Exception:  # noqa: BLE001
        plex_id = None
    token = headers.get("Authorization") or ""
    simkl_id = None
    try:
        data = simkl_request("GET", "/users/settings", headers).json()
        simkl_id = ((data or {}).get("account") or {}).get("id")
    except Exception:  # noqa: BLE001
        pass
    if simkl_id:
        simkl = f"simkl:{simkl_id}"
    elif token:
        simkl = "simkl:token-" + hashlib.sha256(token.encode()).hexdigest()[:16]
    else:
        return None
    return f"plex:{plex_id}|{simkl}" if plex_id else None


def _load_watchlist_snapshot(key: str) -> Optional[List[set]]:
    """Return the titles that were on both lists after the last run, or ``None``.

    A snapshot saved for other accounts, or in the old format without a key, is
    ignored so the run only adds.
    """
    try:
        with open(WATCHLIST_SNAPSHOT_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f)
        if saved.get("key") != key:
            logger.info("Watchlist snapshot belongs to other accounts, starting a new one")
            return None
        return [set(t) for t in saved["titles"]]
    except FileNotFoundError:
        return None
    except Exception as exc:  # noqa: BLE001
        logger.warning("Ignoring unreadable watchlist snapshot: %s", exc)
        return None


def _save_watchlist_snapshot(titles: List[set], key: str) -> None:
    try:
        os.makedirs(os.path.dirname(WATCHLIST_SNAPSHOT_FILE), exist_ok=True)
        with open(WATCHLIST_SNAPSHOT_FILE, "w", encoding="utf-8") as f:
            json.dump({"key": key, "titles": [sorted(t) for t in titles]}, f, indent=2)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to save watchlist snapshot: %s", exc)


def _count(obj, attr: str) -> int:
    value = getattr(obj, attr, 0)
    return value if isinstance(value, (int, float)) else 0


def _plex_title_watched(plex, guids: List[str]) -> bool:
    """True if the library copy of the title has been (partly) watched.

    The copy is looked up by every guid the title is known by.
    """
    item = next((i for i in (find_item_by_guid(plex, g) for g in guids) if i is not None), None)
    if item is None:
        return False
    if getattr(item, "type", "") == "movie":
        return _count(item, "viewCount") > 0
    return _count(item, "viewedLeafCount") > 0


def _simkl_has_watch_activity(entry: dict) -> bool:
    """True if the entry was watched at all (any episode) or has a user rating."""
    if entry.get("last_watched_at") or entry.get("user_rating"):
        return True
    if (entry.get("watched_episodes_count") or 0) > 0:
        return True
    return any(
        ep.get("watched_at")
        for season in entry.get("seasons") or []
        for ep in season.get("episodes") or []
    )


def _not_found_tokens(response) -> set:
    """Id tokens of the titles Simkl could not match in an add-to-list response."""
    tokens: set = set()
    not_found = response.get("not_found") if isinstance(response, dict) else None
    for kind, entries in (not_found or {}).items():
        media_type = "movie" if kind == "movies" else "show"
        for entry in entries if isinstance(entries, list) else []:
            ids = entry.get("ids") or (entry.get(media_type) or {}).get("ids") or {}
            tokens |= _id_tokens(ids, media_type)
    return tokens


def _apply_watchlist_removals(
    plex, headers, snapshot, plex_index, simkl_index, simkl_tokens, direction
):
    """Pass removals on to the other side for titles that were on both lists.

    Titles that left because they were watched are never removed. Plex drops a
    watched title from its watchlist, and Simkl moves it to watching or
    completed. Removes the handled titles from the two indexes.

    Returns ``(skip_simkl_add, skip_plex_add, retry)``: Plex and Simkl guids that
    must not be re-added this run, and snapshot titles to keep for the next run
    because their removal failed.
    """
    skip_simkl_add: set = set()
    skip_plex_add: set = set()
    retry: List[set] = []
    from_simkl: List[tuple] = []
    from_plex: List[tuple] = []
    for title in snapshot:
        plex_hit = next(((g, i) for g, i in plex_index.items() if _plex_id_tokens(i) & title), None)
        simkl_hit = next(
            ((g, e) for g, e in simkl_index.items() if _id_tokens(e["ids"] or {}, e["type"]) & title),
            None,
        )
        if bool(plex_hit) == bool(simkl_hit):
            continue
        if simkl_hit:  # gone from Plex
            guid, entry = simkl_hit
            known = [guid] + [f"{k}://{v}" for k, v in (entry["ids"] or {}).items() if v]
            known += [t.split(":", 1)[1] for t in title]
            if entry["watched"] or _plex_title_watched(plex, list(dict.fromkeys(known))):
                skip_plex_add.add(guid)
            elif direction in ("both", "plex_to_service"):
                skip_plex_add.add(guid)
                from_simkl.append((guid, entry, title))
        else:  # gone from Simkl plan-to-watch
            guid, item = plex_hit
            if title & simkl_tokens:  # moved to watching, completed, hold or dropped
                continue
            if direction in ("both", "service_to_plex"):
                skip_simkl_add.add(guid)
                from_plex.append((guid, item, title))

    total = len(from_simkl) + len(from_plex)
    if total > MAX_REMOVALS_PER_RUN or (
        total >= MIN_REMOVALS_FOR_SHARE_CHECK and total > MAX_REMOVAL_SHARE * len(snapshot)
    ):
        logger.warning(
            "Watchlist removal sync would remove %d of %d saved titles. That is more than "
            "expected, so no removals were made this run. Check both lists.",
            total, len(snapshot),
        )
        retry.extend(t for _, _, t in from_simkl + from_plex)
        return skip_simkl_add, skip_plex_add, retry

    if from_simkl:
        movies = [{"ids": e["ids"]} for _, e, _ in from_simkl if e["type"] == "movie"]
        shows = [{"ids": e["ids"]} for _, e, _ in from_simkl if e["type"] != "movie"]
        try:
            remove_items_from_simkl_list(headers, movies=movies, shows=shows)
            for guid, _, _ in from_simkl:
                simkl_index.pop(guid, None)
            logger.info("Removed %d title(s) from Simkl plan-to-watch", len(from_simkl))
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed removing titles from Simkl plan-to-watch: %s", exc)
            retry.extend(t for _, _, t in from_simkl)

    if from_plex:
        account = plex.myPlexAccount()
        for n, (guid, item, title) in enumerate(from_plex):
            try:
                account.removeFromWatchlist([item])
                plex_index.pop(guid, None)
            except BadRequest as exc:
                logger.error("Failed removing item from Plex Discover watchlist: %s", exc)
                retry.append(title)
                if "(429)" in str(exc):
                    retry.extend(t for _, _, t in from_plex[n + 1:])
                    break
            except Exception as exc:  # noqa: BLE001
                logger.error("Failed removing item from Plex Discover watchlist: %s", exc)
                retry.append(title)
    return skip_simkl_add, skip_plex_add, retry


def sync_watchlist_plex_simkl(
    plex, headers: dict, *, direction: str = "both", remove: bool = False
) -> Tuple[int, int]:
    """Bidirectionally sync the Plex Discover watchlist with Simkl plan-to-watch.

    Plex Discover acts as the canonical hub. An item present on one side but
    missing on the other is added to the other side. ``direction`` mirrors the
    app's watchlist direction setting (``both`` / ``plex_to_service`` /
    ``service_to_plex``).

    With ``remove=True`` the titles that were on both lists after the last run
    are saved, and a title that has since left one list is removed from the
    other, unless it left because it was watched. The first run only adds.

    Returns ``(added_to_simkl, added_to_plex)``. Items missing from the Plex
    library cannot be added to the Discover watchlist and are skipped (same
    behaviour as before).
    """
    watch_items = _plex_watchlist_items(plex)
    plex_index: Dict[str, object] = {}
    plex_tokens: set = set()
    for item in watch_items:
        guid = best_guid(item)
        if guid:
            plex_index[guid] = item
        plex_tokens |= _plex_id_tokens(item)

    simkl_data = get_simkl_watchlist(headers)
    simkl_index: Dict[str, dict] = {}
    for m in simkl_data.get("movies", []) or []:
        if (m.get("status") or m.get("list")) != "plantowatch":
            continue
        mv = m.get("movie", {}) or {}
        guid = simkl_movie_key(mv)
        if guid:
            simkl_index[guid] = {"type": "movie", "ids": mv.get("ids", {}), "watched": _simkl_has_watch_activity(m)}
    for s in simkl_data.get("shows", []) or []:
        if (s.get("status") or s.get("list")) != "plantowatch":
            continue
        sh = s.get("show", {}) or {}
        guid = simkl_movie_key(sh)
        if guid:
            simkl_index[guid] = {"type": "show", "ids": sh.get("ids", {}), "watched": _simkl_has_watch_activity(s)}

    # Simkl already tracks a title in any list (watching, completed, hold,
    # dropped, plan-to-watch, anime included). Adding it to plan-to-watch again
    # would move it, so only titles Simkl does not track at all are pushed.
    simkl_tokens: set = set()
    for bucket, media_type, object_keys in (
        ("movies", "movie", ("movie",)),
        ("shows", "show", ("show",)),
        ("anime", "show", ("show", "anime")),
    ):
        for entry in simkl_data.get(bucket, []) or []:
            media = {}
            for object_key in object_keys:
                media = entry.get(object_key, {}) or {}
                if media:
                    break
            kind = "movie" if entry.get("anime_type") == "movie" else media_type
            simkl_tokens |= _id_tokens(media.get("ids", {}) or {}, kind)

    snapshot_key = _watchlist_snapshot_key(plex, headers) if remove else None
    if remove and snapshot_key is None:
        logger.warning("Could not identify the Plex and Simkl accounts, so removal sync is skipped")
    snapshot = _load_watchlist_snapshot(snapshot_key) if snapshot_key else None
    # An empty list on either side is more likely a failed read than a cleared
    # list, so nothing is removed or re-saved from it.
    reads_ok = bool(plex_index) and bool(simkl_tokens)
    skip_simkl_add: set = set()
    skip_plex_add: set = set()
    retry: List[set] = []
    if snapshot and reads_ok:
        skip_simkl_add, skip_plex_add, retry = _apply_watchlist_removals(
            plex, headers, snapshot, plex_index, simkl_index, simkl_tokens, direction
        )
    added_simkl_sets: List[set] = []
    added_plex_sets: List[set] = []

    added_to_simkl = 0
    added_to_plex = 0

    # Plex Discover -> Simkl plan-to-watch
    if direction in ("both", "plex_to_service"):
        movies: List[dict] = []
        shows: List[dict] = []
        for guid, item in plex_index.items():
            if guid in skip_simkl_add or _plex_id_tokens(item) & simkl_tokens:
                continue
            obj: Dict[str, Union[str, int, dict]] = {"title": getattr(item, "title", None)}
            year = normalize_year(getattr(item, "year", None))
            if year is not None:
                obj["year"] = year
            ids = guid_to_ids(guid)
            if ids:
                obj["ids"] = ids
            if getattr(item, "type", "") == "movie":
                movies.append(obj)
            elif getattr(item, "type", "") in {"show", "season", "episode"}:
                shows.append(obj)
            else:
                continue
            added_simkl_sets.append(_plex_id_tokens(item))
        if movies or shows:
            response = add_items_to_simkl_list(
                headers,
                movies=movies or None,
                shows=shows or None,
                target_list="plantowatch",
            )
            added_to_simkl = len(movies) + len(shows)
            # Only titles Simkl accepted go in the snapshot. A title it could
            # not find is not on Simkl, so a later run would remove it from Plex.
            unmatched = _not_found_tokens(response)
            added_simkl_sets = [t for t in added_simkl_sets if not t & unmatched]

    # Simkl plan-to-watch -> Plex Discover
    if direction in ("both", "service_to_plex"):
        account = None
        try:
            account = plex.myPlexAccount()
        except Exception:  # noqa: BLE001
            account = None
        to_add = []
        for guid, entry in simkl_index.items():
            if guid in skip_plex_add or _id_tokens(entry["ids"] or {}, entry["type"]) & plex_tokens:
                continue
            item = find_item_by_guid(plex, guid)
            if item is not None:
                to_add.append((item, entry))
        if to_add and account is not None:
            # One call per title: plexapi raises on the first title that is
            # already on the watchlist and would skip the rest of a batch.
            for item, entry in to_add:
                try:
                    account.addToWatchlist([item])
                    added_to_plex += 1
                    added_plex_sets.append(
                        _plex_id_tokens(item) | _id_tokens(entry["ids"] or {}, entry["type"])
                    )
                except BadRequest as exc:
                    if "already on the watchlist" in str(exc):
                        logger.debug("Already on Plex Discover watchlist: %s", exc)
                    elif "(429)" in str(exc):
                        logger.error("Plex rate limit hit, stopping watchlist adds for this run: %s", exc)
                        break
                    else:
                        logger.error("Failed adding item to Plex Discover watchlist: %s", exc)
                except Exception as exc:  # noqa: BLE001
                    logger.error("Failed adding item to Plex Discover watchlist: %s", exc)

    if snapshot_key and (reads_ok or not snapshot):
        plex_sets = [_plex_id_tokens(i) for i in plex_index.values()] + added_plex_sets
        simkl_sets = [
            _id_tokens(e["ids"] or {}, e["type"]) for e in simkl_index.values()
        ] + added_simkl_sets
        matched: List[set] = []
        for p in plex_sets:
            for sk in simkl_sets:
                if p & sk:
                    title = p | sk
                    if title not in matched:
                        matched.append(title)
        _save_watchlist_snapshot(matched + retry, snapshot_key)

    if added_to_simkl or added_to_plex:
        logger.info(
            "Plex<->Simkl watchlist: +%d to Simkl plan-to-watch, +%d to Plex Discover",
            added_to_simkl, added_to_plex,
        )
    return added_to_simkl, added_to_plex


def simkl_movie_key(m: dict) -> Optional[str]:
    ids = m.get("ids", {})
    if ids.get("imdb"):
        return f"imdb://{ids['imdb']}"
    if ids.get("tmdb"):
        return f"tmdb://{ids['tmdb']}"
    if ids.get("tvdb"):
        return f"tvdb://{ids['tvdb']}"
    if ids.get("anidb"):
        return f"anidb://{ids['anidb']}"
    return None


# ---------------------------------------------------------------------------
# Delta sync (incremental) via /sync/activities
# ---------------------------------------------------------------------------


def get_simkl_last_activities(headers: dict) -> Optional[dict]:
    """Return Simkl's ``/sync/activities`` payload or ``None`` on failure.

    Simkl recommends calling this first on every sync: the payload carries
    ``*_at``/status timestamps so we can pull only the categories that changed.
    Current Simkl docs specify ``GET /sync/activities``. A failure is logged
    clearly because callers fail open and pull every category.
    """
    try:
        resp = simkl_request("GET", "/sync/activities", headers)
        status = getattr(resp, "status_code", 200)
        if status is not None and not (200 <= int(status) < 300):
            logger.error(
                "Simkl GET /sync/activities returned HTTP %s; "
                "delta sync cannot use activity timestamps and will fall back to a full pull.",
                status,
            )
            return None
        data = resp.json()
        if isinstance(data, dict):
            return data
        logger.warning(
            "Unexpected /sync/activities payload type: %s; "
            "delta sync will fall back to a full pull.",
            type(data),
        )
        return None
    except Exception as exc:  # noqa: BLE001
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status:
            logger.error(
                "Simkl GET /sync/activities failed with HTTP %s (%s); "
                "delta sync will fall back to a full pull.",
                status,
                exc,
            )
        else:
            logger.error(
                "Simkl GET /sync/activities failed (%s); "
                "delta sync will fall back to a full pull.",
                exc,
            )
        return None


def _load_saved_activities() -> dict:
    """Return the last persisted ``/sync/activities`` snapshot (or ``{}``)."""
    if os.path.exists(ACTIVITIES_FILE):
        try:
            with open(ACTIVITIES_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to load Simkl activities snapshot: %s", exc)
    return {}


def _save_activities(activities: dict) -> None:
    """Persist the ``/sync/activities`` snapshot to disk."""
    if not isinstance(activities, dict):
        return
    try:
        os.makedirs(os.path.dirname(ACTIVITIES_FILE), exist_ok=True)
        with open(ACTIVITIES_FILE, "w", encoding="utf-8") as f:
            json.dump(activities, f, indent=2)
        logger.debug("Saved Simkl activities snapshot to %s", ACTIVITIES_FILE)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to save Simkl activities snapshot: %s", exc)


def update_saved_activities(activities: dict) -> None:
    """Public wrapper to persist the latest activities snapshot."""
    _save_activities(activities)


def simkl_history_since(fallback: Optional[str] = None) -> Optional[str]:
    """Return the timestamp to pass as ``date_from`` for a Simkl history read.

    Prefers the saved ``/sync/activities`` ``all`` value, then ``fallback``
    (usually the last Plex sync time). ``None`` means a full read.
    """
    saved = _load_saved_activities()
    all_ts = saved.get("all") if isinstance(saved, dict) else None
    if isinstance(all_ts, str) and all_ts:
        return all_ts
    return fallback


def _dig(data: dict, dotted_path: str):
    """Return ``data`` navigated through a dotted ``a.b.c`` path or ``None``."""
    node = data
    for part in dotted_path.split("."):
        if not isinstance(node, dict):
            return None
        node = node.get(part)
    return node


def has_simkl_category_changed(
    category_path: str, current_activities: Optional[dict] = None
) -> Tuple[bool, Optional[str]]:
    """Return ``(changed, saved_timestamp)`` for a dotted activities path.

    When ``current_activities`` is not provided we cannot prove the category is
    unchanged, so we return ``changed=True`` (fail open). When it is provided we
    compare the fresh timestamp against the saved one and only report
    ``changed=False`` if the saved timestamp is equal or newer.
    """
    saved = _load_saved_activities()
    saved_ts = _dig(saved, category_path)
    if current_activities is None:
        return True, saved_ts
    current_ts = _dig(current_activities, category_path)
    if current_ts is None or saved_ts is None:
        return True, saved_ts
    return safe_timestamp_compare(current_ts, saved_ts), saved_ts


# ---------------------------------------------------------------------------
# /sync/all-items (generic fetch + parsing, incl. hold / dropped statuses)
# ---------------------------------------------------------------------------


def get_simkl_all_items(
    headers: dict,
    media_type: Optional[str] = None,
    *,
    date_from: Optional[str] = None,
    extended: Optional[str] = None,
    episode_watched_at: bool = False,
    status: Optional[str] = None,
) -> dict:
    """Return the user's Simkl list items via ``/sync/all-items``.

    ``media_type`` restricts to ``movies``/``shows``/``anime``. ``date_from``
    enables incremental fetches, ``status`` restricts to a single list
    (``plantowatch``/``watching``/``completed``/``hold``/``dropped``). Returns
    ``{}`` for empty/``null`` responses.
    """
    if media_type in {"movies", "shows", "anime"}:
        endpoint = f"/sync/all-items/{media_type}/"
        if status in SIMKL_LIST_STATUSES:
            endpoint = f"/sync/all-items/{media_type}/{status}/"
    else:
        endpoint = "/sync/all-items"

    params: dict = {}
    if date_from:
        params["date_from"] = date_from
    if extended:
        params["extended"] = extended
    if episode_watched_at:
        params["episode_watched_at"] = "yes"

    resp = simkl_request("GET", endpoint, headers, params=params)
    if not getattr(resp, "content", b"ok"):
        return {}
    data = resp.json()
    if isinstance(data, dict):
        return data
    if isinstance(data, list) and media_type:
        return {media_type: data}
    return {}


def parse_all_items_response(
    data: dict,
) -> Tuple[
    Dict[str, Tuple[Optional[str], Optional[int], Optional[str]]],
    Dict[object, Tuple[Optional[str], str, Optional[str]]],
]:
    """Parse an ``/sync/all-items`` payload into movie and episode maps.

    Unlike :func:`get_simkl_history` this does **not** filter by watched status,
    so callers can inspect any list (including ``hold``/``dropped``). Returns:

    - movies: ``{guid: (title, year, last_watched_at)}``
    - episodes: ``{key: (show_title, "S01E02", watched_at)}``
    """
    movies: Dict[str, Tuple[Optional[str], Optional[int], Optional[str]]] = {}
    episodes: Dict[object, Tuple[Optional[str], str, Optional[str]]] = {}

    if not isinstance(data, dict):
        return movies, episodes

    for movie_item in data.get("movies", []) or []:
        m = movie_item.get("movie", {}) or {}
        guid = simkl_movie_key(m)
        if not guid or guid in movies:
            continue
        movies[guid] = (
            m.get("title"),
            normalize_year(m.get("year")),
            movie_item.get("last_watched_at"),
        )

    for show_item in data.get("shows", []) or []:
        show = show_item.get("show", {}) or {}
        for season in show_item.get("seasons", []) or []:
            season_num = season.get("number", 0)
            for episode in season.get("episodes", []) or []:
                episode_num = episode.get("number", 0)
                e = {
                    "season": season_num,
                    "number": episode_num,
                    "ids": episode.get("ids", {}) or {},
                }
                key = simkl_episode_key(show, e)
                if not key or key in episodes:
                    continue
                episodes[key] = (
                    show.get("title"),
                    f"S{season_num:02d}E{episode_num:02d}",
                    episode.get("watched_at"),
                )

    return movies, episodes


def get_simkl_items_by_status(headers: dict, status: str) -> dict:
    """Return Simkl list items filtered to a single ``status``.

    Convenience wrapper exposing statuses such as ``hold`` and ``dropped`` that
    :func:`get_simkl_history` intentionally excludes. Returns a dict with
    ``movies`` and ``shows`` lists.
    """
    if status not in SIMKL_LIST_STATUSES:
        raise ValueError(f"Invalid Simkl list status: {status}")

    data = get_simkl_all_items(
        headers, extended="full", episode_watched_at=True
    )
    result: Dict[str, list] = {"movies": [], "shows": []}
    for movie_item in data.get("movies", []) or []:
        item_status = movie_item.get("status") or movie_item.get("list") or ""
        if item_status == status:
            result["movies"].append(movie_item)
    for show_item in data.get("shows", []) or []:
        item_status = show_item.get("status") or show_item.get("list") or ""
        if item_status == status:
            result["shows"].append(show_item)
    return result


# ---------------------------------------------------------------------------
# Anime handling & cross-service id matching
# ---------------------------------------------------------------------------


def is_anime_item(item: dict) -> bool:
    """Return whether an item is anime.

    True when it carries a MyAnimeList or AniDB id (which only anime have) or an
    explicit ``anime_type``. Regular movies/shows return False.
    """
    if not isinstance(item, dict):
        return False
    if item.get("anime_type"):
        return True
    ids = item.get("ids", {}) or {}
    return bool(ids.get("mal") or ids.get("anidb"))


def update_simkl_anime(
    headers: dict, anime: list, use_tvdb_anime_seasons: bool = False
) -> dict:
    """Add anime shows to Simkl, handling TVDB/TMDB anime season numbering.

    TVDB and TMDB number anime seasons differently from MAL/AniDB, so when an
    anime is matched via a TVDB/TMDB id you must set ``use_tvdb_anime_seasons``
    so Simkl maps the seasons/episodes correctly (per Simkl's "Handling Anime
    Seasons with TVDB/TMDB IDs"). ``anime`` is a list of show dicts
    (``title``/``year``/``ids``/``seasons``/optional ``status``). Returns the
    parsed response, or ``{}`` for an empty input / on error.
    """
    if not anime:
        return {}
    shows = []
    for a in anime:
        obj = dict(a)
        if use_tvdb_anime_seasons:
            obj["use_tvdb_anime_seasons"] = True
        shows.append(obj)
    try:
        resp = simkl_request("POST", "/sync/history", headers, json={"shows": shows})
        return resp.json() if getattr(resp, "content", None) else {}
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to update Simkl anime: %s", exc)
        return {}


def _parse_simkl_id_from_url(url: str) -> Optional[str]:
    """Extract the numeric Simkl id from a redirect URL like /anime/12345/slug."""
    if not url:
        return None
    import re

    m = re.search(r"/(?:anime|tv|movies?|shows?)/(\d+)", url)
    return m.group(1) if m else None


def resolve_anime_ids(headers: dict, ids: dict, *, is_movie: bool = False) -> dict:
    """Resolve an item's full external id set via Simkl's id graph.

    Anime is frequently known by different ids on each service (Plex/AniDB,
    TVDB, Simkl/MAL). Given any known id, this uses Simkl's ``/redirect``
    (the documented "search by id" mechanism) to find the Simkl id, then reads
    the cached detail endpoint to return the merged ids (mal/anidb/tvdb/tmdb/
    imdb/simkl) so the item can be matched on the other services. Returns ``{}``
    on any failure so callers can fall back to their existing key.
    """
    if not isinstance(ids, dict):
        return {}
    params = {"to": "Simkl"}
    for key in ("imdb", "tmdb", "tvdb", "mal", "anidb", "anilist"):
        if ids.get(key):
            params[key] = ids[key]
    if len(params) <= 1:  # only "to" – nothing to resolve from
        return {}
    try:
        redirect = simkl_request(
            "GET", "/redirect", headers, params=params, allow_redirects=False
        )
        location = ""
        if hasattr(redirect, "headers"):
            location = redirect.headers.get("Location", "") or ""
        simkl_id = _parse_simkl_id_from_url(location)
        if not simkl_id:
            return {}
        detail_ep = f"/movies/{simkl_id}" if is_movie else f"/anime/{simkl_id}"
        detail = simkl_request("GET", detail_ep, headers, params={"extended": "full"})
        data = detail.json()
        if isinstance(data, dict):
            merged = dict(data.get("ids", {}) or {})
            merged.setdefault("simkl", simkl_id)
            return merged
    except Exception as exc:  # noqa: BLE001
        logger.warning("Anime id resolution failed: %s", exc)
    return {}


# ---------------------------------------------------------------------------
# Discovery: trending -> Plex collection (public Simkl CDN)
# ---------------------------------------------------------------------------

# Simkl serves "most watched" surfaces as public, CDN-cached JSON (no user
# token needed). Simkl has no personalized-recommendations API, so only
# trending is materialized on the Plex side.
SIMKL_DISCOVER_BASE = "https://data.simkl.in/discover"


def get_simkl_trending(period: str = "today", count: int = 100) -> dict:
    """Return Simkl's public trending data (``{tv:[...], anime:[...], ...}``).

    ``period`` is ``today``/``week``/``month``. Returns ``{}`` on failure.
    """
    url = f"{SIMKL_DISCOVER_BASE}/trending/{period}_{count}.json"
    params = {"app-name": APP_NAME, "app-version": APP_VERSION}
    client_id = os.environ.get("SIMKL_CLIENT_ID")
    if client_id:
        params["client_id"] = client_id
    try:
        resp = requests.get(
            url, params=params, headers={"User-Agent": USER_AGENT}, timeout=30
        )
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to fetch Simkl trending: %s", exc)
        return {}


def _simkl_trending_guids(data: dict) -> list:
    """Extract library-matchable guids from a Simkl trending payload."""
    guids = []
    for key in ("movies", "tv", "shows", "anime"):
        for item in (data or {}).get(key, []) or []:
            if not isinstance(item, dict):
                continue
            guid = ids_to_guid(item.get("ids", {}) or {})
            if guid:
                guids.append(guid)
    return guids


def sync_simkl_trending_to_plex(
    plex, collection_name: str = "Trending on Simkl", *, period: str = "today"
) -> int:
    """Materialize Simkl trending as a dynamic Plex collection (library items only)."""
    data = get_simkl_trending(period=period)
    plex_items = match_guids_to_plex(plex, _simkl_trending_guids(data))
    total = sync_items_to_collection(plex, plex_items, collection_name, reconcile=True)
    if total:
        logger.info("Simkl trending -> Plex collection '%s': %d item(s)", collection_name, total)
    return total


# ---------------------------------------------------------------------------
# Scrobble lifecycle + playback progress ("continue watching")
# ---------------------------------------------------------------------------

# Only mirror partially-watched items (below = noise, at/above = ~finished).
PLAYBACK_MIN_PROGRESS = 1.0
PLAYBACK_MAX_PROGRESS = 90.0


def _build_scrobble_payload(item_data: dict, progress: float) -> dict:
    """Build a Simkl scrobble payload for a movie or episode.

    ``item_data`` for a movie: ``{type, title, year, ids}``.
    For an episode: ``{type, show_title, show_year, show_ids, season, episode,
    episode_ids}``.
    """
    payload: dict = {"progress": progress}
    if item_data.get("type") == "episode":
        episode = {
            "season": item_data.get("season"),
            "number": item_data.get("episode"),
        }
        if item_data.get("episode_ids"):
            episode["ids"] = item_data["episode_ids"]
        payload["episode"] = episode
        show = {"title": item_data.get("show_title")}
        if item_data.get("show_year") is not None:
            show["year"] = item_data.get("show_year")
        if item_data.get("show_ids"):
            show["ids"] = item_data["show_ids"]
        payload["show"] = show
    else:
        movie = {"title": item_data.get("title")}
        if item_data.get("year") is not None:
            movie["year"] = item_data.get("year")
        if item_data.get("ids"):
            movie["ids"] = item_data["ids"]
        payload["movie"] = movie
    return payload


def _simkl_scrobble(headers: dict, action: str, item_data: dict, progress: float) -> bool:
    payload = _build_scrobble_payload(item_data, progress)
    try:
        simkl_request("POST", f"/scrobble/{action}", headers, json=payload)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("Simkl scrobble/%s failed: %s", action, exc)
        return False


def simkl_scrobble_start(headers: dict, item_data: dict, progress: float = 0.0) -> bool:
    """Start a Simkl watching session (``POST /scrobble/start``)."""
    return _simkl_scrobble(headers, "start", item_data, progress)


def simkl_scrobble_pause(headers: dict, item_data: dict, progress: float) -> bool:
    """Save a resume point on Simkl (``POST /scrobble/pause``)."""
    return _simkl_scrobble(headers, "pause", item_data, progress)


def simkl_scrobble_stop(headers: dict, item_data: dict, progress: float = 100.0) -> bool:
    """End a Simkl session (``POST /scrobble/stop``); marks watched if >= 80%."""
    return _simkl_scrobble(headers, "stop", item_data, progress)


def get_simkl_playback_progress(headers: dict) -> list:
    """Return saved Simkl playback sessions (``GET /sync/playback``). ``[]`` on error."""
    try:
        resp = simkl_request("GET", "/sync/playback", headers)
        data = resp.json()
        return data if isinstance(data, list) else []
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to fetch Simkl playback progress: %s", exc)
        return []


def delete_simkl_playback_item(headers: dict, playback_id) -> bool:
    """Delete a Simkl saved playback item (``DELETE /sync/playback/{id}``)."""
    try:
        resp = simkl_request("DELETE", f"/sync/playback/{playback_id}", headers)
        return getattr(resp, "status_code", 200) in (200, 204)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to remove Simkl playback %s: %s", playback_id, exc)
        return False


def _plex_item_to_scrobble_data(item) -> Optional[dict]:
    """Translate a Plex item into Simkl scrobble ``item_data``."""
    guid = best_guid(item)
    ids = guid_to_ids(guid) if guid else {}
    item_type = getattr(item, "type", None)
    if item_type == "movie":
        return {
            "type": "movie",
            "title": getattr(item, "title", None),
            "year": normalize_year(getattr(item, "year", None)),
            "ids": ids,
        }
    if item_type == "episode":
        return {
            "type": "episode",
            "show_title": getattr(item, "grandparentTitle", None),
            "season": getattr(item, "parentIndex", None) or getattr(item, "seasonNumber", None),
            "episode": getattr(item, "index", None),
            "episode_ids": ids,
            "show_ids": {},
        }
    return None


def sync_plex_playback_to_simkl(plex, headers: dict) -> int:
    """Push Plex in-progress resume points to Simkl via ``/scrobble/pause``.

    Returns the number of items whose progress was sent.
    """
    try:
        deck = plex.library.onDeck()
    except Exception as exc:  # noqa: BLE001
        logger.debug("Failed to read Plex on-deck: %s", exc)
        return 0

    count = 0
    for item in deck or []:
        view_offset = getattr(item, "viewOffset", 0) or 0
        duration = getattr(item, "duration", 0) or 0
        if view_offset <= 0 or duration <= 0:
            continue
        progress = view_offset / duration * 100.0
        if progress < PLAYBACK_MIN_PROGRESS or progress >= PLAYBACK_MAX_PROGRESS:
            continue
        item_data = _plex_item_to_scrobble_data(item)
        if not item_data:
            continue
        if simkl_scrobble_pause(headers, item_data, round(progress, 2)):
            count += 1
    if count:
        logger.info("Pushed %d Plex resume point(s) to Simkl", count)
    return count


def sync_playback_simkl_to_plex(plex, headers: dict) -> int:
    """Apply Simkl saved playback progress to matching Plex items.

    Returns the number of Plex items whose resume point was updated.
    """
    items = get_simkl_playback_progress(headers)
    count = 0
    for it in items:
        progress = it.get("progress")
        if progress is None:
            continue
        plex_item = None
        try:
            if it.get("movie"):
                guid = simkl_movie_key(it["movie"])
                plex_item = find_item_by_guid(plex, guid) if guid else None
            elif it.get("show") and it.get("episode"):
                guid = simkl_movie_key(it["show"])
                show_item = find_item_by_guid(plex, guid) if guid else None
                ep = it["episode"]
                if show_item is not None:
                    plex_item = show_item.episode(
                        season=ep.get("season"), episode=ep.get("number")
                    )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Failed to resolve Plex item for Simkl playback: %s", exc)
            continue
        if plex_item is None:
            continue
        duration = getattr(plex_item, "duration", 0) or 0
        if duration <= 0:
            continue
        offset = int(duration * float(progress) / 100.0)
        try:
            plex_item.updateTimeline(offset, state="paused", duration=duration)
            count += 1
        except Exception as exc:  # noqa: BLE001
            logger.debug("Failed to set Plex resume point from Simkl: %s", exc)
    if count:
        logger.info("Applied %d resume point(s) from Simkl to Plex", count)
    return count


# History reads ask for every watched episode, including completed shows.
_HISTORY_ALL_ITEMS_PARAMS = {
    "extended": "full",
    "episode_watched_at": "yes",
    "include_all_episodes": "yes",
}
_HISTORY_SLICE_TYPES = ("movies", "shows", "anime")
# Movies have no watching/hold buckets; shows and anime use every list status.
_HISTORY_SLICE_STATUSES = {
    "movies": ("plantowatch", "completed", "dropped"),
    "shows": ("watching", "plantowatch", "hold", "completed", "dropped"),
    "anime": ("watching", "plantowatch", "hold", "completed", "dropped"),
}


def _history_all_items_params(date_from: Optional[str] = None) -> dict:
    params = dict(_HISTORY_ALL_ITEMS_PARAMS)
    if date_from:
        params["date_from"] = date_from
    return params


def _simkl_error_text(exc: Exception) -> str:
    resp = getattr(exc, "response", None)
    if resp is None:
        return str(exc)
    parts = [str(getattr(resp, "text", "") or "")]
    try:
        payload = resp.json()
    except Exception:  # noqa: BLE001
        payload = None
    if isinstance(payload, dict):
        parts.append(str(payload.get("message") or ""))
        parts.append(str(payload.get("error") or ""))
    return " ".join(parts)


def _is_too_many_episodes_error(exc: Exception) -> bool:
    resp = getattr(exc, "response", None)
    if resp is None or getattr(resp, "status_code", None) != 400:
        return False
    return "too many episodes" in _simkl_error_text(exc).lower()


def _merge_all_items(target: dict, payload: dict) -> None:
    if not isinstance(payload, dict):
        return
    for key in ("movies", "shows", "anime"):
        items = payload.get(key)
        if items:
            target.setdefault(key, []).extend(items)


def _read_all_items_payload(headers: dict, endpoint: str, params: dict) -> dict:
    resp = simkl_request("GET", endpoint, headers, params=params)
    data = resp.json()
    if data and isinstance(data, dict):
        return data
    return {}


def _fetch_history_type_slice(
    headers: dict,
    media_type: str,
    params: dict,
    *,
    status: Optional[str] = None,
) -> dict:
    if status:
        endpoint = f"/sync/all-items/{media_type}/{status}/"
    else:
        endpoint = f"/sync/all-items/{media_type}/"
    try:
        return _read_all_items_payload(headers, endpoint, params)
    except Exception as exc:  # noqa: BLE001
        if status is not None or not _is_too_many_episodes_error(exc):
            raise
        logger.warning(
            "Simkl GET %s returned HTTP 400 Too many episodes; "
            "retrying %s in smaller slices by list status.",
            endpoint,
            media_type,
        )
        merged: dict = {}
        for list_status in _HISTORY_SLICE_STATUSES[media_type]:
            _merge_all_items(
                merged,
                _fetch_history_type_slice(
                    headers, media_type, params, status=list_status
                ),
            )
        return merged


def _fetch_simkl_history_all_items(
    headers: dict, *, date_from: Optional[str] = None
) -> dict:
    """Read ``/sync/all-items`` for history, slicing on ``Too many episodes``."""
    params = _history_all_items_params(date_from)
    try:
        return _read_all_items_payload(headers, "/sync/all-items", params)
    except Exception as exc:  # noqa: BLE001
        if not _is_too_many_episodes_error(exc):
            raise
        logger.warning(
            "Simkl GET /sync/all-items returned HTTP 400 Too many episodes; "
            "retrying in smaller slices by media type."
        )
        merged: dict = {}
        for media_type in _HISTORY_SLICE_TYPES:
            _merge_all_items(
                merged, _fetch_history_type_slice(headers, media_type, params)
            )
        return merged


def get_simkl_history(
    headers: dict, *, date_from: Optional[str] = None
) -> Tuple[
    Dict[str, Tuple[str, Optional[int], Optional[str]]],
    Dict[str, Tuple[str, str, Optional[str]]],
]:
    """Return Simkl movie and episode history keyed on best GUID.

    Reads ``/sync/all-items`` (movies, shows and anime): completed movies and
    per-episode watch dates. Simkl made ``/sync/history`` POST-only, so it can
    no longer be read. When ``date_from`` is set, only items changed after that
    timestamp are requested. A missing timestamp keeps the full read.

    Returns:
        Tuple containing:
        - Movies: Dict[guid, (title, year, watched_at)]
        - Episodes: Dict[guid, (show_title, episode_code, watched_at)]
    """
    movies: Dict[str, Tuple[str, Optional[int], Optional[str]]] = {}
    episodes: Dict[str, Tuple[str, str, Optional[str]]] = {}

    if date_from:
        logger.info("Fetching Simkl all-items (incremental, date_from=%s)…", date_from)
    else:
        logger.info("Fetching Simkl all-items (full)…")
    data = _fetch_simkl_history_all_items(headers, date_from=date_from)
    if data and isinstance(data, dict):
        # Only include movies that are actually watched (completed/watching).
        # The /sync/all-items endpoint returns ALL list statuses including
        # "plantowatch", "hold", and "dropped" which must be excluded to
        # avoid incorrectly marking unwatched items as watched in Plex.
        _WATCHED_STATUSES = {"completed", "watching"}
        # Anime sits in its own bucket; anime movies carry anime_type "movie".
        anime = data.get("anime") or []
        anime_movies = [
            a for a in anime
            if (a.get("show") or a.get("movie") or {}).get("anime_type") == "movie"
        ]
        anime_shows = [a for a in anime if a not in anime_movies]
        all_movies = (data.get("movies") or []) + anime_movies
        for movie_item in all_movies:
            item_status = movie_item.get("status") or movie_item.get("list") or ""
            if item_status not in _WATCHED_STATUSES:
                continue
            m = movie_item.get("movie") or movie_item.get("show") or {}
            guid = simkl_movie_key(m)
            if not guid:
                continue
            if guid not in movies:
                watched_at = movie_item.get("last_watched_at")
                movies[guid] = (
                    m.get("title"),
                    normalize_year(m.get("year")),
                    watched_at,
                )

        # Only include episodes from shows that are completed or watching
        all_shows = (data.get("shows") or []) + anime_shows
        for show_item in all_shows:
            item_status = show_item.get("status") or show_item.get("list") or ""
            if item_status not in _WATCHED_STATUSES:
                continue
            show = show_item.get("show", {})
            seasons = show_item.get("seasons", [])
            for season in seasons:
                season_num = season.get("number", 0)
                season_episodes = season.get("episodes", [])
                for episode in season_episodes:
                    if not (
                        episode.get("watched_at")
                        or episode.get("plays", 0) > 0
                        or episode.get("watched")
                    ):
                        continue

                    episode_num = episode.get("number", 0)
                    e = {
                        "season": season_num,
                        "number": episode_num,
                        "ids": episode.get("ids", {}),
                    }
                    guid = simkl_episode_key(show, e)
                    if not guid:
                        continue
                    if guid not in episodes:
                        episodes[guid] = (
                            show.get("title"),
                            f"S{season_num:02d}E{episode_num:02d}",
                            episode.get("watched_at"),
                        )

    return movies, episodes


def update_simkl(headers: dict, movies: List[Tuple[str, Optional[int], Optional[str], Optional[str]]], episodes: List[Tuple[str, str, Optional[str], Optional[str]]]) -> None:
    payload = {}
    if movies:
        payload["movies"] = []
        for title, year, guid, watched_at in movies:
            item = {"title": title, "year": normalize_year(year)}
            ids = guid_to_ids(guid) if guid else {}
            if not ids:
                ids = simkl_search_ids(headers, title, is_movie=True, year=year)
                if ids:
                    logger.debug("IDs found in Simkl for movie '%s': %s", title, ids)
            if ids:
                item["ids"] = ids
            if watched_at:
                item["watched_at"] = watched_at
            payload["movies"].append(item)

    if episodes:
        shows: Dict[str, dict] = {}
        for show_title, code, guid, watched_at in episodes:
            ids = guid_to_ids(guid) if guid else {}
            if not ids:
                ids = simkl_search_ids(headers, show_title, is_movie=False)
                if ids:
                    logger.debug("IDs found in Simkl for show '%s': %s", show_title, ids)
            if not ids:
                logger.warning("Skipping episode '%s - %s' - no IDs found", show_title, code)
                continue
            key = tuple(sorted(ids.items()))
            if key not in shows:
                shows[key] = {"title": show_title, "ids": ids, "seasons": []}
            try:
                season_num, episode_num = map(int, code.upper().lstrip("S").split("E"))
            except ValueError:
                logger.warning("Invalid episode code format: %s", code)
                continue
            season_found = False
            for s in shows[key]["seasons"]:
                if s["number"] == season_num:
                    s["episodes"].append({"number": episode_num, "watched_at": watched_at})
                    season_found = True
                    break
            if not season_found:
                shows[key]["seasons"].append({"number": season_num, "episodes": [{"number": episode_num, "watched_at": watched_at}]})
        if shows:
            payload["shows"] = list(shows.values())

    if not payload:
        logger.info("Nothing new to sync with Simkl")
        return

    logger.info("Adding %d movies and %d shows to Simkl history", len(payload.get("movies", [])), len(payload.get("shows", [])))
    try:
        simkl_request("post", "/sync/history", headers, json=payload)
        logger.info("Simkl history updated successfully.")
    except requests.exceptions.RequestException as e:
        logger.error("Failed to update Simkl: %s", e)


def scrobble_item_to_simkl(headers: dict, item_data: dict, progress: float = 100.0) -> bool:
    """
    Scrobble an item to Simkl using the scrobble endpoint.
    This is used for managed users where we want to mark items as watched.
    
    Args:
        headers: Simkl API headers
        item_data: Dict containing item info (title, year, ids, etc.)
        progress: Progress percentage (default 100.0 to mark as watched)
    
    Returns:
        bool: True if successful, False otherwise
    """
    try:
        # Use scrobble endpoint with 100% progress to mark as watched
        payload = {
            "progress": progress
        }
        
        if item_data.get("type") == "movie":
            payload["movie"] = {
                "title": item_data.get("title"),
                "year": item_data.get("year"),
                "ids": item_data.get("ids", {})
            }
        elif item_data.get("type") == "episode":
            payload["episode"] = {
                "title": item_data.get("episode_title", ""),
                "season": item_data.get("season"),
                "number": item_data.get("episode"),
                "ids": item_data.get("episode_ids", {})
            }
            if item_data.get("show_ids") or item_data.get("show_title"):
                payload["show"] = {
                    "title": item_data.get("show_title"),
                    "year": item_data.get("show_year"),
                    "ids": item_data.get("show_ids", {})
                }
        
        # Try scrobble/stop endpoint first, fall back to adding to history
        try:
            resp = simkl_request("post", "/scrobble/stop", headers, json=payload)
            if resp.status_code in (200, 201):
                logger.info("Successfully scrobbled %s to Simkl", item_data.get("title", "item"))
                return True
        except Exception:
            # If scrobble fails, try adding directly to history
            pass
        
        # Fallback: Add to watched history directly
        history_payload = {}
        if item_data.get("type") == "movie":
            history_payload["movies"] = [{
                "title": item_data.get("title"),
                "year": item_data.get("year"),
                "ids": item_data.get("ids", {}),
                "watched_at": item_data.get("watched_at")
            }]
        elif item_data.get("type") == "episode":
            show_data = {
                "title": item_data.get("show_title"),
                "ids": item_data.get("show_ids", {}),
                "seasons": [{
                    "number": item_data.get("season"),
                    "episodes": [{
                        "number": item_data.get("episode"),
                        "watched_at": item_data.get("watched_at")
                    }]
                }]
            }
            if item_data.get("show_year"):
                show_data["year"] = item_data.get("show_year")
            history_payload["shows"] = [show_data]
        
        resp = simkl_request("post", "/sync/history", headers, json=history_payload)
        if resp.status_code in (200, 201):
            logger.info("Successfully added %s to Simkl history", item_data.get("title", "item"))
            return True
        else:
            logger.error("Failed to add %s to Simkl: HTTP %d", item_data.get("title", "item"), resp.status_code)
            return False
            
    except Exception as exc:
        logger.error("Error scrobbling %s to Simkl: %s", item_data.get("title", "item"), exc)
        return False


def update_simkl_for_managed_user(headers: dict, movies: list, episodes: list) -> None:
    """
    Update Simkl for a managed user using scrobble/history endpoints.
    This marks items as watched by scrobbling them or adding to history.
    
    Args:
        headers: Simkl API headers  
        movies: List of movie data (title, year, guid, watched_at)
        episodes: List of episode data (show_title, code, guid, watched_at)
    """
    logger.info("Syncing %d movies and %d episodes to Simkl for managed user", 
                len(movies), len(episodes))
    
    synced_movies = 0
    synced_episodes = 0
    
    # Sync movies
    for title, year, guid, watched_at in movies:
        if not guid:
            continue
            
        # Get IDs from GUID
        ids = guid_to_ids(guid)
        
        item_data = {
            "type": "movie",
            "title": title,
            "year": year,
            "ids": ids,
            "watched_at": watched_at
        }
        
        if scrobble_item_to_simkl(headers, item_data):
            synced_movies += 1
    
    # Sync episodes
    for show_title, code, guid, watched_at in episodes:
        if not guid:
            continue
            
        # Parse season/episode from code (format: S01E01)
        try:
            season_match = code.split("S")[1].split("E")[0]
            episode_match = code.split("E")[1]
            season_num = int(season_match)
            episode_num = int(episode_match)
        except (IndexError, ValueError):
            logger.warning("Invalid episode code format: %s", code)
            continue
            
        # For episodes, we need show IDs - try to get them from the library
        show_ids = {}
        try:
            from app import get_plex_server
            from utils import get_show_from_library, imdb_guid, best_guid
            plex_server = get_plex_server()
            if plex_server:
                show_obj = get_show_from_library(plex_server, show_title)
                if show_obj:
                    show_guid = imdb_guid(show_obj) or best_guid(show_obj)
                    if show_guid:
                        show_ids = guid_to_ids(show_guid)
        except Exception as exc:
            logger.debug("Could not get show IDs for %s: %s", show_title, exc)
        
        # Episode IDs from the episode GUID
        episode_ids = guid_to_ids(guid)
        
        item_data = {
            "type": "episode", 
            "show_title": show_title,
            "show_ids": show_ids,
            "season": season_num,
            "episode": episode_num,
            "episode_ids": episode_ids,
            "watched_at": watched_at
        }
        
        if scrobble_item_to_simkl(headers, item_data):
            synced_episodes += 1
    
    logger.info("Successfully synced %d movies and %d episodes to Simkl",
                synced_movies, synced_episodes)


def _simkl_rating_index(ratings: List[dict]) -> Dict[str, int]:
    """Map typed id tokens to the rating Simkl holds for the title."""
    index: Dict[str, int] = {}
    for item in ratings:
        if item.get("rating") is None:
            continue
        for token in _id_tokens(item.get("ids") or {}, item["type"]):
            index[token] = item["rating"]
    return index


def _simkl_differs(item, rating, simkl_index: Dict[str, int]) -> bool:
    """True if Simkl rates the Plex item with a different score."""
    tokens = _plex_id_tokens(item)
    primary = best_guid(item)
    if primary:
        tokens.add(f"{'movie' if getattr(item, 'type', '') == 'movie' else 'show'}:{primary}")
    for token in tokens:
        if token in simkl_index:
            return simkl_index[token] != int(round(float(rating)))
    return False


def sync_simkl_ratings(plex, headers, simkl_ratings: Optional[List[dict]] = None):
    """Sync movie and show ratings from Plex to Simkl.

    When ``simkl_ratings`` is given, a Plex rating is not pushed for a title
    that Simkl already rates differently.
    """
    from plex_utils import get_cached_ratings

    simkl_index = _simkl_rating_index(simkl_ratings) if simkl_ratings is not None else None

    movies: List[dict] = []
    shows: List[dict] = []

    rated_now = to_iso_z(datetime.utcnow())

    cached_ratings = get_cached_ratings(plex)
    logger.info("Using cached ratings for %d sections", len(cached_ratings))

    for section in plex.library.sections():
        section_key = str(section.key)
        section_ratings = cached_ratings.get(section_key, {})

        if not section_ratings:
            logger.debug("No cached ratings found for section: %s", section.title)
            continue

        logger.debug(
            "Processing %d rated items in section: %s", len(section_ratings), section.title
        )

        if section.type == "movie":
            for rating_key, rating in section_ratings.items():
                try:
                    item = plex.fetchItem(int(rating_key))
                    if simkl_index is not None and _simkl_differs(item, rating, simkl_index):
                        continue
                    guid = best_guid(item)
                    obj: Dict[str, Union[str, int, dict]] = {
                        "title": item.title,
                        "rating": int(round(float(rating))),
                        "rated_at": rated_now,
                    }
                    if getattr(item, "year", None):
                        obj["year"] = normalize_year(item.year)
                    if guid:
                        obj["ids"] = guid_to_ids(guid)
                    movies.append(obj)
                except Exception as exc:  # noqa: BLE001
                    logger.debug(
                        "Failed to fetch movie with rating key %s: %s", rating_key, exc
                    )
                    continue

        elif section.type == "show":
            for rating_key, rating in section_ratings.items():
                try:
                    item = plex.fetchItem(int(rating_key))
                    if item.type != "show":
                        continue  # Simkl does not support rating seasons or episodes
                    if simkl_index is not None and _simkl_differs(item, rating, simkl_index):
                        continue
                    guid = best_guid(item)
                    obj: Dict[str, Union[str, int, dict]] = {
                        "title": item.title,
                        "rating": int(round(float(rating))),
                        "rated_at": rated_now,
                    }
                    if getattr(item, "year", None):
                        obj["year"] = normalize_year(item.year)
                    if guid:
                        obj["ids"] = guid_to_ids(guid)
                    shows.append(obj)
                except Exception as exc:  # noqa: BLE001
                    logger.debug(
                        "Failed to fetch show with rating key %s: %s", rating_key, exc
                    )
                    continue

    payload: Dict[str, list] = {}
    if movies:
        payload["movies"] = movies
    if shows:
        payload["shows"] = shows

    if payload:
        simkl_request("POST", "/sync/ratings", headers, json=payload)
        logger.info(
            "Synced %d movie and %d show ratings to Simkl",
            len(movies),
            len(shows),
        )
    else:
        logger.info("No Plex ratings to sync")


def fetch_simkl_ratings(headers, strict: bool = False) -> List[dict]:
    """Return the rated items from Simkl, one request per type.

    Each row is a watchlist entry: the score is ``user_rating`` and the ids sit
    inside ``movie`` or ``show`` (anime rows use ``show`` too). A rating of 0 counts
    as no rating. With ``strict`` a failed read raises.
    """
    items: List[dict] = []
    for list_key, media_key in (("movies", "movie"), ("shows", "show"), ("anime", "show")):
        try:
            resp = simkl_request("GET", f"/sync/ratings/{list_key}/{RATING_SCORES}", headers)
            data = resp.json() if resp.content else {}
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to fetch %s ratings from Simkl: %s", list_key, exc)
            if strict:
                raise
            continue
        if not isinstance(data, dict):
            continue
        for row in data.get(list_key) or []:
            media = row.get(media_key) if isinstance(row, dict) else None
            if not isinstance(media, dict):
                continue
            kind = "movie" if row.get("anime_type") == "movie" else media_key
            items.append({"type": kind, "ids": media.get("ids") or {}, "rating": row.get("user_rating") or None})
    return items


def _same_type(plex_item, kind: str) -> bool:
    """Movies only match movies. Shows and anime only match shows."""
    plex_kind = getattr(plex_item, "type", None)
    return isinstance(plex_kind, str) and (plex_kind == "movie") == (kind == "movie")


def _plex_user_rating(item) -> Optional[float]:
    value = getattr(item, "userRating", None)
    return float(value) if isinstance(value, (int, float)) and value else None


def apply_simkl_ratings(
    plex,
    headers,
    ratings: Optional[List[dict]] = None,
    *,
    keep_plex: bool = False,
    only_differing: bool = False,
) -> bool:
    """Apply ratings from Simkl to matching Plex items.

    ``keep_plex`` leaves items that Plex already rates alone.
    ``only_differing`` skips items whose Plex rating already matches.
    Returns ``False`` if Simkl or the Plex library could not be read, or a rating
    could not be written, so the caller can try again.
    """
    if ratings is None:
        try:
            ratings = fetch_simkl_ratings(headers, strict=True)
        except Exception:  # noqa: BLE001
            return False
    try:
        library = refresh_guid_index(plex)
    except Exception as exc:  # noqa: BLE001
        logger.error("Could not read the Plex library, the ratings import will run again: %s", exc)
        return False
    if not library:
        logger.warning("The Plex library has no movies or shows to rate, the ratings import will run again")
        return False
    count = 0
    failed = 0
    for item in ratings:
        ids = item.get("ids", {})
        rating = item.get("rating")
        if not rating:
            continue

        guids = [f"{key}://{ids[key]}" for key in ("imdb", "tmdb", "tvdb", "anidb") if ids.get(key)]
        plex_item = next(
            (i for i in (find_item_by_guid(plex, g) for g in guids) if i and _same_type(i, item["type"])),
            None,
        )
        if not plex_item:
            continue

        current = _plex_user_rating(plex_item)
        if keep_plex and current is not None:
            continue
        if only_differing and current == float(rating):
            continue

        try:
            plex_item.rate(float(rating))
            count += 1
        except Exception as exc:  # noqa: BLE001
            failed += 1
            logger.debug("Failed to rate item %s: %s", guids[0], exc)

    if count:
        logger.info("Applied %d ratings from Simkl to Plex", count)
    if failed:
        logger.warning("Could not rate %d items in Plex, the ratings import will run again", failed)
    return not failed


def _push_ratings(plex, headers, simkl_ratings=None):
    """Push Plex ratings. A failure is logged so the import still runs."""
    try:
        sync_simkl_ratings(plex, headers, simkl_ratings=simkl_ratings)
    except Exception as exc:  # noqa: BLE001
        logger.error("Ratings sync (Plex -> Simkl) failed: %s", exc)


def sync_ratings_both(plex, headers, winner: str, simkl_changed: bool = True):
    """Two-way ratings sync where ``winner`` decides a conflict.

    Simkl wins: Simkl is read first, a Plex rating is not pushed for a title
    Simkl rates differently, and Simkl's rating goes to Plex. Plex wins: Plex
    ratings are pushed and Simkl never overwrites a rating Plex already has.
    A title rated on only one side reaches the other side either way.
    A finished import marks the first full import as done.
    """
    if winner == RATINGS_WINNER_PLEX:
        _push_ratings(plex, headers)
        if simkl_changed and apply_simkl_ratings(plex, headers, keep_plex=True):
            mark_ratings_imported()
        return
    try:
        simkl_ratings = fetch_simkl_ratings(headers, strict=True)
    except Exception:  # noqa: BLE001
        logger.error("Ratings sync skipped: Simkl ratings could not be read")
        return
    _push_ratings(plex, headers, simkl_ratings)
    if apply_simkl_ratings(plex, headers, simkl_ratings, only_differing=True):
        mark_ratings_imported()


def ratings_import_pending() -> bool:
    """True until a full ratings import has run on this version."""
    try:
        with open(RATINGS_IMPORT_FILE, "r", encoding="utf-8") as f:
            return json.load(f).get("version", 0) < RATINGS_IMPORT_VERSION
    except Exception:  # noqa: BLE001
        return True


def mark_ratings_imported() -> None:
    try:
        os.makedirs(os.path.dirname(RATINGS_IMPORT_FILE), exist_ok=True)
        with open(RATINGS_IMPORT_FILE, "w", encoding="utf-8") as f:
            json.dump({"version": RATINGS_IMPORT_VERSION}, f)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to save the ratings import marker: %s", exc)
