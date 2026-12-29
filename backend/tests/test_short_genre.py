"""A Short's genre comes from Shazam and the measured tempo, not the LLM's memory.

Regression: a 174 BPM drum and bass clip went out described as trance, because
the metadata prompt told the model to name the genre from what it knew of the
artist and track, and gave it no tempo and no store genre to check against.
"""

import json
import shutil
from types import SimpleNamespace

import numpy as np
import pytest

from app.models import Short
from app.services import short_genre, shorts_pipeline
from app.services.short_genre import (
    conflicting_genres,
    decide_genre,
    resolve_short_genre,
    tempo_consistent,
)
from app.services.shorts_pipeline import ShortsService, generate_short_metadata


class ScriptedGenerator:
    """Returns canned replies in order; records every prompt it was sent."""

    _model = "gpt-4o"

    def __init__(self, replies):
        self.replies = list(replies)
        self.prompts = []

    async def _create_completion(self, prompt, max_tokens, temperature):
        self.prompts.append(prompt)
        reply = self.replies.pop(0) if self.replies else self.last
        self.last = reply
        text = reply if isinstance(reply, str) else json.dumps(reply)
        return SimpleNamespace(
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5)
        ), text


def _meta(title, description, tags):
    return {"title": title, "description": description, "tags": tags}


DNB_META = _meta(
    "This drop hits at 174 🔥 drum and bass live",
    "Four decks, one neuro roller.\nTrack: Current Value - Test Track\n"
    "#shorts #dj #dnb #drumandbass #djset",
    ["drum and bass", "dnb", "dj set", "Current Value"],
)
TRANCE_META = _meta(
    "Euphoric trance moment 🔥",
    "Pure trance energy.\nTrack: Current Value - Test Track\n"
    "#shorts #dj #trance #djset",
    ["trance", "dj set"],
)


class TestDecideGenre:
    def test_dnb_at_174_is_never_trance(self):
        got = decide_genre(
            bpm=174.0, shazam_genre="Electronic", title="Test Track",
            llm_genre="trance",
        )
        assert got["genre"] == "drum and bass"
        assert got["source"] == "tempo (overrode llm trance)"

    def test_half_tempo_reading_still_dnb(self):
        got = decide_genre(bpm=87.0, shazam_genre=None, title="X", llm_genre=None)
        assert got["genre"] == "drum and bass"
        assert got["bpm"] == 174.0

    def test_shazam_specific_genre_beats_the_llm(self):
        got = decide_genre(
            bpm=None, shazam_genre="Drum & Bass", title="X", llm_genre="trance",
        )
        assert (got["genre"], got["source"]) == ("drum and bass", "shazam")

    def test_vague_shazam_genre_is_ignored(self):
        got = decide_genre(bpm=124.0, shazam_genre="Dance", title="X", llm_genre="house")
        assert (got["genre"], got["source"]) == ("house", "llm")

    def test_llm_kept_when_tempo_agrees(self):
        got = decide_genre(bpm=138.0, shazam_genre=None, title="X", llm_genre="trance")
        assert (got["genre"], got["source"]) == ("trance", "llm")

    def test_two_thirds_tempo_reading_does_not_overrule_dnb(self):
        # 174 BPM read as ~116 by the beat tracker.
        got = decide_genre(bpm=116.0, shazam_genre=None, title="X", llm_genre="drum and bass")
        assert got["genre"] == "drum and bass"

    def test_title_label(self):
        got = decide_genre(
            bpm=None, shazam_genre=None, title="Song (DnB Remix)", llm_genre="house",
        )
        assert (got["genre"], got["source"]) == ("drum and bass", "title")

    def test_nothing_to_go_on_is_electronic(self):
        got = decide_genre(bpm=None, shazam_genre=None, title=None, llm_genre=None)
        assert got["genre"] == "electronic"

    def test_tempo_consistent(self):
        assert not tempo_consistent("trance", 174.0)
        assert tempo_consistent("drum and bass", 174.0)
        assert tempo_consistent("techno", None)


class TestConflictCheck:
    def test_flags_other_genre(self):
        assert conflicting_genres("Pure trance energy #trance", "drum and bass") == ["trance"]

    def test_ignores_the_track_credit(self):
        credit = "Artist - Trance State"
        assert conflicting_genres(f"Track: {credit}\n#dnb", "drum and bass", credit) == []

    def test_own_genre_is_fine(self):
        assert conflicting_genres("rolling dnb #drumandbass", "drum and bass") == []


