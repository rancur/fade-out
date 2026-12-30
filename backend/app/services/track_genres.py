"""Decide a mix's genres from what was actually played, weighted by play time.

Each track on the tracklist gets one genre, each genre gets the seconds its
tracks were on, and the mix's genres are the ones with a real share of the set,
biggest first. No single track, artist name or title word can outvote the rest
of the set: the previous classifier let one artist called "Jungle ..." label a
set that was more than half house as drum and bass.

Evidence for a track, strongest first:

1. The LLM's answer, given the artist, title, the recognizer's genre and the
   tempo measured while the track played (``classify_tracks_llm``).
2. The recognizer's own genre when it is specific. Shazam mostly says "Dance"
   or "Electronic", which says nothing, so those are ignored.
3. An explicit genre phrase in the TITLE ("(UK Garage Mix)"). Never the artist.
4. The tempo-based guess for the minutes the track covers.
"""

import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from app.services.genre_utils import (
    _best_genre_for_segment,
    fold_tempo,
    keyword_matches,
)
from app.services.tracklist_utils import ID_LABEL

logger = logging.getLogger(__name__)

# The genres the rest of the app understands (titles, art, tags, playlists).
# "electronic" is left out on purpose: it describes every track here, so as an
# answer it only dilutes the real genres. An unsure track falls back to tempo.
TRACK_GENRES = (
    "house", "techno", "trance", "drum and bass", "dubstep", "trap",
    "garage", "breakbeat", "ambient",
)

# A genre needs this share of the set to be listed at all.
MIN_GENRE_SHARE = 0.08
# Below this share no genre really leads, so the mix is "open format".
MIN_LEAD_SHARE = 0.40
OPEN_FORMAT = "open format"
MAX_GENRES = 4
# One identified track can only speak for this long. With a sparse tracklist
# the next entry may be an hour away; the rest of the gap goes to tempo.
MAX_TRACK_SECONDS = 480.0

# Provider genre names -> ours. Checked in order, as substrings.
_PROVIDER_GENRES = (
    ("drum'n'bass", "drum and bass"), ("drum & bass", "drum and bass"),
    ("drum and bass", "drum and bass"), ("jungle", "drum and bass"),
    ("dubstep", "dubstep"), ("garage", "garage"), ("trap", "trap"),
    ("break", "breakbeat"), ("trance", "trance"), ("techno", "techno"),
    ("house", "house"), ("ambient", "ambient"), ("downtempo", "ambient"),
)

# Phrases that name a genre outright. Deliberately no lone "bass", "drum",
# "jungle", "trap", "liquid" or "chill": those are ordinary title words.
_TITLE_PHRASES = (
    ("drum and bass", "drum and bass"), ("drum & bass", "drum and bass"),
    ("dnb", "drum and bass"), ("d&b", "drum and bass"),
    ("dubstep", "dubstep"), ("uk garage", "garage"), ("ukg", "garage"),
    ("house mix", "house"), ("house remix", "house"), ("house edit", "house"),
    ("techno mix", "techno"), ("techno remix", "techno"),
    ("trance mix", "trance"), ("trance remix", "trance"),
)

TRACK_GENRE_PROMPT = """\
You are labelling the genre of each track a DJ played. Give every track exactly
one genre from this list:
{vocabulary}

How to decide:
- Use what you know about the artist, the track and especially the remixer.
- Never infer a genre from a word in an artist or track name.
- Deep, tech, bass, progressive, electro and melodic house all count as "house".
- Melodic bass, riddim and other 140-150 BPM bass music count as "dubstep".
- Halftime and neurofunk by drum and bass artists count as "drum and bass".
- "recognizer" is a store genre. "Dance" and "Electronic" there mean unknown.
- "bpm" was measured from the audio. It can be off by half, double or 2:3, and
  the DJ may have pitched the track. What you know about the artist beats it:
  techno by a techno artist is still "techno" at 150. Use it to decide when you
  don't know the track: about 118-130 is usually house, about 165-180 drum and
  bass.
- Pick the closest genre on the list for crossover tracks. Answer "unknown" only
  when you don't know the track and the bpm doesn't settle it.

TRACKS (JSON):
{tracks}

Return ONLY a JSON object mapping each track's "n" to its genre, for example
{{"1": "house", "2": "drum and bass"}}\
"""


def normalize_provider_genre(value: Optional[str]) -> Optional[str]:
    """Map a recognizer/store genre to ours, or None when it is too vague."""
    low = (value or "").strip().lower()
    for needle, genre in _PROVIDER_GENRES:
        if needle in low:
            return genre
    return None


def _title_genre(title: str) -> Optional[str]:
    # "(House) [Remix]": a bracket holding only a genre name is a genre label.
    for inner in re.findall(r"[(\[]([^()\[\]]+)[)\]]", title or ""):
        if inner.strip().lower() in TRACK_GENRES:
            return inner.strip().lower()
    for phrase, genre in _TITLE_PHRASES:
        if keyword_matches(title, phrase):
            return genre
    return None


def track_key(artist: Any, title: Any) -> str:
    return f"{artist or ''}|{title or ''}".strip().lower()


