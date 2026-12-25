"""The full sync sends the same history to each side as before the diff moved to utils."""

import app
import pytest


@pytest.fixture
def run_sync(monkeypatch):
    sent = {"simkl": None, "plex": None}

    def run(plex_movies, plex_episodes, simkl_movies, simkl_episodes, *, is_owner=True):
        user = {"id": 1, "username": "owner", "is_owner": is_owner, "role": "owner"}
        monkeypatch.setattr(app, "reset_cache", lambda: None)
        monkeypatch.setattr(app, "test_connections", lambda: True)
        monkeypatch.setattr(app, "plex", object())
        monkeypatch.setattr(app, "_plex_connection_ok", True)
        monkeypatch.setattr(app, "load_selected_user", lambda: user)
        monkeypatch.setattr(app, "load_plex_token", lambda: True)
        monkeypatch.setattr(app, "load_simkl_tokens", lambda: True)
        monkeypatch.setattr(app, "get_simkl_last_activities", lambda h: None)
        monkeypatch.setattr(app, "get_plex_account", lambda: object())
        monkeypatch.setattr(app, "load_last_plex_sync", lambda: "2026-01-01T00:00:00Z")
        monkeypatch.setattr(app, "get_simkl_history", lambda h, date_from=None: (simkl_movies, simkl_episodes))
        monkeypatch.setattr(app, "get_selected_user_history", lambda mindate=None: (plex_movies, plex_episodes))
        monkeypatch.setattr(app, "get_show_from_library", lambda plex, title: None)
        monkeypatch.setattr(app, "update_simkl", lambda h, movies, episodes: sent.update(simkl=(movies, episodes)))
        monkeypatch.setattr(app, "update_plex", lambda p, movies, episodes: sent.update(plex=(movies, episodes)))
        monkeypatch.setattr(app, "save_last_plex_sync", lambda ts: None)
        monkeypatch.setattr(app, "update_saved_activities", lambda a: None)
        for flag, value in (("SYNC_WATCHED", True), ("SYNC_RATINGS", False), ("SYNC_WATCHLISTS", False),
                            ("SYNC_COLLECTION", False), ("SYNC_PLAYBACK", False), ("SYNC_LIKED_LISTS", False),
                            ("SYNC_RECOMMENDATIONS", False), ("HISTORY_SYNC_DIRECTION", "both")):
            monkeypatch.setattr(app, flag, value)
        monkeypatch.setenv("SIMKL_ACCESS_TOKEN", "t")
        monkeypatch.setenv("SIMKL_CLIENT_ID", "c")
        app._sync_inner()
        return sent

    return run


def test_each_side_gets_the_titles_and_episodes_it_lacks(run_sync):
    sent = run_sync(
        {"imdb://ttP": {"title": "Plex Film", "year": 2001, "watched_at": "w"}},
        {
            "imdb://ttEpA": {"show": "Plex Show", "code": "S01E01", "watched_at": "w"},
            "imdb://ttEpB": {"show": "Shared Show", "code": "S01E02", "watched_at": "w"},
        },
        {"imdb://ttS": ("Simkl Film", 2002, "w")},
        {
            ("imdb://ttSh", "S01E01"): ("Simkl Show", "S01E01", "w"),
            ("imdb://ttShared", "S01E02"): ("shared show", "s01e02", "w"),
        },
    )
    movies, episodes = sent["simkl"]
    assert [m[0] for m in movies] == ["Plex Film"]
    assert [(e[0], e[1]) for e in episodes] == [("Plex Show", "S01E01")]
    movies, episodes = sent["plex"]
    assert movies == {("Simkl Film", 2002, "imdb://ttS")}
    assert episodes == {("Simkl Show", "S01E01", ("imdb://ttSh", "S01E01"))}


def test_a_managed_user_gets_nothing_from_simkl(run_sync):
    sent = run_sync({}, {}, {"imdb://ttS": ("Simkl Film", 2002, "w")}, {}, is_owner=False)
    assert sent["plex"] is None
