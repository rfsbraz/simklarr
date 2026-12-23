"""Tests for Simkl delta sync and the "Group B" additive features.

Covered here (all mocked, no network / Plex required):

Delta sync
    - simkl_utils.get_simkl_last_activities / _save_activities /
      _load_saved_activities / update_saved_activities / has_simkl_category_changed

Group B
    #12 Simkl hold/dropped statuses via all-items helpers
"""

import json
import os
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

# Ensure project root importable
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


# ═══════════════════════════════════════════════════════════════════════════
# Simkl – delta sync
# ═══════════════════════════════════════════════════════════════════════════

FAKE_HEADERS = {"Authorization": "Bearer x", "simkl-api-key": "k"}


def _resp(json_data):
    r = MagicMock()
    r.status_code = 200
    r.content = b"ok"
    r.json.return_value = json_data
    return r


class TestSimklActivities:
    SAMPLE = {
        "all": "2025-10-12T09:03:45Z",
        "movies": {"all": "2025-10-12T09:03:45Z", "rated_at": "2025-10-11T08:00:00Z"},
        "tv_shows": {"all": "2025-10-10T09:03:45Z", "rated_at": "2025-10-09T08:00:00Z"},
    }

    @patch("simkl_utils.simkl_request")
    def test_get_activities_uses_post(self, mock_req):
        from simkl_utils import get_simkl_last_activities
        mock_req.return_value = _resp(self.SAMPLE)
        result = get_simkl_last_activities(FAKE_HEADERS)
        assert result["all"] == self.SAMPLE["all"]
        mock_req.assert_called_once_with("GET", "/sync/activities", FAKE_HEADERS)

    @patch("simkl_utils.simkl_request")
    def test_get_activities_error_returns_none(self, mock_req):
        from simkl_utils import get_simkl_last_activities
        mock_req.side_effect = ConnectionError("boom")
        assert get_simkl_last_activities(FAKE_HEADERS) is None

    def test_save_load_update_roundtrip(self):
        import simkl_utils
        with tempfile.TemporaryDirectory() as tmp:
            fpath = os.path.join(tmp, "simkl_activities.json")
            with patch("simkl_utils.ACTIVITIES_FILE", fpath):
                simkl_utils.update_saved_activities(self.SAMPLE)
                loaded = simkl_utils._load_saved_activities()
                assert loaded["movies"]["rated_at"] == "2025-10-11T08:00:00Z"
                with open(fpath) as f:
                    assert json.load(f)["all"] == self.SAMPLE["all"]

    def test_has_changed_first_run(self):
        from simkl_utils import has_simkl_category_changed
        with patch("simkl_utils._load_saved_activities", return_value={}):
            changed, ts = has_simkl_category_changed("all")
            assert changed is True and ts is None

    def test_has_changed_no_current_fails_open(self):
        from simkl_utils import has_simkl_category_changed
        with patch("simkl_utils._load_saved_activities", return_value=self.SAMPLE):
            changed, ts = has_simkl_category_changed("movies.rated_at")
            assert changed is True
            assert ts == "2025-10-11T08:00:00Z"

    def test_has_changed_true_when_current_newer(self):
        from simkl_utils import has_simkl_category_changed
        current = {"movies": {"rated_at": "2025-12-01T00:00:00Z"}}
        with patch("simkl_utils._load_saved_activities", return_value=self.SAMPLE):
            changed, _ = has_simkl_category_changed("movies.rated_at", current)
            assert changed is True

    def test_has_changed_false_when_unchanged(self):
        from simkl_utils import has_simkl_category_changed
        current = {"movies": {"rated_at": "2025-10-11T08:00:00Z"}}
        with patch("simkl_utils._load_saved_activities", return_value=self.SAMPLE):
            changed, _ = has_simkl_category_changed("movies.rated_at", current)
            assert changed is False


# ═══════════════════════════════════════════════════════════════════════════
# Simkl – all-items + #12 hold/dropped
# ═══════════════════════════════════════════════════════════════════════════