def _spans(
    tracklist: List[Dict[str, Any]], duration: float
) -> List[Dict[str, Any]]:
    """The identified tracks with the window each one speaks for."""
    ordered = sorted(
        tracklist, key=lambda t: float(t.get("timestamp_seconds") or 0.0)
    )
    spans = []
    for i, track in enumerate(ordered):
        start = float(track.get("timestamp_seconds") or 0.0)
        end = (
            float(ordered[i + 1].get("timestamp_seconds") or 0.0)
            if i + 1 < len(ordered) else duration
        )
        end = min(end, start + MAX_TRACK_SECONDS)
        if end <= start or track.get("title") in (None, "", ID_LABEL):
            continue
        spans.append({"track": track, "start": start, "end": end})
    return spans


def _tempo_genre(
    energy_profile: List[Dict[str, Any]], start: float, end: float
) -> Optional[str]:
    """The commonest tempo-based genre among the segments in a window."""
    votes: Dict[str, int] = {}
    for point in energy_profile:
        if start <= float(point.get("timestamp_seconds") or 0.0) < end:
            genre = _best_genre_for_segment(
                float(point.get("bpm") or 0.0),
                float(point.get("centroid") or 2000.0),
            )
            if genre:
                votes[genre] = votes.get(genre, 0) + 1
    return max(votes, key=votes.get) if votes else None


