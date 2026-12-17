"""Mix genres come from what was played, weighted by how long it played."""

from types import SimpleNamespace

import pytest

from app.services import track_genres as tg


def _track(ts, artist, title):
    return {"timestamp_seconds": ts, "artist": artist, "title": title}


def _energy(*sections):
    """``(start, end, bpm)`` sections sampled every 75 s, like the analyzer."""
    return [
        {"timestamp_seconds": float(t), "bpm": bpm, "centroid": 2500.0}
        for start, end, bpm in sections
        for t in range(start, end, 75)
    ]


# An hour of house, then one drum and bass act whose NAME has "Jungle" in it.
HOUSE_THEN_JUNGLE = [
    *[_track(i * 300, f"House Act {i}", f"Song {i}") for i in range(12)],
    _track(3600, "Jungle Example", "Closer"),
]
HOUSE_ENERGY = _energy((0, 3600, 124.0), (3600, 4000, 174.0))


class TestShares:
    def test_one_artist_name_cannot_relabel_a_house_set(self):
        shares = tg.genre_shares(HOUSE_THEN_JUNGLE, HOUSE_ENERGY, 4000.0)
        assert tg.genres_from_shares(shares) == ["house", "drum and bass"]
        assert shares["house"] == pytest.approx(0.9)

    def test_artist_words_are_never_genre_evidence(self):
        shares = tg.genre_shares(
            [_track(0, "Dubstep Techno Garage", "Song")],
            _energy((0, 400, 124.0)), 400.0,
        )
        assert list(shares) == ["house"]

    def test_weight_is_time_played_not_track_count(self):
        tracks = [
            _track(0, "A", "Long"), _track(400, "B", "x"),
            _track(460, "C", "y"), _track(520, "D", "z"),
        ]
        genres = {
            tg.track_key("A", "Long"): "house", tg.track_key("B", "x"): "techno",
            tg.track_key("C", "y"): "techno", tg.track_key("D", "z"): "techno",
        }
        shares = tg.genre_shares(tracks, [], 580.0, genres)
        assert list(shares) == ["house", "techno"]

    def test_llm_beats_recognizer_beats_tempo(self):
        tracks = [_track(0, "A", "Song")]
        energy = _energy((0, 400, 124.0))
        key = tg.track_key("A", "Song")
        assert list(tg.genre_shares(
            tracks, energy, 400.0, {key: "trance"}, {key: "Techno"}
        )) == ["trance"]
        assert list(tg.genre_shares(
            tracks, energy, 400.0, None, {key: "Techno"}
        )) == ["techno"]

    def test_vague_recognizer_genre_falls_through_to_tempo(self):
        key = tg.track_key("A", "Song")
        assert list(tg.genre_shares(
            [_track(0, "A", "Song")], _energy((0, 400, 87.0)), 400.0,
            None, {key: "Dance"},
        )) == ["drum and bass"]

    def test_one_track_cannot_speak_for_a_long_gap(self):
        key = tg.track_key("A", "Song")
        shares = tg.genre_shares(
            [_track(0, "A", "Song")], _energy((0, 3600, 124.0)), 3600.0,
            {key: "dubstep"},
        )
        assert list(shares)[0] == "house"
        assert shares["dubstep"] < 0.2

    def test_unidentified_tracks_use_tempo(self):
        assert list(tg.genre_shares(
            [_track(0, "ID", "ID")], _energy((0, 600, 174.0)), 600.0
        )) == ["drum and bass"]

    def test_no_evidence(self):
        assert tg.genre_shares([], [], 0.0) == {}
        assert tg.genres_from_shares({}) == ["electronic"]


class TestGenresFromShares:
    def test_trace_genres_are_dropped(self):
        assert tg.genres_from_shares(
            {"house": 0.93, "drum and bass": 0.07}
        ) == ["house"]

    def test_no_clear_leader_is_open_format(self):
        assert tg.genres_from_shares(
            {"house": 0.35, "dubstep": 0.35, "drum and bass": 0.30}
        ) == ["open format", "house", "dubstep", "drum and bass"]


class TestTitleGenre:
    @pytest.mark.parametrize(("title", "expected"), [
        ("Song (House) [Remix]", "house"),
        ("Song (Techno Remix)", "techno"),
        ("Liquid DnB Roller", "drum and bass"),
        ("Bass Is Kickin'", None),
        ("Jungle Love", None),
        ("It's a Trap", None),
        ("House of the Rising Sun", None),
    ])
    def test_only_explicit_labels_count(self, title, expected):
        assert tg._title_genre(title) == expected


class TestProviderGenre:
    @pytest.mark.parametrize(("value", "expected"), [
        ("Jungle/Drum'n'bass", "drum and bass"), ("House", "house"),
        ("Dance", None), ("Electronic", None), (None, None),
    ])
    def test_mapping(self, value, expected):
        assert tg.normalize_provider_genre(value) == expected


class TestLLM:
    def _patch(self, monkeypatch, reply):
        from app.services.description_generator import DescriptionGenerator

        seen = {}

        async def fake(self, prompt, max_tokens, temperature):
            seen["prompt"] = prompt
            if isinstance(reply, Exception):
                raise reply
            return SimpleNamespace(
                usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1)
            ), reply

        monkeypatch.setattr(DescriptionGenerator, "_create_completion", fake)
        return seen

    async def test_parses_fenced_json_and_drops_non_answers(self, monkeypatch):
        seen = self._patch(
            monkeypatch, '```json\n{"1": "House", "2": "electronic"}\n```'
        )
        out = await tg.classify_tracks_llm(
            [_track(0, "A", "One"), _track(300, "B", "Two")],
            _energy((0, 600, 124.0)), 600.0,
            {tg.track_key("A", "One"): "Dance"},
            db_settings_json={"openai_api_key": "test"},
        )
        assert out == {tg.track_key("A", "One"): "house"}
        assert '"bpm": 124.0' in seen["prompt"]
        assert '"recognizer": "Dance"' in seen["prompt"]

    async def test_llm_failure_still_gives_time_weighted_genres(
        self, monkeypatch, prepared_db
    ):
        from app.config import settings

        monkeypatch.setattr(settings, "OPENAI_API_KEY", "test")
        self._patch(monkeypatch, RuntimeError("429 no credits"))
        out = await tg.resolve_mix_genres(
            HOUSE_THEN_JUNGLE, HOUSE_ENERGY, 4000.0
        )
        assert out["genres"][0] == "house"
        assert out["llm_tracks"] == 0