class TestSimklAllItems:
    SAMPLE = {
        "movies": [
            {"movie": {"title": "Inception", "year": 2010, "ids": {"imdb": "tt1375666"}},
             "last_watched_at": "2025-01-15T10:00:00Z", "status": "completed"},
            {"movie": {"title": "Dune", "year": 2021, "ids": {"imdb": "tt1160419"}},
             "status": "dropped"},
        ],
        "shows": [
            {"show": {"title": "Breaking Bad", "ids": {"imdb": "tt0903747"}},
             "status": "hold",
             "seasons": [{"number": 1, "episodes": [
                 {"number": 1, "watched_at": "2025-02-01T12:00:00Z"},
                 {"number": 2, "watched_at": "2025-02-02T12:00:00Z"}]}]},
        ],
    }

    @patch("simkl_utils.simkl_request")
    def test_no_params_base_endpoint(self, mock_req):
        from simkl_utils import get_simkl_all_items
        mock_req.return_value = _resp(self.SAMPLE)
        result = get_simkl_all_items(FAKE_HEADERS)
        assert "movies" in result
        assert mock_req.call_args[0][1] == "/sync/all-items"

    @patch("simkl_utils.simkl_request")
    def test_media_type_and_date_from(self, mock_req):
        from simkl_utils import get_simkl_all_items
        mock_req.return_value = _resp(self.SAMPLE)
        get_simkl_all_items(FAKE_HEADERS, "movies", date_from="2025-01-01T00:00:00Z")
        assert mock_req.call_args[0][1] == "/sync/all-items/movies/"
        assert mock_req.call_args[1]["params"]["date_from"] == "2025-01-01T00:00:00Z"

    @patch("simkl_utils.simkl_request")
    def test_status_endpoint(self, mock_req):
        from simkl_utils import get_simkl_all_items
        mock_req.return_value = _resp(self.SAMPLE)
        get_simkl_all_items(FAKE_HEADERS, "shows", status="dropped")
        assert mock_req.call_args[0][1] == "/sync/all-items/shows/dropped/"

    @patch("simkl_utils.simkl_request")
    def test_extended_and_episode_watched(self, mock_req):
        from simkl_utils import get_simkl_all_items
        mock_req.return_value = _resp(self.SAMPLE)
        get_simkl_all_items(FAKE_HEADERS, extended="full", episode_watched_at=True)
        params = mock_req.call_args[1]["params"]
        assert params["extended"] == "full"
        assert params["episode_watched_at"] == "yes"

    @patch("simkl_utils.simkl_request")
    def test_null_response_returns_empty(self, mock_req):
        from simkl_utils import get_simkl_all_items
        mock_req.return_value = _resp(None)
        assert get_simkl_all_items(FAKE_HEADERS) == {}

    def test_parse_movies_and_episodes(self):
        from simkl_utils import parse_all_items_response
        movies, episodes = parse_all_items_response(self.SAMPLE)
        assert movies["imdb://tt1375666"][0] == "Inception"
        assert movies["imdb://tt1375666"][1] == 2010
        assert len(episodes) == 2
        codes = {v[1] for v in episodes.values()}
        assert codes == {"S01E01", "S01E02"}

    def test_parse_empty(self):
        from simkl_utils import parse_all_items_response
        assert parse_all_items_response({}) == ({}, {})

    @patch("simkl_utils.simkl_request")
    def test_items_by_status_filters(self, mock_req):
        from simkl_utils import get_simkl_items_by_status
        mock_req.return_value = _resp(self.SAMPLE)
        dropped = get_simkl_items_by_status(FAKE_HEADERS, "dropped")
        assert len(dropped["movies"]) == 1
        assert dropped["movies"][0]["movie"]["title"] == "Dune"
        assert dropped["shows"] == []

        mock_req.return_value = _resp(self.SAMPLE)
        held = get_simkl_items_by_status(FAKE_HEADERS, "hold")
        assert len(held["shows"]) == 1
        assert held["movies"] == []

    def test_items_by_status_invalid_raises(self):
        from simkl_utils import get_simkl_items_by_status
        import pytest
        with pytest.raises(ValueError):
            get_simkl_items_by_status(FAKE_HEADERS, "bogus")
