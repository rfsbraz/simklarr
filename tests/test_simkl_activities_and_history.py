"""Unit tests for GET /sync/activities and incremental/sliced history reads."""

import logging
import os
import sys
from unittest.mock import MagicMock, patch

import pytest
import requests

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from simkl_utils import (  # noqa: E402
    get_simkl_history,
    get_simkl_last_activities,
    simkl_history_since,
)

FAKE_HEADERS = {
    "Authorization": "Bearer fake_token",
    "simkl-api-key": "fake_client_id",
}

SAMPLE_ACTIVITIES = {
    "all": "2026-01-15T12:00:00Z",
    "movies": {"all": "2026-01-15T12:00:00Z"},
    "tv_shows": {"all": "2026-01-14T12:00:00Z"},
}


def _ok(payload):
    resp = MagicMock()
    resp.status_code = 200
    resp.content = b"ok"
    resp.json.return_value = payload
    return resp


def _http_error(status, body):
    resp = requests.Response()
    resp.status_code = status
    resp._content = body if isinstance(body, bytes) else body.encode()
    resp.headers["Content-Type"] = "application/json"
    return requests.HTTPError(f"{status} error", response=resp)


def _too_many_episodes():
    return _http_error(
        400,
        '{"error":"max_items","code":400,"message":"Too many episodes"}',
    )


def _movie_item(title, imdb, status="completed", watched="2026-01-02T10:00:00Z"):
    return {
        "status": status,
        "last_watched_at": watched,
        "movie": {"title": title, "year": 2010, "ids": {"imdb": imdb}},
    }


def _show_item(title, imdb, status="watching", season=1, episode=1, watched="2026-02-01T20:00:00Z"):
    return {
        "status": status,
        "show": {"title": title, "ids": {"imdb": imdb}},
        "seasons": [
            {
                "number": season,
                "episodes": [{"number": episode, "watched_at": watched}],
            }
        ],
    }


class TestGetSimklLastActivities:
    @patch("simkl_utils.simkl_request")
    def test_sends_get_sync_activities(self, mock_req):
        mock_req.return_value = _ok(SAMPLE_ACTIVITIES)

        result = get_simkl_last_activities(FAKE_HEADERS)

        assert result == SAMPLE_ACTIVITIES
        mock_req.assert_called_once_with("GET", "/sync/activities", FAKE_HEADERS)

    @patch("simkl_utils.simkl_request")
    def test_http_error_logs_and_returns_none(self, mock_req, caplog):
        mock_req.side_effect = _http_error(401, '{"error":"unauthorized"}')

        with caplog.at_level(logging.ERROR, logger="simkl_utils"):
            result = get_simkl_last_activities(FAKE_HEADERS)

        assert result is None
        assert "GET /sync/activities failed with HTTP 401" in caplog.text
        assert "full pull" in caplog.text

    @patch("simkl_utils.simkl_request")
    def test_non_2xx_response_logs_and_returns_none(self, mock_req, caplog):
        resp = MagicMock()
        resp.status_code = 503
        resp.json.return_value = {"error": "unavailable"}
        mock_req.return_value = resp

        with caplog.at_level(logging.ERROR, logger="simkl_utils"):
            result = get_simkl_last_activities(FAKE_HEADERS)

        assert result is None
        assert "GET /sync/activities returned HTTP 503" in caplog.text
        assert "full pull" in caplog.text

    @patch("simkl_utils.simkl_request")
    def test_request_failure_logs_and_returns_none(self, mock_req, caplog):
        mock_req.side_effect = requests.ConnectionError("network down")

        with caplog.at_level(logging.ERROR, logger="simkl_utils"):
            result = get_simkl_last_activities(FAKE_HEADERS)

        assert result is None
        assert "GET /sync/activities failed" in caplog.text
        assert "network down" in caplog.text
        assert "full pull" in caplog.text

    @patch("simkl_utils.simkl_request")
    def test_unexpected_payload_logs_and_returns_none(self, mock_req, caplog):
        mock_req.return_value = _ok(["not", "a", "dict"])

        with caplog.at_level(logging.WARNING, logger="simkl_utils"):
            result = get_simkl_last_activities(FAKE_HEADERS)

        assert result is None
        assert "Unexpected /sync/activities payload type" in caplog.text
        assert "full pull" in caplog.text


class TestHistoryDateFrom:
    @patch("simkl_utils.simkl_request")
    def test_incremental_read_passes_date_from(self, mock_req):
        mock_req.return_value = _ok({"movies": [], "shows": [], "anime": []})
        stamp = "2026-01-10T00:00:00Z"

        get_simkl_history(FAKE_HEADERS, date_from=stamp)

        mock_req.assert_called_once()
        args, kwargs = mock_req.call_args
        assert args[:2] == ("GET", "/sync/all-items")
        assert kwargs["params"]["date_from"] == stamp
        assert kwargs["params"]["extended"] == "full"
        assert kwargs["params"]["include_all_episodes"] == "yes"

    @patch("simkl_utils.simkl_request")
    def test_full_read_omits_date_from(self, mock_req):
        mock_req.return_value = _ok({"movies": [], "shows": [], "anime": []})

        get_simkl_history(FAKE_HEADERS)

        mock_req.assert_called_once()
        params = mock_req.call_args.kwargs["params"]
        assert "date_from" not in params

    @patch("simkl_utils.simkl_request")
    def test_empty_date_from_is_treated_as_full_read(self, mock_req):
        mock_req.return_value = _ok({})

        get_simkl_history(FAKE_HEADERS, date_from="")

        params = mock_req.call_args.kwargs["params"]
        assert "date_from" not in params

    def test_history_since_prefers_saved_activities_all(self):
        with patch(
            "simkl_utils._load_saved_activities",
            return_value={"all": "2026-01-15T12:00:00Z"},
        ):
            assert simkl_history_since("2026-01-01T00:00:00Z") == "2026-01-15T12:00:00Z"

    def test_history_since_falls_back_when_no_snapshot(self):
        with patch("simkl_utils._load_saved_activities", return_value={}):
            assert simkl_history_since("2026-01-01T00:00:00Z") == "2026-01-01T00:00:00Z"
            assert simkl_history_since(None) is None