class TestResolveShortGenre:
    async def test_llm_gets_tempo_and_recognizer_genre(self):
        gen = ScriptedGenerator([{"1": "trance"}])
        got = await resolve_short_genre(
            "Current Value", "Test Track", "Electronic", 174.0, 40.0, generator=gen,
        )
        assert got["genre"] == "drum and bass"
        assert got["llm_genre"] == "trance"
        row = json.loads(gen.prompts[0].split("TRACKS (JSON):")[1].split("Return")[0])
        assert row[0]["bpm"] == 174.0
        assert row[0]["recognizer"] == "Electronic"

    async def test_llm_failure_falls_back(self):
        class Broken:
            async def _create_completion(self, *a, **k):
                raise RuntimeError("no credit")

        got = await resolve_short_genre("A", "B", None, 174.0, 40.0, generator=Broken())
        assert got["genre"] == "drum and bass"

    async def test_no_llm_call_when_shazam_settles_it(self):
        gen = ScriptedGenerator([])
        got = await resolve_short_genre("A", "B", "Drum & Bass", None, 40.0, generator=gen)
        assert got["genre"] == "drum and bass"
        assert gen.prompts == []


class TestShortMetadata:
    def _short(self):
        return Short(
            file_path="/watch/shorts/Backtrack 2026-12-27 22-10-00.mp4",
            duration_seconds=40.0,
            track_artist="Current Value",
            track_title="Test Track",
            metadata_json={"audio_signals": {"shazam_genre": "Electronic", "bpm": 174.0}},
        )

    async def test_dnb_clip_is_not_described_as_trance(self, prepared_db, monkeypatch):
        # Genre LLM says trance; first description says trance; retry is DnB.
        gen = ScriptedGenerator([{"1": "trance"}, TRANCE_META, DNB_META])
        monkeypatch.setattr(shorts_pipeline, "get_description_generator", lambda sj: gen)

        meta = await generate_short_metadata(self._short(), [], None, {})

        assert meta["genre"]["genre"] == "drum and bass"
        assert "trance" not in meta["description"].lower()
        assert "trance" not in meta["title"].lower()
        assert "#dnb" in meta["description"]
        # The description prompt was handed the decided genre and the tempo.
        assert 'genre is "drum and bass"' in gen.prompts[1]
        assert "174 BPM" in gen.prompts[1]
        assert "from what you know of the artist" not in gen.prompts[1]

    async def test_model_that_keeps_naming_another_genre_is_rejected(
        self, prepared_db, monkeypatch
    ):
        gen = ScriptedGenerator([{"1": "trance"}, TRANCE_META, TRANCE_META])
        monkeypatch.setattr(shorts_pipeline, "get_description_generator", lambda sj: gen)
        with pytest.raises(RuntimeError, match="kept naming trance"):
            await generate_short_metadata(self._short(), [], None, {})

    async def test_process_short_stores_signals_and_genre(self, prepared_db, monkeypatch):
        from tests.test_shorts_pipeline import _get_short, _make_short

        gen = ScriptedGenerator([{"1": "trance"}, DNB_META])
        monkeypatch.setattr(shorts_pipeline, "get_description_generator", lambda sj: gen)

        async def probe(path):
            return {"duration": 40.0, "width": 1080, "height": 1920}

        async def identify(path, dur):
            return ("Current Value", "Test Track", "Electronic")

        async def tempo(path, dur):
            return 174.0

        monkeypatch.setattr(shorts_pipeline, "ffprobe_clip", probe)
        monkeypatch.setattr(shorts_pipeline, "identify_track", identify)
        monkeypatch.setattr(shorts_pipeline, "measure_clip_tempo", tempo)

        short_id = await _make_short()
        assert await ShortsService().process_short(short_id, auto_upload=False) == "ready"
        short = await _get_short(short_id)
        assert short.metadata_json["audio_signals"] == {
            "shazam_genre": "Electronic", "bpm": 174.0,
        }
        assert short.metadata_json["genre"]["genre"] == "drum and bass"
        assert "trance" not in short.description.lower()


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
async def test_measure_clip_tempo_on_a_174_bpm_click_track(tmp_path):
    import soundfile as sf

    sr = 22050
    seconds = 20
    # A noise floor like real audio; pure digital silence gives the beat
    # tracker nothing to normalise against.
    y = (np.random.default_rng(0).standard_normal(sr * seconds) * 0.001).astype(np.float32)
    beat = int(sr * 60 / 174)
    click = (np.sin(2 * np.pi * 1000 * np.arange(400) / sr) * np.hanning(400)).astype(np.float32)
    for start in range(0, len(y) - 400, beat):
        y[start:start + 400] += click
    path = tmp_path / "clicks.wav"
    sf.write(path, y, sr)

    bpm = await shorts_pipeline.measure_clip_tempo(str(path), float(seconds))
    assert bpm is not None and 165 <= bpm <= 180
    assert short_genre.tempo_genre(bpm) == "drum and bass"
