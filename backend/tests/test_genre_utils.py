"""Tests for word-boundary genre keyword matching (fixes 'bass' over-matching)."""

from app.services.genre_utils import keyword_matches


class TestKeywordMatches:
    def test_whole_word_matches(self):
        assert keyword_matches("Liquid Drum and Bass Anthem", "bass") is True

    def test_substring_does_not_match(self):
        # The whole point: "bassline" must NOT credit drum & bass.
        assert keyword_matches("Deep Bassline Groove", "bass") is False
        assert keyword_matches("Embassy Nights", "bass") is False

    def test_case_insensitive(self):
        assert keyword_matches("TECHNO WAREHOUSE", "techno") is True

    def test_ampersand_keyword(self):
        assert keyword_matches("classic d&b roller", "d&b") is True

    def test_empty_inputs(self):
        assert keyword_matches("", "bass") is False
        assert keyword_matches("bass", "") is False
