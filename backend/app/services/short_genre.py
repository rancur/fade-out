"""Decide a Short's genre from evidence, before the LLM writes any words.

Shorts used to let the metadata LLM name the genre "from what it knows of the
artist and track". With no tempo and no store genre to check against, it
called a 174 BPM drum and bass clip "trance". Full mixes have had a better
method since v2.6.4 (``track_genres``); this applies the same evidence to one
clip and then pins the answer, so the description LLM only phrases it.

Evidence, strongest first:

1. Shazam's own genre, when it is specific ("Drum & Bass", not "Dance").
2. An explicit genre phrase in the track TITLE ("(DnB Remix)"). Never the artist.
3. The LLM's answer from ``track_genres.classify_tracks_llm``, which is given
   the artist, title, Shazam's genre and the measured tempo, but only when the
   measured tempo does not contradict it.
4. The tempo-based genre.
5. "electronic" when there is nothing to go on.

When the LLM and the tempo disagree, the tempo wins: a clip measured at 174
BPM is not trance whatever the model remembers about the artist.
"""

import logging
from typing import Any, Dict, Optional

from app.services.genre_utils import _best_genre_for_segment, fold_tempo, keyword_matches
from app.services.track_genres import (
    TRACK_GENRES,
    _title_genre,
    classify_tracks_llm,
    normalize_provider_genre,
    track_key,
)

logger = logging.getLogger(__name__)

FALLBACK_GENRE = "electronic"

# Tempos (folded into 90-180, see ``fold_tempo``) a genre is plausible at,
# allowing for a DJ pitching a track +/-8%. Ambient has no tempo rule.
GENRE_TEMPO_RANGES = {
    "house": (110.0, 136.0),
    "techno": (120.0, 160.0),
    "trance": (122.0, 150.0),
    "drum and bass": (155.0, 180.0),
    "dubstep": (130.0, 155.0),
    "trap": (120.0, 160.0),
    "garage": (120.0, 142.0),
    "breakbeat": (100.0, 160.0),
}

# How each genre is written in a title/description and as hashtags.
GENRE_WORDING = {
    "house": ("house", "#house"),
    "techno": ("techno", "#techno"),
    "trance": ("trance", "#trance"),
    "drum and bass": ("drum and bass (DnB)", "#dnb #drumandbass"),
    "dubstep": ("dubstep", "#dubstep"),
    "trap": ("trap", "#trap"),
    "garage": ("UK garage", "#ukgarage"),
    "breakbeat": ("breakbeat", "#breakbeat"),
    "ambient": ("ambient", "#ambient"),
    FALLBACK_GENRE: ("electronic", "#electronicmusic"),
}

# Words that name each genre in generated text, for the conflict check.
GENRE_MENTIONS = {
    "house": ("house",),
    "techno": ("techno",),
    "trance": ("trance", "#trance"),
    "drum and bass": ("drum and bass", "drum & bass", "drum n bass", "dnb", "d&b",
                      "#dnb", "#drumandbass"),
    "dubstep": ("dubstep", "#dubstep"),
    "trap": ("trap", "#trap"),
    "garage": ("garage", "ukg", "#ukgarage"),
    "breakbeat": ("breakbeat", "#breakbeat"),
    "ambient": ("ambient", "#ambient"),
}


def tempo_consistent(genre: Optional[str], bpm: Optional[float]) -> bool:
    """True when a measured tempo is plausible for ``genre`` (or says nothing).

    The beat tracker can report half, double or 2:3 of the real tempo. Half and
    double are folded away; 2:3 is allowed one way only, for low readings (a
    174 BPM track read as ~116), because allowing it both ways would make any
    tempo fit any genre.
    """
    if not genre or not bpm or bpm <= 0 or genre not in GENRE_TEMPO_RANGES:
        return True
    lo, hi = GENRE_TEMPO_RANGES[genre]
    folded = fold_tempo(bpm)
    if lo <= folded <= hi:
        return True
    if folded < 125.0 and lo <= fold_tempo(folded * 1.5) <= hi:
        return True
    return False


def tempo_genre(bpm: Optional[float]) -> Optional[str]:
    """The tempo-based genre for a clip (same table full mixes use)."""
    if not bpm or bpm <= 0:
        return None
    return _best_genre_for_segment(float(bpm), 2000.0)


def decide_genre(
    *,
    bpm: Optional[float],
    shazam_genre: Optional[str],
    title: Optional[str],
    llm_genre: Optional[str],
) -> Dict[str, Any]:
    """Pick the genre from the evidence. Pure, no I/O.

    Returns ``{"genre", "source", "bpm", "shazam_genre", "llm_genre",
    "tempo_genre"}``; ``source`` says which piece of evidence won.
    """
    folded = round(fold_tempo(float(bpm)), 1) if bpm and bpm > 0 else None
    by_tempo = tempo_genre(bpm)
    out = {
        "bpm": folded,
        "shazam_genre": shazam_genre,
        "llm_genre": llm_genre,
        "tempo_genre": by_tempo,
    }

    from_shazam = normalize_provider_genre(shazam_genre)
    if from_shazam:
        return {**out, "genre": from_shazam, "source": "shazam"}

    from_title = _title_genre(title or "")
    if from_title:
        return {**out, "genre": from_title, "source": "title"}

    llm = llm_genre if llm_genre in TRACK_GENRES else None
    if llm and tempo_consistent(llm, bpm):
        return {**out, "genre": llm, "source": "llm"}

    if by_tempo:
        source = f"tempo (overrode llm {llm})" if llm else "tempo"
        return {**out, "genre": by_tempo, "source": source}

    return {**out, "genre": FALLBACK_GENRE, "source": "none"}


async def resolve_short_genre(
    artist: Optional[str],
    title: Optional[str],
    shazam_genre: Optional[str],
    bpm: Optional[float],
    duration: float,
    db_settings_json: Optional[Dict[str, Any]] = None,
    generator=None,
) -> Dict[str, Any]:
    """Genre for one clip. Never raises for a provider problem.

    The LLM is only asked when a track was identified and no stronger evidence
    (Shazam's specific genre, a title label) already settles it.
    """
    llm_genre: Optional[str] = None
    needs_llm = (
        artist and title
        and not normalize_provider_genre(shazam_genre)
        and not _title_genre(title or "")
    )
    if needs_llm:
        key = track_key(artist, title)
        try:
            answers = await classify_tracks_llm(
                [{"artist": artist, "title": title, "timestamp_seconds": 0.0}],
                [{"timestamp_seconds": 0.0, "bpm": bpm}] if bpm else [],
                max(float(duration or 0.0), 1.0),
                provider_genres={key: shazam_genre} if shazam_genre else None,
                db_settings_json=db_settings_json,
                generator=generator,
            )
            llm_genre = answers.get(key)
        except Exception as exc:
            logger.warning("Short genre LLM lookup failed, using fallbacks: %s", exc)

    return decide_genre(
        bpm=bpm, shazam_genre=shazam_genre, title=title, llm_genre=llm_genre
    )


def conflicting_genres(text: str, genre: str, ignore: str = "") -> list:
    """Genres other than ``genre`` that ``text`` names.

    ``ignore`` (the track credit) is removed first, so a track called "Trance
    State" does not count as the model calling the clip trance.
    """
    if ignore:
        text = text.replace(ignore, " ")
    found = []
    for other, words in GENRE_MENTIONS.items():
        if other == genre:
            continue
        if any(keyword_matches(text, w) if not w.startswith("#")
               else w in text.lower() for w in words):
            found.append(other)
    return found