def _median_bpm(
    energy_profile: List[Dict[str, Any]], start: float, end: float
) -> Optional[float]:
    bpms = sorted(
        fold_tempo(float(p["bpm"])) for p in energy_profile
        if p.get("bpm") and start <= float(p.get("timestamp_seconds") or 0.0) < end
    )
    return round(bpms[len(bpms) // 2], 1) if bpms else None


def _span_evidence(
    key: str,
    title: str,
    energy_profile: List[Dict[str, Any]],
    start: float,
    end: float,
    track_genres: Dict[str, str],
    provider_genres: Dict[str, str],
) -> Tuple[Optional[str], str]:
    """The genre for one identified track's window and how sure it is.

    The genre is picked exactly as before (LLM, recognizer, title, tempo).
    The evidence level is what :mod:`multi_genre` needs to decide whether the
    genre may be named in a title: an LLM answer the measured tempo
    contradicts counts as weak, like the tempo itself.
    """
    from app.services.multi_genre import MEDIUM, STRONG, WEAK
    from app.services.short_genre import tempo_consistent

    llm = track_genres.get(key)
    if llm:
        bpm = _median_bpm(energy_profile, start, end)
        return llm, MEDIUM if tempo_consistent(llm, bpm) else WEAK
    provider = normalize_provider_genre(provider_genres.get(key))
    if provider:
        return provider, STRONG
    titled = _title_genre(title)
    if titled:
        return titled, STRONG
    return _tempo_genre(energy_profile, start, end), WEAK


def genre_segments(
    tracklist: List[Dict[str, Any]],
    energy_profile: List[Dict[str, Any]],
    duration: float,
    track_genres: Optional[Dict[str, str]] = None,
    provider_genres: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    """The set cut into stretches: ``{"genre", "seconds", "evidence"}`` each.

    Identified tracks speak for their window (capped at
    :data:`MAX_TRACK_SECONDS`); the rest of the set is tempo, one sample at a
    time, and is always ``weak`` evidence.
    """
    from app.services.multi_genre import WEAK, segment

    track_genres = track_genres or {}
    provider_genres = provider_genres or {}
    out: List[Dict[str, Any]] = []

    spans = _spans(tracklist, duration)
    for span in spans:
        track = span["track"]
        key = track_key(track.get("artist"), track.get("title"))
        genre, evidence = _span_evidence(
            key, str(track.get("title") or ""), energy_profile,
            span["start"], span["end"], track_genres, provider_genres,
        )
        if genre:
            out.append(segment(genre, span["end"] - span["start"], evidence))

    # Stretches no identified track speaks for: tempo, one sample at a time.
    points = sorted(
        energy_profile, key=lambda p: float(p.get("timestamp_seconds") or 0.0)
    )
    for i, point in enumerate(points):
        start = float(point.get("timestamp_seconds") or 0.0)
        if any(s["start"] <= start < s["end"] for s in spans):
            continue
        end = (
            float(points[i + 1].get("timestamp_seconds") or 0.0)
            if i + 1 < len(points) else duration
        )
        later_starts = [s["start"] for s in spans if s["start"] > start]
        genre = _tempo_genre([point], start, start + 1)
        amount = min([end, *later_starts]) - start
        if genre and amount > 0:
            out.append(segment(genre, amount, WEAK))
    return out


def genre_shares(
    tracklist: List[Dict[str, Any]],
    energy_profile: List[Dict[str, Any]],
    duration: float,
    track_genres: Optional[Dict[str, str]] = None,
    provider_genres: Optional[Dict[str, str]] = None,
) -> Dict[str, float]:
    """Share of the set (0-1) each genre was playing, biggest first."""
    seconds: Dict[str, float] = {}
    for seg in genre_segments(
        tracklist, energy_profile, duration, track_genres, provider_genres
    ):
        seconds[seg["genre"]] = seconds.get(seg["genre"], 0.0) + seg["seconds"]
    total = sum(seconds.values())
    if not total:
        return {}
    return {
        g: s / total
        for g, s in sorted(seconds.items(), key=lambda kv: kv[1], reverse=True)
    }


def genres_from_shares(shares: Dict[str, float]) -> List[str]:
    """The genre list to publish. ``[0]`` labels the whole mix."""
    if not shares:
        return ["electronic"]
    ranked = sorted(shares.items(), key=lambda kv: kv[1], reverse=True)
    genres = [g for g, share in ranked if share >= MIN_GENRE_SHARE]
    if ranked[0][1] < MIN_LEAD_SHARE:
        return [OPEN_FORMAT, *genres][:MAX_GENRES]
    return genres[:MAX_GENRES]


async def classify_tracks_llm(
    tracklist: List[Dict[str, Any]],
    energy_profile: List[Dict[str, Any]],
    duration: float,
    provider_genres: Optional[Dict[str, str]] = None,
    db_settings_json: Optional[Dict[str, Any]] = None,
    session=None,
    mix_id: Optional[str] = None,
    generator=None,
) -> Dict[str, str]:
    """Ask the LLM for each track's genre. Returns ``{track_key: genre}``.

    ``generator`` defaults to a DescriptionGenerator for ``db_settings_json``.

    Answers outside :data:`TRACK_GENRES` are dropped, so a bad reply can only
    send a track to the fallbacks. Raises when the call or the JSON fails.
    """
    from app.services.description_generator import DescriptionGenerator

    provider_genres = provider_genres or {}
    spans = _spans(tracklist, duration)
    if not spans:
        return {}

    rows = []
    for n, span in enumerate(spans, start=1):
        track = span["track"]
        key = track_key(track.get("artist"), track.get("title"))
        rows.append({
            "n": n,
            "artist": track.get("artist"),
            "title": track.get("title"),
            "bpm": _median_bpm(energy_profile, span["start"], span["end"]),
            "recognizer": provider_genres.get(key),
        })

    if generator is None:
        generator = DescriptionGenerator(db_settings_json=db_settings_json)
    response, text = await generator._create_completion(
        TRACK_GENRE_PROMPT.format(
            vocabulary=", ".join(TRACK_GENRES),
            tracks=json.dumps(rows, ensure_ascii=False),
        ),
        max_tokens=1500,
        temperature=0.0,
    )
    if session is not None:
        await generator._track_usage(
            session, mix_id, "track_genres",
            response.usage.prompt_tokens, response.usage.completion_tokens,
        )

    match = re.search(r"\{.*\}", text, re.DOTALL)
    answers = json.loads(match.group(0)) if match else {}
    out: Dict[str, str] = {}
    for n, span in enumerate(spans, start=1):
        genre = str(answers.get(str(n)) or "").strip().lower()
        if genre in TRACK_GENRES:
            track = span["track"]
            out[track_key(track.get("artist"), track.get("title"))] = genre
    return out


async def resolve_mix_genres(
    tracklist: List[Dict[str, Any]],
    energy_profile: List[Dict[str, Any]],
    duration: float,
    provider_genres: Optional[Dict[str, str]] = None,
    mix_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Genres for a finished tracklist.

    Returns ``{"genres", "shares", "llm_tracks", "label"}``; ``label`` is the
    :func:`multi_genre.label_genres` decision on how many genres to name.

    Never raises for a provider problem: without the LLM the recognizer, title
    and tempo evidence still give a time-weighted answer.
    """
    track_genres: Dict[str, str] = {}
    try:
        from sqlalchemy import select

        from app.config import settings
        from app.database import async_session_factory
        from app.models import AppSettings

        async with async_session_factory() as session:
            row = (
                await session.execute(select(AppSettings).where(AppSettings.id == 1))
            ).scalar_one_or_none()
            sj = dict((row.settings_json or {}) if row else {})
        if sj.get("openai_api_key") or settings.OPENAI_API_KEY:
            # Nothing is written before the call returns, so sqlite's write
            # lock is only held for the usage row's own commit.
            async with async_session_factory() as session:
                track_genres = await classify_tracks_llm(
                    tracklist, energy_profile, duration, provider_genres,
                    db_settings_json=sj,
                    session=session if mix_id else None,
                    mix_id=mix_id,
                )
                await session.commit()
    except Exception as exc:
        logger.warning("Track genre lookup failed, using fallbacks: %s", exc)

    from app.services.multi_genre import label_genres

    segments = genre_segments(
        tracklist, energy_profile, duration, track_genres, provider_genres
    )
    shares = genre_shares(
        tracklist, energy_profile, duration, track_genres, provider_genres
    )
    genres = genres_from_shares(shares)
    label = label_genres(segments)
    logger.info(
        "Mix genres %s from shares %s; label %s (%s)",
        genres, shares, label["kind"], label["reason"],
    )
    return {
        "genres": genres,
        "shares": {g: round(s, 3) for g, s in shares.items()},
        "llm_tracks": len(track_genres),
        "label": label,
    }