class TestHistoryTooManyEpisodes:
    @patch("simkl_utils.simkl_request")
    def test_falls_back_to_type_slices_and_merges(self, mock_req, caplog):
        movie = _movie_item("Inception", "tt1375666")
        show = _show_item("Severance", "tt11280740")
        anime_movie = {
            "status": "completed",
            "last_watched_at": "2026-06-01T10:00:00Z",
            "show": {
                "title": "Your Name",
                "year": 2016,
                "anime_type": "movie",
                "ids": {"anidb": 11829},
            },
        }
        anime_show = _show_item("Death Note", "tt-unused", status="completed")
        anime_show["show"]["ids"] = {"anidb": 4563}

        def fake_request(method, endpoint, headers, **kwargs):
            if endpoint == "/sync/all-items":
                raise _too_many_episodes()
            if endpoint == "/sync/all-items/movies/":
                return _ok({"movies": [movie]})
            if endpoint == "/sync/all-items/shows/":
                return _ok({"shows": [show]})
            if endpoint == "/sync/all-items/anime/":
                return _ok({"anime": [anime_movie, anime_show]})
            raise AssertionError(f"unexpected endpoint {endpoint}")

        mock_req.side_effect = fake_request

        with caplog.at_level(logging.WARNING, logger="simkl_utils"):
            movies, episodes = get_simkl_history(
                FAKE_HEADERS, date_from="2026-01-01T00:00:00Z"
            )

        assert "Too many episodes" in caplog.text
        assert "smaller slices by media type" in caplog.text
        assert movies["imdb://tt1375666"][0] == "Inception"
        assert movies["anidb://11829"][0] == "Your Name"
        titles = sorted(v[0] for v in episodes.values())
        assert titles == ["Death Note", "Severance"]

        endpoints = [call.args[1] for call in mock_req.call_args_list]
        assert endpoints[0] == "/sync/all-items"
        assert endpoints[1:] == [
            "/sync/all-items/movies/",
            "/sync/all-items/shows/",
            "/sync/all-items/anime/",
        ]
        for call in mock_req.call_args_list:
            assert call.kwargs["params"]["date_from"] == "2026-01-01T00:00:00Z"

    @patch("simkl_utils.simkl_request")
    def test_type_slice_falls_back_to_status_slices(self, mock_req, caplog):
        watching = _show_item("Severance", "tt11280740", status="watching")
        completed = _show_item(
            "Andor", "tt9253284", status="completed", episode=2, watched="2026-03-01T20:00:00Z"
        )
        dropped = _show_item("Lost", "tt0411008", status="dropped")

        def fake_request(method, endpoint, headers, **kwargs):
            if endpoint == "/sync/all-items":
                raise _too_many_episodes()
            if endpoint == "/sync/all-items/movies/":
                return _ok({"movies": [_movie_item("Inception", "tt1375666")]})
            if endpoint == "/sync/all-items/shows/":
                raise _too_many_episodes()
            if endpoint == "/sync/all-items/shows/watching/":
                return _ok({"shows": [watching]})
            if endpoint == "/sync/all-items/shows/completed/":
                return _ok({"shows": [completed]})
            if endpoint == "/sync/all-items/shows/dropped/":
                return _ok({"shows": [dropped]})
            if endpoint.startswith("/sync/all-items/shows/"):
                return _ok({"shows": []})
            if endpoint == "/sync/all-items/anime/":
                return _ok({"anime": []})
            raise AssertionError(f"unexpected endpoint {endpoint}")

        mock_req.side_effect = fake_request

        with caplog.at_level(logging.WARNING, logger="simkl_utils"):
            movies, episodes = get_simkl_history(FAKE_HEADERS)

        assert "retrying shows in smaller slices by list status" in caplog.text
        assert "imdb://tt1375666" in movies
        titles = sorted(v[0] for v in episodes.values())
        assert titles == ["Andor", "Severance"]
        endpoints = [call.args[1] for call in mock_req.call_args_list]
        assert "/sync/all-items/shows/watching/" in endpoints
        assert "/sync/all-items/shows/completed/" in endpoints
        assert "/sync/all-items/shows/hold/" in endpoints
        assert "/sync/all-items/shows/plantowatch/" in endpoints
        assert "/sync/all-items/shows/dropped/" in endpoints

    @patch("simkl_utils.simkl_request")
    def test_other_400_is_not_sliced(self, mock_req):
        mock_req.side_effect = _http_error(
            400, '{"error":"bad_request","message":"Invalid date_from"}'
        )

        with pytest.raises(requests.HTTPError):
            get_simkl_history(FAKE_HEADERS, date_from="not-a-date")

        mock_req.assert_called_once()
        assert mock_req.call_args.args[1] == "/sync/all-items"
