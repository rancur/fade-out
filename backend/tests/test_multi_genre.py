"""A mix is named with several genres only when each one really played."""

from types import SimpleNamespace

import pytest

from app.services import multi_genre as mg
from app.services import track_genres as tg
from app.services.description_generator import (
    TITLE_MAX_CHARS,
    enforce_title_shape,
    genre_in_title,
    resolve_mix_title_genre,
)


def seg(genre, minutes, evidence=mg.STRONG):
    return mg.segment(genre, minutes * 60, evidence)


class TestLabel:
    def test_three_backed_genres_are_named_biggest_first(self):
        label = mg.label_genres([
            seg("house", 30), seg("drum and bass", 45), seg("trance", 25),
        ])
        assert label["kind"] == mg.MULTI
        assert label["genres"] == ["drum and bass", "house", "trance"]
        assert label["confidence"] == "high"
        assert mg.title_term(label) == "Drum & Bass / House / Trance"

    def test_at_most_three_genres(self):
        label = mg.label_genres([
            seg("house", 30), seg("drum and bass", 25),
            seg("trance", 23), seg("techno", 22),
        ])
        assert label["genres"] == ["house", "drum and bass", "trance"]
        assert "techno" in label["reason"]

    def test_a_genre_under_twenty_percent_is_not_named(self):
        label = mg.label_genres([
            seg("house", 70), seg("drum and bass", 19), seg("trance", 11),
        ])
        assert label["kind"] == mg.SINGLE
        assert label["genres"] == ["house"]
        assert mg.title_term(label) is None

    def test_exactly_twenty_percent_counts(self):
        label = mg.label_genres([seg("house", 80), seg("techno", 20)])
        assert label["genres"] == ["house", "techno"]

    def test_tempo_only_genre_is_never_added(self):
        label = mg.label_genres([
            seg("house", 55), seg("drum and bass", 45, mg.WEAK),
        ])
        assert label["kind"] == mg.SINGLE
        assert label["genres"] == ["house"]
        assert "drum and bass" in label["reason"]

    def test_tempo_only_leader_says_nothing_new(self):
        # The biggest share rests on tempo: naming the runners-up would
        # mislabel the set, so the caller keeps today's title.
        label = mg.label_genres([
            seg("house", 45, mg.WEAK), seg("drum and bass", 30),
            seg("trance", 25),
        ])
        assert label["kind"] == mg.UNCERTAIN
        assert label["genres"] == []
        assert label["confidence"] == "low"
        assert mg.title_term(label) is None

    def test_all_tempo_is_uncertain(self):
        label = mg.label_genres([
            seg("drum and bass", 50, mg.WEAK), seg("house", 50, mg.WEAK),
        ])
        assert label["kind"] == mg.UNCERTAIN
        assert "tempo" in label["reason"]

    def test_mostly_backed_genre_still_counts(self):
        label = mg.label_genres([
            seg("house", 30), seg("house", 20, mg.WEAK),
            seg("techno", 15, mg.MEDIUM), seg("techno", 10, mg.WEAK),
            seg("trance", 25, mg.WEAK),
        ])
        assert label["genres"] == ["house", "techno"]
        # techno is backed by the LLM (tempo agrees), not by a store genre
        assert label["confidence"] == "medium"

    def test_no_segments(self):
        label = mg.label_genres([])
        assert label["kind"] == mg.UNCERTAIN and label["genres"] == []

    def test_unknown_evidence_level_is_rejected(self):
        with pytest.raises(ValueError):
            mg.segment("house", 60, "certain")

    def test_breakdown_fractions(self):
        b = mg.breakdown([
            seg("house", 30), seg("house", 10, mg.MEDIUM),
            seg("house", 20, mg.WEAK), seg("techno", 40, mg.WEAK),
        ])
        assert list(b["shares"]) == ["house", "techno"]
        assert b["shares"]["house"] == pytest.approx(0.6)
        assert b["strong"]["house"] == pytest.approx(0.5)
        assert b["supported"]["house"] == pytest.approx(40 / 60)
        assert b["supported"]["techno"] == 0.0


class TestWording:
    def test_text_list(self):
        assert mg.text_list(["drum and bass"]) == "drum and bass"
        assert mg.text_list(["house", "garage"]) == "house and UK garage"
        assert mg.text_list(
            ["drum and bass", "house", "trance"]
        ) == "drum and bass, house and trance"

    def test_hashtags(self):
        assert mg.hashtags(["drum and bass", "house"]) == ["#dnb", "#house"]


