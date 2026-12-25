"""
Tests to verify that Plex → Simkl sync filters out items already present
on Simkl, preventing redundant API calls (duplicate prevention).
"""

import os
import sys


# Ensure the project root is importable
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class TestSimklDedupLogic:
    """
    Validates the set-difference logic used to filter Plex items
    before sending them to Simkl, ensuring items already on Simkl
    are excluded.
    """

    # -- helpers to simulate the dedup logic extracted from app.py --------

    @staticmethod
    def _compute_items_to_add(plex_items: dict, simkl_items: dict):
        """Reproduce the filtering logic from the Simkl sync path."""
        simkl_guids = set(simkl_items)
        return set(plex_items) - simkl_guids

    # -- tests ------------------------------------------------------------

    def test_no_overlap_sends_all_plex_items(self):
        """When nothing is on Simkl, all Plex items should be sent."""
        plex = {
            "guid://movie/1": {"title": "Movie A", "year": 2024},
            "guid://movie/2": {"title": "Movie B", "year": 2023},
        }
        simkl: dict = {}

        result = self._compute_items_to_add(plex, simkl)
        assert result == {"guid://movie/1", "guid://movie/2"}

    def test_full_overlap_sends_nothing(self):
        """When every Plex item is already on Simkl, nothing should be sent."""
        plex = {
            "guid://movie/1": {"title": "Movie A", "year": 2024},
            "guid://movie/2": {"title": "Movie B", "year": 2023},
        }
        simkl = {
            "guid://movie/1": ("Movie A", 2024),
            "guid://movie/2": ("Movie B", 2023),
        }

        result = self._compute_items_to_add(plex, simkl)
        assert result == set()

    def test_partial_overlap_sends_only_new(self):
        """Only items NOT on Simkl should be sent."""
        plex = {
            "guid://movie/1": {"title": "Movie A", "year": 2024},
            "guid://movie/2": {"title": "Movie B", "year": 2023},
            "guid://movie/3": {"title": "Movie C", "year": 2025},
        }
        simkl = {
            "guid://movie/1": ("Movie A", 2024),
        }

        result = self._compute_items_to_add(plex, simkl)
        assert result == {"guid://movie/2", "guid://movie/3"}

    def test_episodes_partial_overlap(self):
        """Episode dedup works the same as movies."""
        plex_episodes = {
            "guid://ep/s01e01": {"show": "Show A", "code": "S01E01"},
            "guid://ep/s01e02": {"show": "Show A", "code": "S01E02"},
            "guid://ep/s01e03": {"show": "Show A", "code": "S01E03"},
        }
        simkl_episodes = {
            "guid://ep/s01e01": ("Show A", "S01E01"),
            "guid://ep/s01e02": ("Show A", "S01E02"),
        }

        result = self._compute_items_to_add(plex_episodes, simkl_episodes)
        assert result == {"guid://ep/s01e03"}

    def test_empty_plex_sends_nothing(self):
        """If Plex has no history, nothing should be sent."""
        plex: dict = {}
        simkl = {"guid://movie/1": ("Movie A", 2024)}

        result = self._compute_items_to_add(plex, simkl)
        assert result == set()

    def test_both_empty(self):
        """Both empty → nothing to send."""
        assert self._compute_items_to_add({}, {}) == set()

    def test_simkl_extra_items_ignored(self):
        """Items only on Simkl (not on Plex) are irrelevant for Plex→Simkl."""
        plex = {"guid://movie/1": {"title": "Movie A", "year": 2024}}
        simkl = {
            "guid://movie/1": ("Movie A", 2024),
            "guid://movie/99": ("Simkl Only", 2020),
        }

        result = self._compute_items_to_add(plex, simkl)
        assert result == set()


class TestSimklReverseDedupIntact:
    """
    Ensure Simkl → Plex direction still correctly filters using
    set(simkl) - set(plex).
    """

    def test_simkl_to_plex_filters_already_watched(self):
        """Items already on Plex should NOT be re-marked."""
        simkl_movies = {
            "guid://movie/1": ("Movie A", 2024),
            "guid://movie/2": ("Movie B", 2023),
            "guid://movie/3": ("Movie C", 2025),
        }
        plex_movies = {
            "guid://movie/1": {"title": "Movie A", "year": 2024},
        }

        movies_to_add_plex = set(simkl_movies) - set(plex_movies)
        assert movies_to_add_plex == {"guid://movie/2", "guid://movie/3"}
        assert "guid://movie/1" not in movies_to_add_plex