class TestTitle:
    LABEL = {"kind": mg.MULTI, "genres": ["drum and bass", "house", "trance"]}

    def test_stored_label_sets_the_keyword(self):
        mix = SimpleNamespace(
            genres=["drum and bass", "house", "trance"],
            metadata_json={"genre_label": self.LABEL},
        )
        assert resolve_mix_title_genre(mix) == "Drum & Bass / House / Trance"

    def test_single_and_uncertain_keep_todays_keyword(self):
        for label in (
            {"kind": mg.SINGLE, "genres": ["house"]},
            {"kind": mg.UNCERTAIN, "genres": []},
            None,
        ):
            mix = SimpleNamespace(
                genres=["open format", "house", "dubstep"],
                metadata_json={"genre_label": label} if label else {},
            )
            assert resolve_mix_title_genre(mix) == "Open Format"

    def test_multi_keyword_is_appended_and_fits(self):
        term = "Drum & Bass / House / Trance"
        title = enforce_title_shape("Mirage Reverberation", term)
        assert title == "Mirage Reverberation | Drum & Bass / House / Trance Mix"
        assert genre_in_title(title, term)
        long = enforce_title_shape("A Very Long Creative Hook That Keeps Going On", term)
        assert len(long) <= TITLE_MAX_CHARS
        assert long.endswith(term) or long.endswith(f"{term} Mix")


def _track(ts, artist, title):
    return {"timestamp_seconds": ts, "artist": artist, "title": title}


def _energy(*sections):
    return [
        {"timestamp_seconds": float(t), "bpm": bpm, "centroid": 2500.0}
        for start, end, bpm in sections
        for t in range(start, end, 75)
    ]


class TestSegments:
    def test_evidence_levels_per_track(self):
        tracks = [
            _track(0, "A", "One"),            # store genre: strong
            _track(400, "B", "Two (DnB Mix)"),  # title label: strong
            _track(800, "C", "Three"),        # LLM, tempo agrees: medium
            _track(1200, "D", "Four"),        # LLM, tempo disagrees: weak
            _track(1600, "E", "Five"),        # tempo only: weak
        ]
        energy = _energy(
            (0, 400, 124.0), (400, 800, 174.0), (800, 1200, 140.0),
            (1200, 1600, 174.0), (1600, 2000, 124.0),
        )
        segs = tg.genre_segments(
            tracks, energy, 2000.0,
            track_genres={
                tg.track_key("C", "Three"): "dubstep",
                tg.track_key("D", "Four"): "trance",
            },
            provider_genres={tg.track_key("A", "One"): "House"},
        )
        got = [(s["genre"], s["evidence"]) for s in segs]
        assert got == [
            ("house", mg.STRONG),
            ("drum and bass", mg.STRONG),
            ("dubstep", mg.MEDIUM),
            ("trance", mg.WEAK),
            ("house", mg.WEAK),
        ]

    def test_shares_unchanged_by_the_refactor(self):
        tracks = [
            *[_track(i * 300, f"House Act {i}", f"Song {i}") for i in range(12)],
            _track(3600, "Jungle Example", "Closer"),
        ]
        energy = _energy((0, 3600, 124.0), (3600, 4000, 174.0))
        shares = tg.genre_shares(tracks, energy, 4000.0)
        assert shares["house"] == pytest.approx(0.9)
        assert sum(s["seconds"] for s in tg.genre_segments(
            tracks, energy, 4000.0
        )) == pytest.approx(4000.0)

    async def test_resolve_returns_a_label(self, monkeypatch, prepared_db):
        from app.config import settings

        monkeypatch.setattr(settings, "OPENAI_API_KEY", "")
        tracks = [
            _track(0, "A", "One (DnB Mix)"), _track(480, "B", "Two (House Mix)"),
            _track(960, "C", "Three (Trance Mix)"),
        ]
        out = await tg.resolve_mix_genres(tracks, [], 1440.0)
        assert out["label"]["kind"] == mg.MULTI
        assert out["label"]["genres"] == ["drum and bass", "house", "trance"]


class TestHandlerWiring:
    def test_store_and_read_label(self):
        from app.services import handlers

        mix = SimpleNamespace(
            genres=["house", "drum and bass", "techno"],
            metadata_json={"catalog": {"x": 1}},
        )
        handlers._store_genre_label(
            mix, {"kind": mg.MULTI, "genres": ["drum and bass", "house"]}
        )
        assert mix.metadata_json["catalog"] == {"x": 1}
        genres, term = handlers._title_genres(mix)
        assert term == "Drum & Bass / House"
        assert genres == ["drum and bass", "house", "techno"]

        handlers._store_genre_label(mix, {})
        assert "genre_label" not in mix.metadata_json
        genres, term = handlers._title_genres(mix)
        assert term is None
        assert genres == ["house", "drum and bass", "techno"]
