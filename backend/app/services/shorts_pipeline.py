"""YouTube Shorts pipeline: watch vertical clips, track-ID, optimize, upload.

Will records vertical clips via OBS Backtrack into a Google-Drive-synced
folder mounted READ-ONLY at ``SHORTS_WATCH_PATH`` (files named
``Backtrack YYYY-MM-DD HH-MM-SS.mp4`` with a same-recording ``.mkv`` sibling
that must be ignored). Every new stable ``.mp4``:

1. **Detect** — watchdog + stability polling (same machinery as the mix
   watcher); dedupe by first-10MB MD5 against the ``shorts`` table.
2. **Analyze** — ffprobe for duration/resolution. Must be vertical (h > w)
   and <= ``SHORTS_MAX_DURATION_SECONDS`` (Shorts accept up to 3 minutes
   since 2024-10-15; longer uploads become regular videos). Then Shazam the
   middle of the clip (mirrors ``audio_analyzer``'s segment approach) for a
   track credit — may legitimately come back empty on originals/blends.
3. **Metadata** — LLM generates a hook-first title, a 2-3 line description
   with hashtags, and a tag list, following the Shorts-algorithm playbook
   encoded in ``SHORTS_METADATA_PROMPT`` below.
4. **Upload** — ``videos.insert`` (1600 quota units) through the shared
   ``catalog_yt_quota`` daily ledger, capped at ``SHORTS_DAILY_UPLOAD_CAP``
   per day so the backlog drains a few clips per day, newest recording
   first (fresh clips are timelier for the Shorts algorithm). When the
   cap/budget is hit the short parks as ``queued`` and the periodic drain
   pass picks it up on a later day.

Backlog import: ``scan()`` ingests every not-yet-seen file in the folder.
Because some of the existing clips are already on the channel, the scan runs
a ONE-TO-ONE dedupe pass against catalog mixes with duration <= 185s (synced
YouTube uploads): pairs are scored ``duration_diff + 0.5 * day_diff`` (both
gates required — see the DEDUPE_* constants) and assigned greedily, each
channel video claiming at most one clip and vice versa. A matched clip
becomes ``skipped`` with the existing ``youtube_video_id`` linked (the user
can un-skip to force an upload); a re-scan re-derives the links, so a
better-scoring clip can take a video id from an earlier weaker match.

---------------------------------------------------------------------------
YouTube Shorts algorithm playbook (researched 2026-07) — encoded in the
prompt + post-processing below. Sources:

* riverside.com/blog/youtube-shorts-algorithm — Shorts are first shown to a
  small test audience and ranked on swipe-away rate, watch-through rate,
  engagement and replay rate; the hook in the first seconds decides whether
  distribution expands. Titles must create immediate clarity or curiosity.
* socialync.io/blog/youtube-shorts-algorithm-2026 — retention thresholds:
  ~65% watch-through for sub-30s clips, ~50% for 30-60s; the 25-40s range is
  the algorithm's sweet spot; publish 3-5 Shorts weekly (our default cap of
  3/day drains the backlog well above that floor without flooding).
* hashtagtools.io/blog/youtube-shorts-hashtags-title-vs-description-2026 —
  ~3 relevant hashtags is the 2026 working range; more than 15 hashtags on a
  video makes YouTube ignore ALL of them; #shorts is no longer required for
  classification (that's dimensions + duration) but still links the video
  into the Shorts collection, so keep it.
* howmanywords.app/blog/youtube-character-limits — titles allow 100 chars but
  the Shorts feed/shelf truncates around 40: front-load the hook.
* miraflow.ai/blog/youtube-shorts-best-practices-2026-complete-guide — title
  keywords now matter for the dedicated Shorts search carousel (Jan 2026
  search redesign), so include searchable track/genre terms, not just vibes.
* shortsync.app/resources/youtube-shorts-upload-requirements-2026 — 9:16
  vertical (1080x1920) up to 3 minutes; vertical or square qualifies.
---------------------------------------------------------------------------
"""

import asyncio
import json
import logging
import os
import re
import tempfile
from datetime import date, datetime, time as dt_time, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from shazamio import Shazam
from sqlalchemy import func as sa_func, select
from watchdog.observers import Observer

from app.config import settings
from app.database import async_session_factory
from app.models import AIUsage, AppSettings, BrandSettings, Mix, Short
from app.services import activity_log, app_config
from app.services.description_generator import DescriptionGenerator, price_for_model
from app.services.file_watcher import (
    _compute_file_hash,
    _StabilityTracker,
    _WatchHandler,
)
from app.services.youtube_uploader import YouTubeUploader

logger = logging.getLogger(__name__)

# videos.insert costs 1600 units (YouTube Data API quota table) regardless of
# file size. Tracked in the SAME daily ledger as catalog writes so shorts,
# catalog apply, and playlist organization never collectively blow the budget.
YT_SHORT_UPLOAD_COST = 1600
QUOTA_KEY = "catalog_yt_quota"  # shared with app.services.catalog_apply

LAST_SCAN_KEY = "shorts_last_scan"

# Seconds of audio Shazam gets from the middle of the clip (mirrors the mix
# analyzer's SEGMENT_DURATION; the middle avoids intro stingers/outros).
SHAZAM_CLIP_SECONDS = 12
SHAZAM_TRANSIENT_RETRIES = 2
SHAZAM_RETRY_BACKOFF = 1.5

# Catalog dedupe: a backlog clip counts as "already on the channel" only when
# a catalog mix with a YouTube id matches BOTH gates:
#   * duration within DEDUPE_DURATION_TOLERANCE (absorbs container/rounding
#     differences between the local mp4 and what YouTube reports), AND
#   * |published_at - recording date| within DEDUPE_MAX_DAY_DIFF days (both
#     dates are required — a clip with no parseable recording date or a mix
#     with no published date never dedupe-matches).
# Pair quality is scored ``duration_diff + DEDUPE_DAY_WEIGHT * day_diff``
# (lower = better) and assignment is strictly ONE-TO-ONE: each channel video
# claims at most one clip and vice versa, best score first. The per-clip
# duration±date test alone once matched 52 of 89 backlog clips onto just 3
# distinct video ids (dozens of similar-length Backtrack clips all "matched"
# the same few uploads) — hence the one-to-one greedy assignment.
DEDUPE_DURATION_TOLERANCE = 2.5
DEDUPE_MAX_DAY_DIFF = 5.0
DEDUPE_DAY_WEIGHT = 0.5
# Only mixes at/below this duration are Short-shaped candidates (185 gives 5s
# of slack over the 180s Shorts ceiling for YouTube's rounded durations).
DEDUPE_MAX_MIX_DURATION = 185.0

# A clip whose title could not be generated goes back in the queue and is tried
# again by each drain pass. At the default 30-minute interval this is 3 days.
METADATA_MAX_ATTEMPTS = 144

MIN_SHORT_FILE_BYTES = 1024 * 1024  # 1 MB floor — same rationale as the mix watcher

# "Backtrack 2026-05-14 21-03-22.mp4" -> recording datetime
_FILENAME_DATE_RE = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})[ _](\d{2})-(\d{2})-(\d{2})"
)

# Containers a recording can arrive in, MOST PREFERRED FIRST. OBS writes the
# .mkv during capture and remuxes to .mp4 afterwards, so both can exist for one
# recording. The .mp4 wins: it is the container YouTube accepts, and it is what
# every already-uploaded short was ingested from, so preferring it keeps the
# existing rows stable and costs no remux when OBS already did the work. A .mkv
# is the source only when it is the only copy.
SHORTS_SOURCE_EXTENSIONS: Tuple[str, ...] = (".mp4", ".mkv")

# Containers that must be remuxed before upload. YouTube's accepted formats do
# not include Matroska, and upload_short declares video/mp4.
REMUX_REQUIRED_EXTENSIONS = frozenset({".mkv"})


def recording_stem(path: Any) -> str:
    """The recording's identity: its filename without the container extension.

    Backtrack 2026-06-01 12-00-00.mkv and ....mp4 are one recording.
    Their bytes differ, so the first-10MB hash cannot see that they are the
    same clip — this is what the ingest de-duplication keys on instead.
    """
    return Path(str(path)).stem


def resolve_recording_sources(paths: Iterable[Any]) -> List[Path]:
    """Collapse a folder listing to one source file per recording.

    Groups by :func: and keeps the most preferred container in
    :data:. Files in any other format are dropped.
    Returns the winners sorted by name — the Backtrack filename embeds the
    recording timestamp, so a name sort is a date sort.
    """
    priority = {ext: i for i, ext in enumerate(SHORTS_SOURCE_EXTENSIONS)}
    best: Dict[str, Tuple[int, Path]] = {}
    for raw in paths:
        p = Path(str(raw))
        rank = priority.get(p.suffix.lower())
        if rank is None:
            continue
        stem = recording_stem(p)
        current = best.get(stem)
        if current is None or rank < current[0]:
            best[stem] = (rank, p)
    return sorted((p for _, p in best.values()), key=lambda p: p.name)


async def remux_to_mp4(path: str) -> str:
    """Stream-copy a clip into a temporary .mp4 and return its path.

    No re-encode: the video and audio streams are copied verbatim, so this is
    lossless and takes seconds. The watch folder is mounted read-only, so the
    result goes to a temp file the caller is responsible for deleting.
    """
    tmp = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
    tmp.close()
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-i", path, "-c", "copy", "-movflags", "+faststart", tmp.name,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass
        raise RuntimeError(
            f"remux to mp4 failed for {os.path.basename(path)}: "
            f"{(stderr or b'').decode(errors='replace').strip()[:500]}"
        )
    return tmp.name

VALID_STATUSES = {
    "detected", "analyzing", "ready", "queued",
    "uploading", "uploaded", "failed", "skipped",
}


# ---------------------------------------------------------------------------
# Metadata prompt (see the algorithm playbook + sources in the module docstring)
# ---------------------------------------------------------------------------

SHORTS_METADATA_PROMPT = """\
You write YouTube Shorts metadata for DJ "{brand_name}" — vertical clips of
live DJ sets (desert energy, four decks, genre-fluid electronic music).

Return STRICT JSON only, no code fences, exactly this shape:
{{"title": "...", "description": "...", "tags": ["...", "..."]}}

TITLE RULES (Shorts algorithm):
- Max 80 characters. The Shorts feed truncates titles around 40 characters,
  so the HOOK must live in the first 40 characters — open with curiosity or
  energy, never with the brand name.
- Shorts now rank in YouTube search (dedicated Shorts carousel), so include
  searchable keywords: the track credit "{track_credit_hint}" when one is
  given, and the genre word "{genre_word}".
- Include exactly one fitting emoji.
- No ALL-CAPS spam, no clickbait lies, no hashtags in the title.

DESCRIPTION RULES:
- 2-3 short lines: what's happening in the clip + the track credit line
  ("Track: Artist - Title") when a track is identified.
- End with ONE hashtag line: #shorts #dj {genre_hashtags} plus 2-3 extra
  discoverability hashtags (5-6 hashtags total — never more; past 15
  YouTube ignores them all). #shorts must be included.
- No links or URLs (brand links are appended automatically). No sign-off.

TAGS: 8-12 plain tags (no # prefix): "{genre_word}" genre keywords, "dj
set", "dj mix shorts", track artist/title when identified, brand name.

GENRE: the clip's genre is "{genre}". It was decided from the recognizer's
genre and the measured tempo ({bpm_text}), so it is settled: use it, and never
name, hint at or hashtag any other genre (no trance, techno, house... unless
that IS the genre above).

UNIQUENESS: recent Shorts titles already used — do NOT repeat their
structure or wording:
{recent_titles}

CLIP DATA:
- Recorded: {recorded_at}
- Duration: {duration_seconds:.0f}s vertical clip from a live stream
- Identified track: {track_credit}
- Genre: {genre}

Return ONLY the JSON object.\
"""


def parse_recording_date(file_path: str) -> Optional[datetime]:
    """Parse the recording datetime out of a Backtrack filename, or None."""
    m = _FILENAME_DATE_RE.search(os.path.basename(file_path))
    if not m:
        return None
    try:
        return datetime(*(int(g) for g in m.groups()))
    except ValueError:
        return None


def _mix_published_at(mix: Mix) -> Optional[datetime]:
    """Naive-UTC YouTube published_at from a mix's catalog metadata, or None."""
    raw = (
        ((mix.metadata_json or {}).get("catalog") or {})
        .get("youtube", {})
        .get("published_at")
    )
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).replace(
            tzinfo=None
        )
    except ValueError:
        return None


def _match_score(
    clip_duration: float, recorded_at: Optional[datetime], mix: Mix
) -> Optional[float]:
    """Score a (clip, channel-video) dedupe pair; None = not a valid pair.

    Both gates are required: duration diff <= DEDUPE_DURATION_TOLERANCE and
    |published - recorded| <= DEDUPE_MAX_DAY_DIFF (so both dates must exist).
    Lower score = better match: duration_diff + DEDUPE_DAY_WEIGHT * day_diff.
    """
    if mix.duration_seconds is None:
        return None
    duration_diff = abs(mix.duration_seconds - clip_duration)
    if duration_diff > DEDUPE_DURATION_TOLERANCE:
        return None
    if recorded_at is None:
        return None
    published = _mix_published_at(mix)
    if published is None:
        return None
    day_diff = abs((published - recorded_at).total_seconds()) / 86400.0
    if day_diff > DEDUPE_MAX_DAY_DIFF:
        return None
    return duration_diff + DEDUPE_DAY_WEIGHT * day_diff


# ---------------------------------------------------------------------------
# ffmpeg / ffprobe helpers (monkeypatched in tests)
# ---------------------------------------------------------------------------


async def ffprobe_clip(file_path: str) -> Dict[str, Any]:
    """Return {duration, width, height} for a video file via ffprobe.

    ffmpeg/ffprobe is present in the container image (used elsewhere for
    transcoding). Raises RuntimeError when ffprobe fails.
    """
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", file_path,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(
            f"ffprobe failed for {file_path}: {err.decode(errors='replace')[:500]}"
        )
    data = json.loads(out.decode(errors="replace") or "{}")
    duration = float((data.get("format") or {}).get("duration") or 0.0)
    width = height = 0
    for stream in data.get("streams") or []:
        if stream.get("codec_type") == "video":
            width = int(stream.get("width") or 0)
            height = int(stream.get("height") or 0)
            break
    return {"duration": duration, "width": width, "height": height}


async def _extract_middle_audio(file_path: str, duration: float) -> Optional[str]:
    """Extract SHAZAM_CLIP_SECONDS of mono WAV from the clip's middle.

    Returns a temp-file path (caller unlinks) or None on failure. The source
    is only ever read — the watch mount is read-only by design.
    """
    offset = max(0.0, duration / 2 - SHAZAM_CLIP_SECONDS / 2)
    fd, wav_path = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-v", "error", "-y",
        "-ss", f"{offset:.2f}", "-t", str(SHAZAM_CLIP_SECONDS),
        "-i", file_path, "-vn", "-ac", "1", "-ar", "44100", wav_path,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, err = await proc.communicate()
    if proc.returncode != 0:
        logger.debug(
            "ffmpeg audio extract failed for %s: %s",
            file_path, err.decode(errors="replace")[:300],
        )
        try:
            os.unlink(wav_path)
        except OSError:
            pass
        return None
    return wav_path


async def identify_track(
    file_path: str, duration: float
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Shazam the middle of the clip. Returns (artist, title, genre).

    ``genre`` is Shazam's own primary genre ("Drum & Bass", "Dance"...) and is
    often vague; :mod:`short_genre` decides what to make of it. All three are
    None when nothing was identified.

    Mirrors ``audio_analyzer._shazam_wav``: a clean no-match returns
    immediately; transient errors (rate limit, network) retry with backoff.
    An unidentified clip is a legitimate outcome (originals, deep blends).
    """
    wav_path = await _extract_middle_audio(file_path, duration)
    if wav_path is None:
        return None, None, None
    try:
        result = None
        for attempt in range(SHAZAM_TRANSIENT_RETRIES + 1):
            try:
                result = await Shazam().recognize(wav_path)
                break
            except Exception as exc:
                if attempt < SHAZAM_TRANSIENT_RETRIES:
                    await asyncio.sleep(SHAZAM_RETRY_BACKOFF * (attempt + 1))
                    continue
                logger.debug("Shazam failed for %s after retries: %s", file_path, exc)
                return None, None, None
        matches = (result or {}).get("matches") or []
        track_info = (result or {}).get("track") or {}
        if not matches or not track_info:
            return None, None, None
        genre = (track_info.get("genres") or {}).get("primary")
        return track_info.get("subtitle"), track_info.get("title"), genre
    finally:
        try:
            os.unlink(wav_path)
        except OSError:
            pass


TEMPO_CLIP_SECONDS = 30


def _beat_track(wav_path: str) -> Optional[float]:
    import librosa
    import numpy as np

    y, sr = librosa.load(wav_path, sr=22050, mono=True)
    if len(y) < sr * 4:  # under 4 s of audio says nothing about tempo
        return None
    tempo, _ = librosa.beat.beat_track(y=y, sr=sr)
    bpm = float(np.atleast_1d(tempo)[0])
    return bpm if bpm > 0 else None


async def measure_clip_tempo(file_path: str, duration: float) -> Optional[float]:
    """Measure the clip's tempo (BPM, folded into 90-180), or None.

    Same beat tracker full mixes use (``audio_analyzer``), on up to
    TEMPO_CLIP_SECONDS from the middle of the clip. Never raises: a clip
    without a tempo still gets a genre from the other evidence.
    """
    from app.services.genre_utils import fold_tempo

    seconds = min(float(TEMPO_CLIP_SECONDS), max(float(duration or 0.0), 0.0))
    if seconds < 4:
        return None
    offset = max(0.0, duration / 2 - seconds / 2)
    fd, wav_path = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-v", "error", "-y",
            "-ss", f"{offset:.2f}", "-t", f"{seconds:.2f}",
            "-i", file_path, "-vn", "-ac", "1", "-ar", "22050", wav_path,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, err = await proc.communicate()
        if proc.returncode != 0:
            logger.debug(
                "tempo extract failed for %s: %s",
                file_path, err.decode(errors="replace")[:300],
            )
            return None
        bpm = await asyncio.to_thread(_beat_track, wav_path)
        return round(fold_tempo(bpm), 1) if bpm else None
    except Exception as exc:
        logger.warning("Tempo measurement failed for %s: %s", file_path, exc)
        return None
    finally:
        try:
            os.unlink(wav_path)
        except OSError:
            pass


async def collect_audio_signals(file_path: str, duration: float) -> Dict[str, Any]:
    """Track ID + tempo for one clip: {artist, title, shazam_genre, bpm}.

    Accepts the older two-value ``identify_track`` shape too (tests and any
    caller that patches it).
    """
    ident = await identify_track(file_path, duration)
    artist, title = ident[0], ident[1]
    shazam_genre = ident[2] if len(ident) > 2 else None
    bpm = await measure_clip_tempo(file_path, duration)
    return {
        "artist": artist,
        "title": title,
        "shazam_genre": shazam_genre,
        "bpm": bpm,
    }


# ---------------------------------------------------------------------------
# Factory hooks (monkeypatchable in tests)
# ---------------------------------------------------------------------------


def get_youtube_uploader(db_settings_json: Optional[Dict[str, Any]]) -> YouTubeUploader:
    return YouTubeUploader(db_settings_json)


def get_description_generator(
    db_settings_json: Optional[Dict[str, Any]],
) -> DescriptionGenerator:
    return DescriptionGenerator(db_settings_json)


# ---------------------------------------------------------------------------
# Metadata generation + enforcement
# ---------------------------------------------------------------------------


def _strip_code_fences(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _enforce_title(title: str) -> str:
    """Hard 80-char ceiling (YouTube allows 100; the prompt asks for <=80 so
    the visible ~40-char feed window plus keywords never risk truncated
    mid-word garbage)."""
    title = (title or "").strip().strip('"').strip("'")
    if len(title) > 80:
        title = title[:77].rstrip() + "..."
    return title


def _enforce_hashtags(description: str) -> str:
    """Guarantee #shorts is present and cap total hashtags at 15.

    #shorts still links the video into the Shorts collection (classification
    itself is by dimensions+duration), and >15 hashtags makes YouTube ignore
    every hashtag on the video — so trim from the end rather than risk that.
    """
    if not any(
        m.group().lower() == "#shorts" for m in re.finditer(r"#\w+", description)
    ):
        description = (
            description.rstrip()
            + ("\n\n" if description.strip() else "")
            + "#shorts #dj"
        )
    matches = list(re.finditer(r"#\w+", description))
    excess = len(matches) - 15
    if excess > 0:
        # Drop the trailing hashtags, but never #shorts itself.
        removable = [m for m in matches if m.group().lower() != "#shorts"]
        to_remove = sorted(
            (m.start(), m.end()) for m in removable[len(removable) - excess:]
        )
        parts: List[str] = []
        last = 0
        for start, end in to_remove:
            parts.append(description[last:start])
            last = end
        parts.append(description[last:])
        description = re.sub(r"[ \t]{2,}", " ", "".join(parts))
        description = re.sub(r"[ \t]+\n", "\n", description).rstrip()
    return description


async def generate_short_metadata(
    short: Short,
    recent_titles: List[str],
    brand: Optional[BrandSettings],
    db_settings_json: Optional[Dict[str, Any]],
    session=None,
    genre_info: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """LLM-generate {title, description, tags, genre} for a short.

    The genre is decided first from evidence (:mod:`short_genre`: Shazam's
    genre, the measured tempo, then the LLM only where the tempo agrees) and
    handed to the model as settled; output naming another genre is retried
    once and then rejected. Reuses DescriptionGenerator's guarded completion
    call; the brand link block (Twitch/SoundCloud/site/shop) is appended
    deterministically after the model output, same as full-mix descriptions.
    """
    from app.services import short_genre

    if genre_info is None:
        signals = (short.metadata_json or {}).get("audio_signals") or {}
        genre_info = await short_genre.resolve_short_genre(
            short.track_artist,
            short.track_title,
            signals.get("shazam_genre"),
            signals.get("bpm"),
            short.duration_seconds or 0.0,
            db_settings_json=db_settings_json,
            generator=get_description_generator(db_settings_json),
        )
    genre = genre_info.get("genre") or short_genre.FALLBACK_GENRE
    genre_word, genre_hashtags = short_genre.GENRE_WORDING.get(
        genre, short_genre.GENRE_WORDING[short_genre.FALLBACK_GENRE]
    )
    bpm = genre_info.get("bpm")

    track_credit = (
        f"{short.track_artist} - {short.track_title}"
        if short.track_artist and short.track_title
        else "none identified (do not invent one)"
    )
    recorded = parse_recording_date(short.file_path)
    prompt = SHORTS_METADATA_PROMPT.format(
        brand_name=(brand.brand_name if brand and brand.brand_name else settings.BRAND_NAME),
        track_credit_hint=(
            f"{short.track_artist} - {short.track_title}"
            if short.track_artist and short.track_title else "genre keywords"
        ),
        recent_titles=(
            "\n".join(f"- {t}" for t in recent_titles[:20]) if recent_titles else "- (none yet)"
        ),
        recorded_at=recorded.strftime("%Y-%m-%d") if recorded else "unknown",
        duration_seconds=short.duration_seconds or 0.0,
        track_credit=track_credit,
        genre=genre,
        genre_word=genre_word,
        genre_hashtags=genre_hashtags,
        bpm_text=f"about {bpm:.0f} BPM" if bpm else "tempo not measured",
    )

    generator = get_description_generator(db_settings_json)
    credit_text = (
        f"{short.track_artist} - {short.track_title}"
        if short.track_artist and short.track_title else ""
    )
    for attempt in range(2):
        response, text = await generator._create_completion(
            prompt, max_tokens=600, temperature=0.8
        )

        try:
            payload = json.loads(_strip_code_fences(text))
        except (ValueError, TypeError) as exc:
            raise RuntimeError(f"Shorts metadata LLM returned non-JSON: {text[:200]!r}") from exc

        title = _enforce_title(str(payload.get("title") or ""))
        description = str(payload.get("description") or "").strip()
        tags = [str(t).strip() for t in (payload.get("tags") or []) if str(t).strip()][:15]
        if not title or not description:
            raise RuntimeError("Shorts metadata LLM returned empty title/description")

        wrong = short_genre.conflicting_genres(
            f"{title}\n{description}\n{' | '.join(tags)}", genre, ignore=credit_text
        )
        if not wrong:
            break
        logger.warning(
            "Shorts metadata named %s for a %s clip (attempt %d)",
            wrong, genre, attempt + 1,
        )
    else:
        raise RuntimeError(
            f"Shorts metadata kept naming {', '.join(wrong)} for a {genre} clip"
        )

    description = _enforce_hashtags(description)

    # Brand links appended deterministically (never trusted to the model).
    links = (brand.youtube_links if brand and brand.youtube_links else settings.YOUTUBE_LINKS)
    if links:
        description = f"{description}\n\n{links}"
    description = description[:5000]

    # Record token usage/cost (shorts have no mix row; mix_id stays NULL).
    if session is not None and getattr(response, "usage", None) is not None:
        session.add(
            AIUsage(
                mix_id=None,
                provider="openai",
                model=generator._model,
                operation="shorts_metadata",
                input_tokens=response.usage.prompt_tokens,
                output_tokens=response.usage.completion_tokens,
                cost_usd=round(
                    price_for_model(
                        generator._model,
                        response.usage.prompt_tokens,
                        response.usage.completion_tokens,
                    ),
                    6,
                ),
            )
        )

    return {
        "title": title,
        "description": description,
        "tags": tags,
        "genre": genre_info,
    }


# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------


def serialize_short(short: Short) -> Dict[str, Any]:
    return {
        "id": short.id,
        "file_path": short.file_path,
        "filename": os.path.basename(short.file_path or ""),
        "file_hash": short.file_hash,
        "title": short.title,
        "description": short.description,
        "tags": short.tags,
        "track_artist": short.track_artist,
        "track_title": short.track_title,
        "duration_seconds": short.duration_seconds,
        "width": short.width,
        "height": short.height,
        "youtube_video_id": short.youtube_video_id,
        "youtube_url": short.youtube_url,
        "status": short.status,
        "error": short.error,
        "detected_at": short.detected_at.isoformat() if short.detected_at else None,
        "uploaded_at": short.uploaded_at.isoformat() if short.uploaded_at else None,
        "metadata_json": short.metadata_json,
    }


# ---------------------------------------------------------------------------
# The service
# ---------------------------------------------------------------------------


class ShortsService:
    """Watcher + pipeline + quota-aware uploader for YouTube Shorts."""

    def __init__(self, watch_path: Optional[str] = None) -> None:
        self._watch_path = watch_path or settings.SHORTS_WATCH_PATH
        self._observer: Optional[Observer] = None
        self._poll_task: Optional[asyncio.Task] = None
        self._tracker = _StabilityTracker(
            settings.FILE_STABLE_SECONDS, settings.STABILITY_CONFIRMATIONS
        )
        self._running = False
        self._scan_lock = asyncio.Lock()
        self._drain_lock = asyncio.Lock()
        self._last_drain = 0.0

    # ------------------------------------------------------------------
    # Watcher lifecycle
    # ------------------------------------------------------------------

    @property
    def watcher_active(self) -> bool:
        return self._running

    async def start_watcher(self) -> bool:
        """Arm the folder watcher. No-op (False) when disabled or unmounted.

        Only ``.mp4`` is watched — the ``.mkv`` sibling OBS writes for the
        same recording never enters the tracker. Pre-existing files are NOT
        swept on start (the 89-file backlog is imported explicitly via
        ``scan()``); the watcher reacts to new drops only, mirroring
        WATCH_INGEST_EXISTING_ON_START=False semantics.
        """
        if not settings.SHORTS_ENABLED:
            logger.info("Shorts watcher disabled (SHORTS_ENABLED=false)")
            return False
        if not os.path.isdir(self._watch_path):
            logger.info(
                "Shorts watcher not armed: %s does not exist", self._watch_path
            )
            return False

        loop = asyncio.get_running_loop()
        self._observer = Observer()
        self._observer.schedule(
            _WatchHandler(set(SHORTS_SOURCE_EXTENSIONS), "shorts", self._tracker, loop),
            self._watch_path,
            recursive=False,
        )
        self._observer.start()
        self._running = True
        self._poll_task = asyncio.create_task(self._poll_loop())
        logger.info("Shorts watcher started: %s", self._watch_path)
        await activity_log.info(
            "shorts_watcher_started",
            f"Shorts watcher armed on {self._watch_path}",
            platform="youtube",
        )
        return True

    async def stop_watcher(self) -> None:
        self._running = False
        if self._poll_task:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
            self._poll_task = None
        if self._observer:
            self._observer.stop()
            self._observer.join(timeout=5)
            self._observer = None

    async def _poll_loop(self) -> None:
        import time as _time

        while self._running:
            await asyncio.sleep(10)
            try:
                await self._check_stable_files()
            except Exception:  # pragma: no cover - defensive
                logger.exception("Shorts stability check failed")
            # Periodic drain: quota/cap resets daily, so retry queued shorts.
            if _time.time() - self._last_drain >= settings.SHORTS_DRAIN_INTERVAL_SECONDS:
                self._last_drain = _time.time()
                try:
                    await self.drain_queue()
                except Exception:  # pragma: no cover - defensive
                    logger.exception("Shorts drain pass failed")

    async def _check_stable_files(self) -> None:
        for path in list(self._tracker.tracked_paths):
            if not os.path.exists(path):
                self._tracker.remove(path)
                continue
            self._tracker.update(path)
            if not self._tracker.is_stable(path):
                continue
            size = self._tracker.size(path)
            if size is not None and size < MIN_SHORT_FILE_BYTES:
                logger.warning("Skipping undersized shorts file (%s bytes): %s", size, path)
                self._tracker.remove(path)
                continue
            self._tracker.remove(path)
            try:
                short_id = await self.ingest_file(path)
            except Exception:
                logger.exception("Shorts ingest failed for %s", path)
                continue
            if short_id:
                # Process in the background; failures land on the row itself.
                asyncio.create_task(self._process_safe(short_id))

    async def _process_safe(self, short_id: str) -> None:
        try:
            await self.process_short(short_id)
        except Exception:  # pragma: no cover - defensive
            logger.exception("Shorts processing crashed for %s", short_id)

    # ------------------------------------------------------------------
    # Ingest + scan
    # ------------------------------------------------------------------

    async def ingest_file(self, path: str) -> Optional[str]:
        """Create a ``detected`` row for a file, or None when already known.

        Two dedupe keys, because either alone lets a duplicate through:

        * the first-10MB MD5 (same as the mix watcher) catches re-drops and
          renames of identical bytes;
        * the :func: catches the *same recording in a different
          container*. OBS writes the .mkv and remuxes to .mp4, so those two
          files hash differently while being one clip — without this check the
          sibling would become a second row and a duplicate upload.
        """
        file_hash = await asyncio.to_thread(_compute_file_hash, path)
        stem = recording_stem(path)
        async with async_session_factory() as session:
            existing = (
                await session.execute(select(Short).where(Short.file_hash == file_hash))
            ).scalar_one_or_none()
            if existing:
                logger.info("Shorts: already known file %s (hash=%s)", path, file_hash)
                return None
            for row in (
                await session.execute(select(Short).where(Short.file_path.is_not(None)))
            ).scalars():
                if recording_stem(row.file_path) == stem:
                    logger.info(
                        "Shorts: %s is the %s sibling of an already-known recording (%s)",
                        os.path.basename(path), Path(path).suffix,
                        os.path.basename(row.file_path),
                    )
                    return None
            short = Short(
                file_path=path,
                file_hash=file_hash,
                status="detected",
                detected_at=datetime.now(timezone.utc),
            )
            session.add(short)
            await session.commit()
            short_id = short.id
        await activity_log.info(
            "shorts_detected",
            f"New vertical clip detected: {os.path.basename(path)}",
            filename=os.path.basename(path),
            platform="youtube",
        )
        return short_id

    async def scan(self) -> Dict[str, Any]:
        """Backlog import: ingest + process every not-yet-seen clip in the folder.

        Three phases, so the catalog dedupe sees the WHOLE backlog at once:

        1. Ingest + analyze (ffprobe/eligibility) every new file, oldest first
           (the Backtrack filename embeds the recording timestamp, so a name
           sort is a date sort).
        2. One-to-one catalog dedupe across all analyzed clips — including
           previously catalog-skipped rows, whose links are re-derived so a
           better-scoring new clip can claim a video id (the loser re-enters
           the pipeline). Per-clip matching here once linked 52 clips to only
           3 distinct video ids; see :meth:`dedupe_backlog`.
        3. Track-ID + metadata + upload for everything left unmatched.
           Auto-upload respects the daily cap, so a large backlog lands
           mostly ``queued`` and drains over the following days.

        Summary persists in AppSettings.settings_json[LAST_SCAN_KEY].
        """
        async with self._scan_lock:
            summary: Dict[str, Any] = {
                "started_at": datetime.now(timezone.utc).isoformat(),
                "status": "running",
                "files_seen": 0,
                "already_known": 0,
                "ingested": 0,
                "catalog_matched": 0,
                "requeued": 0,
                "errors": [],
            }
            await self._persist_scan_summary(summary)
            await activity_log.info(
                "shorts_scan", f"Shorts backlog scan started on {self._watch_path}",
                platform="youtube",
            )
            try:
                # One source per recording: a .mkv with a remuxed .mp4
                # sibling resolves to the .mp4, so a pair is never seen twice.
                files = resolve_recording_sources(
                    p for p in Path(self._watch_path).iterdir() if p.is_file()
                )
            except OSError as exc:
                summary["status"] = "failed"
                summary["errors"].append(str(exc))
                summary["finished_at"] = datetime.now(timezone.utc).isoformat()
                await self._persist_scan_summary(summary)
                return summary

            # Phase 1: ingest + analyze (no dedupe, no upload yet).
            for f in files:
                summary["files_seen"] += 1
                try:
                    short_id = await self.ingest_file(str(f))
                except Exception as exc:
                    summary["errors"].append(f"{f.name}: {exc}")
                    continue
                if short_id is None:
                    summary["already_known"] += 1
                    continue
                summary["ingested"] += 1
                try:
                    await self._analyze_short(short_id, leave_pending=True)
                except Exception as exc:
                    summary["errors"].append(f"{f.name}: {exc}")
                await self._persist_scan_summary(summary)

            # Phase 2: global one-to-one dedupe against the channel catalog.
            try:
                dedupe = await self.dedupe_backlog()
                summary["catalog_matched"] = dedupe["linked"]
                summary["requeued"] = dedupe["unlinked"]
            except Exception as exc:
                summary["errors"].append(f"dedupe: {exc}")
            await self._persist_scan_summary(summary)

            # Phase 3: finish every analyzed-but-unmatched clip (status
            # ``detected`` with probe data), oldest first — including rows a
            # better clip just unlinked in phase 2.
            async with async_session_factory() as session:
                pending_ids = (
                    (
                        await session.execute(
                            select(Short.id)
                            .where(
                                Short.status == "detected",
                                Short.duration_seconds.isnot(None),
                            )
                            .order_by(Short.detected_at.asc(), Short.id.asc())
                        )
                    )
                    .scalars()
                    .all()
                )
            for short_id in pending_ids:
                try:
                    await self._finish_short(short_id)
                except Exception as exc:
                    summary["errors"].append(f"{short_id}: {exc}")
                await self._persist_scan_summary(summary)

            summary["status"] = "ok" if not summary["errors"] else "partial"
            summary["finished_at"] = datetime.now(timezone.utc).isoformat()
            await self._persist_scan_summary(summary)
            await activity_log.info(
                "shorts_scan",
                (
                    f"Shorts scan finished: {summary['ingested']} ingested, "
                    f"{summary['already_known']} already known, "
                    f"{summary['catalog_matched']} matched to existing channel "
                    f"uploads, {summary['requeued']} requeued."
                ),
                platform="youtube",
                context=summary,
            )
            return summary

    async def _persist_scan_summary(self, summary: Dict[str, Any]) -> None:
        async with async_session_factory() as session:
            row = (
                await session.execute(select(AppSettings).where(AppSettings.id == 1))
            ).scalar_one_or_none()
            if row is None:
                row = AppSettings(id=1)
                session.add(row)
            merged = dict(row.settings_json or {})
            merged[LAST_SCAN_KEY] = summary
            row.settings_json = merged
            await session.commit()

    # ------------------------------------------------------------------
    # Analyze + metadata
    # ------------------------------------------------------------------

    async def _load_short(self, session, short_id: str) -> Short:
        short = (
            await session.execute(select(Short).where(Short.id == short_id))
        ).scalar_one_or_none()
        if short is None:
            raise RuntimeError(f"Short {short_id} not found")
        return short

    async def process_short(self, short_id: str, auto_upload: bool = True) -> str:
        """Run analyze -> catalog dedupe -> track ID -> metadata -> (upload).

        Returns the resulting status string. This is the single-clip path
        (watcher drops, un-skip); the backlog ``scan()`` runs the same steps
        but batches the dedupe across all clips at once.
        """
        probe = await self._analyze_short(short_id)
        if probe is None:
            # Terminal in analysis (skipped for shape/length, or failed).
            async with async_session_factory() as session:
                short = await self._load_short(session, short_id)
                return short.status

        # Catalog dedupe for one clip: one-to-one is enforced by excluding
        # every video id already claimed by any other short row, so a burst
        # of similar-length clips can never all link the same channel video.
        async with async_session_factory() as session:
            short = await self._load_short(session, short_id)
            matched = await self._match_catalog(session, short)
            if matched is not None:
                short.youtube_video_id = matched.youtube_video_id
                short.youtube_url = matched.youtube_url or (
                    f"https://www.youtube.com/shorts/{matched.youtube_video_id}"
                )
                short.metadata_json = {
                    **(short.metadata_json or {}),
                    "catalog_match": {"mix_id": matched.id, "mix_title": matched.title},
                }
                return await self._skip(
                    session, short,
                    f"already on channel (matched catalog mix '{matched.title}')",
                    event="shorts_skipped",
                )

        return await self._finish_short(short_id, auto_upload=auto_upload)

    async def _analyze_short(
        self, short_id: str, leave_pending: bool = False
    ) -> Optional[Dict[str, Any]]:
        """ffprobe + eligibility gates. Returns the probe dict, or None when
        the clip is terminal (skipped for shape/length, or failed).

        ``leave_pending=True`` (scan phase 1) parks an eligible clip back in
        ``detected`` so the batch dedupe + finish phases pick it up later.

        Session discipline (same pattern as catalog_playlists._save_placement
        and catalog_backfill._backfill_one): sqlite holds its single write
        lock from the first flushed write until COMMIT, so a session is NEVER
        held across the ffprobe subprocess; each phase opens its own
        short-lived session and commits immediately.
        """
        # Claim the row (short session, commit, close).
        async with async_session_factory() as session:
            short = await self._load_short(session, short_id)
            short.status = "analyzing"
            short.error = None
            await session.commit()
            file_path = short.file_path

        # Probe — no session held across the subprocess.
        try:
            probe = await ffprobe_clip(file_path)
        except Exception as exc:
            async with async_session_factory() as session:
                short = await self._load_short(session, short_id)
                await self._fail(session, short, f"ffprobe failed: {exc}")
                return None

        # Store probe results + eligibility gates.
        async with async_session_factory() as session:
            short = await self._load_short(session, short_id)
            short.duration_seconds = probe["duration"]
            short.width = probe["width"]
            short.height = probe["height"]

            # Shorts eligibility: vertical (h > w) and <= 180s. The 3-minute
            # ceiling has applied since 2024-10-15; a longer or landscape file
            # would upload as a regular video, so it is skipped, not failed.
            if probe["height"] <= probe["width"]:
                await self._skip(
                    session, short,
                    f"not vertical ({probe['width']}x{probe['height']})",
                )
                return None
            if probe["duration"] <= 0 or probe["duration"] > settings.SHORTS_MAX_DURATION_SECONDS:
                await self._skip(
                    session, short,
                    f"duration {probe['duration']:.0f}s outside the Shorts limit "
                    f"({settings.SHORTS_MAX_DURATION_SECONDS:.0f}s max)",
                )
                return None

            if leave_pending:
                short.status = "detected"  # analyzed; awaiting dedupe + finish
            await session.commit()
        return probe

    async def _finish_short(self, short_id: str, auto_upload: bool = True) -> str:
        """Track ID + metadata + (upload) for an already-analyzed clip."""
        async with async_session_factory() as session:
            short = await self._load_short(session, short_id)
            short.status = "analyzing"
            await session.commit()
            file_path = short.file_path
            duration = short.duration_seconds or 0.0

        # Track ID + tempo — ffmpeg extract, Shazam, beat tracker with NO
        # session open.
        signals = await collect_audio_signals(file_path, duration)
        artist, title = signals["artist"], signals["title"]

        # Persist track ID, metadata, status, optional upload. The LLM/upload
        # awaits below run with all prior writes committed (only a WAL-safe
        # read transaction may be open across them).
        async with async_session_factory() as session:
            short = await self._load_short(session, short_id)
            short.track_artist = artist
            short.track_title = title
            short.metadata_json = {
                **(short.metadata_json or {}),
                "audio_signals": {
                    "shazam_genre": signals["shazam_genre"],
                    "bpm": signals["bpm"],
                },
            }
            await session.commit()

            try:
                await self._generate_metadata(session, short)
            except Exception as exc:
                return await self._requeue_metadata(session, short, exc)

            short.status = "ready"
            await session.commit()
            await activity_log.info(
                "shorts_ready",
                f"Short ready: {short.title!r}"
                + (f" (track: {artist} - {title})" if artist and title else " (no track ID)"),
                filename=os.path.basename(short.file_path),
                platform="youtube",
            )

            if auto_upload:
                allowed, info = await self._can_upload(session)
                if allowed:
                    await self._upload(session, short)
                else:
                    short.status = "queued"
                    await session.commit()
                    await activity_log.info(
                        "shorts_queued",
                        f"Short queued (daily cap/quota): {short.title!r} — {info}",
                        filename=os.path.basename(short.file_path),
                        platform="youtube",
                    )
            return short.status

    async def _requeue_metadata(self, session, short: Short, exc: Exception) -> str:
        """Queue a clip whose metadata generation failed, so the drain retries.

        The usual causes (no API credit, rate limit, provider outage) clear up
        on their own; nothing re-reads a ``failed`` row, so failing here lost
        the clip. After METADATA_MAX_ATTEMPTS it does fail.
        """
        reason = f"metadata generation failed: {exc}"
        md = dict(short.metadata_json or {})
        attempts = int(md.pop("metadata_attempts", 0)) + 1
        if attempts >= METADATA_MAX_ATTEMPTS:
            short.metadata_json = md or None  # a manual retry starts afresh
            return await self._fail(session, short, reason)
        short.metadata_json = {**md, "metadata_attempts": attempts}
        short.status = "queued"
        short.error = reason[:2000]
        await session.commit()
        await activity_log.warn(
            "shorts_metadata_retry",
            f"Short will be retried ({os.path.basename(short.file_path)}): {reason}",
            filename=os.path.basename(short.file_path),
            platform="youtube",
        )
        return "queued"

    async def _generate_metadata(self, session, short: Short) -> None:
        # Recent titles feed the uniqueness rule so consecutive clips from the
        # same session don't all get the same hook.
        recent = (
            (
                await session.execute(
                    select(Short.title)
                    .where(Short.title.isnot(None), Short.id != short.id)
                    .order_by(Short.detected_at.desc())
                    .limit(20)
                )
            )
            .scalars()
            .all()
        )
        brand = (
            await session.execute(select(BrandSettings).where(BrandSettings.id == 1))
        ).scalar_one_or_none()
        app_row = (
            await session.execute(select(AppSettings).where(AppSettings.id == 1))
        ).scalar_one_or_none()
        sj = dict(app_row.settings_json or {}) if app_row else {}

        meta = await generate_short_metadata(short, list(recent), brand, sj, session)
        short.title = meta["title"]
        short.description = meta["description"]
        short.tags = meta["tags"]
        short.metadata_json = {**(short.metadata_json or {}), "genre": meta["genre"]}
        await session.commit()

    async def _signals_for(self, short_id: str) -> Tuple[Short, Dict[str, Any]]:
        """The clip's audio signals, measured now when they were never stored.

        Clips analysed before the genre fix have a track ID but no tempo or
        Shazam genre. Nothing is written here; no session is held across the
        measurement.
        """
        async with async_session_factory() as session:
            short = await self._load_short(session, short_id)
            session.expunge(short)
        stored = (short.metadata_json or {}).get("audio_signals")
        if stored is not None:
            return short, {
                "artist": short.track_artist,
                "title": short.track_title,
                **stored,
            }
        if not os.path.exists(short.file_path or ""):
            return short, {
                "artist": short.track_artist, "title": short.track_title,
                "shazam_genre": None, "bpm": None,
            }
        fresh = await collect_audio_signals(
            short.file_path, short.duration_seconds or 0.0
        )
        if not (fresh.get("artist") and fresh.get("title")):
            # Keep the stored track ID when the new pass found nothing.
            fresh["artist"], fresh["title"] = short.track_artist, short.track_title
        return short, fresh

    async def preview_metadata(self, short_id: str) -> Dict[str, Any]:
        """What the metadata step would write now, without writing anything.

        Used to review a change before it reaches YouTube. Returns the current
        and proposed title/description/tags and the genre evidence.
        """
        short, signals = await self._signals_for(short_id)
        async with async_session_factory() as session:
            recent = (
                (
                    await session.execute(
                        select(Short.title)
                        .where(Short.title.isnot(None), Short.id != short_id)
                        .order_by(Short.detected_at.desc())
                        .limit(20)
                    )
                )
                .scalars()
                .all()
            )
            brand = (
                await session.execute(select(BrandSettings).where(BrandSettings.id == 1))
            ).scalar_one_or_none()
            app_row = (
                await session.execute(select(AppSettings).where(AppSettings.id == 1))
            ).scalar_one_or_none()
            sj = dict(app_row.settings_json or {}) if app_row else {}
        draft = Short(
            file_path=short.file_path,
            duration_seconds=short.duration_seconds,
            track_artist=signals.get("artist"),
            track_title=signals.get("title"),
            metadata_json={"audio_signals": {
                "shazam_genre": signals.get("shazam_genre"),
                "bpm": signals.get("bpm"),
            }},
        )
        meta = await generate_short_metadata(draft, list(recent), brand, sj, None)
        return {
            "id": short.id,
            "youtube_video_id": short.youtube_video_id,
            "track": {"artist": signals.get("artist"), "title": signals.get("title")},
            "genre": meta["genre"],
            "current": {
                "title": short.title,
                "description": short.description,
                "tags": short.tags,
            },
            "proposed": {
                "title": meta["title"],
                "description": meta["description"],
                "tags": meta["tags"],
            },
        }

    async def regenerate_metadata(self, short_id: str) -> Dict[str, Any]:
        """Re-run the LLM metadata step for an already-analyzed short."""
        short, signals = await self._signals_for(short_id)
        if not (short.metadata_json or {}).get("audio_signals"):
            async with async_session_factory() as session:
                row = await self._load_short(session, short_id)
                row.track_artist = signals.get("artist")
                row.track_title = signals.get("title")
                row.metadata_json = {
                    **(row.metadata_json or {}),
                    "audio_signals": {
                        "shazam_genre": signals.get("shazam_genre"),
                        "bpm": signals.get("bpm"),
                    },
                }
                await session.commit()
        async with async_session_factory() as session:
            short = (
                await session.execute(select(Short).where(Short.id == short_id))
            ).scalar_one_or_none()
            if short is None:
                raise RuntimeError(f"Short {short_id} not found")
            await self._generate_metadata(session, short)
            if short.status in ("failed", "detected", "analyzing"):
                short.status = "ready"
                short.error = None
                await session.commit()
            await activity_log.info(
                "shorts_metadata_regenerated",
                f"Short metadata regenerated: {short.title!r}",
                filename=os.path.basename(short.file_path),
                platform="youtube",
            )
            return serialize_short(short)

    async def _short_shaped_mixes(self, session) -> List[Mix]:
        """Channel uploads that could be Shorts (YouTube id + duration <= 185s)."""
        return list(
            (
                await session.execute(
                    select(Mix).where(
                        Mix.youtube_video_id.isnot(None),
                        Mix.duration_seconds.isnot(None),
                        Mix.duration_seconds <= DEDUPE_MAX_MIX_DURATION,
                    )
                )
            )
            .scalars()
            .all()
        )

    async def _match_catalog(self, session, short: Short) -> Optional[Mix]:
        """Best available catalog match for ONE clip, one-to-one enforced.

        Every video id already held by any other short row — an earlier
        catalog-dedupe link OR one of our own uploads — is off the table, so
        this path can never pile a second clip onto the same channel video.
        Among the remaining candidates the lowest ``_match_score`` wins
        (duration diff + 0.5x day diff; both gates required).
        """
        claimed = set(
            (
                await session.execute(
                    select(Short.youtube_video_id).where(
                        Short.youtube_video_id.isnot(None),
                        Short.id != short.id,
                    )
                )
            )
            .scalars()
            .all()
        )
        recorded_at = parse_recording_date(short.file_path)
        best: Optional[Mix] = None
        best_score: Optional[float] = None
        for mix in await self._short_shaped_mixes(session):
            if mix.youtube_video_id in claimed:
                continue
            score = _match_score(short.duration_seconds or 0.0, recorded_at, mix)
            if score is not None and (best_score is None or score < best_score):
                best, best_score = mix, score
        return best

    async def dedupe_backlog(self) -> Dict[str, int]:
        """Rebuild clip <-> channel-video links, strictly one-to-one.

        Pool: every analyzed clip still awaiting processing (``detected``
        with probe data) plus every previously catalog-skipped clip — the
        latter are re-derived, so a better-scoring clip can claim a video id
        away from an earlier weaker match, and the loser drops back to
        ``detected`` for normal processing.

        Assignment is greedy, best (lowest) score first; ties prefer an
        existing link, then older clips, so re-scans are idempotent. Video
        ids held by shorts OUTSIDE the pool (our own uploads, manual links)
        are never up for grabs. Mirrors catalog_match's never-double-assign
        rule: each video id claims at most one clip and vice versa. (The old
        per-clip match linked 52 of 89 backlog clips to just 3 distinct
        video ids — dozens of similar-length clips matching the same few
        uploads.)
        """
        linked = unlinked = 0
        async with async_session_factory() as session:
            all_shorts = list(
                (await session.execute(select(Short))).scalars().all()
            )

            def _is_catalog_skip(s: Short) -> bool:
                return s.status == "skipped" and bool(
                    (s.metadata_json or {}).get("catalog_match")
                )

            pool = [
                s for s in all_shorts
                if s.duration_seconds is not None
                and (s.status == "detected" or _is_catalog_skip(s))
            ]
            pool_ids = {s.id for s in pool}
            claimed_elsewhere = {
                s.youtube_video_id
                for s in all_shorts
                if s.youtube_video_id and s.id not in pool_ids
            }
            candidates = [
                m for m in await self._short_shaped_mixes(session)
                if m.youtube_video_id not in claimed_elsewhere
            ]

            # All valid (clip, video) pairs, scored. Sort key: score, then
            # keep-existing-link, then clip age/id — deterministic, so a
            # re-scan with unchanged inputs reproduces the same assignment.
            pairs: List[tuple] = []
            for clip in pool:
                recorded_at = parse_recording_date(clip.file_path)
                for mix in candidates:
                    score = _match_score(clip.duration_seconds, recorded_at, mix)
                    if score is None:
                        continue
                    keeps_existing = (
                        0 if clip.youtube_video_id == mix.youtube_video_id else 1
                    )
                    pairs.append(
                        (
                            score,
                            keeps_existing,
                            str(clip.detected_at or ""),
                            clip.id,
                            mix.youtube_video_id,
                            clip,
                            mix,
                        )
                    )
            pairs.sort(key=lambda p: p[:5])

            taken_clips: set = set()
            taken_videos: set = set()
            assignment: Dict[str, Mix] = {}
            for score, _, _, clip_id, video_id, clip, mix in pairs:
                if clip_id in taken_clips or video_id in taken_videos:
                    continue
                taken_clips.add(clip_id)
                taken_videos.add(video_id)
                assignment[clip_id] = mix

            for clip in pool:
                mix = assignment.get(clip.id)
                if mix is not None:
                    clip.status = "skipped"
                    clip.youtube_video_id = mix.youtube_video_id
                    clip.youtube_url = mix.youtube_url or (
                        f"https://www.youtube.com/shorts/{mix.youtube_video_id}"
                    )
                    clip.error = (
                        f"already on channel (matched catalog mix '{mix.title}')"
                    )
                    clip.metadata_json = {
                        **(clip.metadata_json or {}),
                        "catalog_match": {"mix_id": mix.id, "mix_title": mix.title},
                    }
                    linked += 1
                elif _is_catalog_skip(clip):
                    # Lost its link (a better clip claimed the video, or the
                    # old link no longer passes the gates) — back into the
                    # pipeline for normal processing.
                    clip.status = "detected"
                    clip.youtube_video_id = None
                    clip.youtube_url = None
                    clip.error = None
                    md = dict(clip.metadata_json or {})
                    md.pop("catalog_match", None)
                    clip.metadata_json = md or None
                    unlinked += 1
            await session.commit()

        if linked or unlinked:
            await activity_log.info(
                "shorts_dedupe",
                (
                    f"Shorts catalog dedupe: {linked} clips linked one-to-one "
                    f"to existing channel uploads, {unlinked} requeued."
                ),
                platform="youtube",
                context={"linked": linked, "unlinked": unlinked},
            )
        return {"linked": linked, "unlinked": unlinked}

    # ------------------------------------------------------------------
    # Upload + quota
    # ------------------------------------------------------------------

    async def _quota_state(self, session) -> Tuple[int, int, Dict[str, Any]]:
        """Return (used_today, budget, settings_json) from the shared ledger.

        The budget resolves through app_config so a DB-set override is
        honored (same as catalog_apply) — not just the env default.
        """
        row = (
            await session.execute(select(AppSettings).where(AppSettings.id == 1))
        ).scalar_one_or_none()
        sj = dict(row.settings_json or {}) if row else {}
        quota = sj.get(QUOTA_KEY) or {}
        today = date.today().isoformat()
        used = int(quota.get("used", 0)) if quota.get("date") == today else 0
        budget = int(await app_config.resolve("youtube_daily_quota_budget"))
        return used, budget, sj

    async def _uploads_today(self, session) -> int:
        midnight = datetime.combine(date.today(), dt_time.min)
        return (
            await session.execute(
                select(sa_func.count())
                .select_from(Short)
                .where(Short.status == "uploaded", Short.uploaded_at >= midnight)
            )
        ).scalar() or 0

    async def _can_upload(
        self, session, ignore_cap: bool = False
    ) -> Tuple[bool, str]:
        """Cap + shared-quota gate for one more videos.insert (1600 units)."""
        uploaded_today = await self._uploads_today(session)
        daily_cap = int(await app_config.resolve("shorts_daily_upload_cap"))
        if not ignore_cap and uploaded_today >= daily_cap:
            return False, (
                f"daily cap reached ({uploaded_today}/{daily_cap})"
            )
        used, budget, _ = await self._quota_state(session)
        if used + YT_SHORT_UPLOAD_COST > budget:
            return False, f"YouTube quota budget reached ({used}/{budget} units)"
        return True, "ok"

    async def _record_quota(self, session) -> None:
        """Charge one upload (1600 units) to the shared daily ledger.

        A videos.insert consumes quota whether or not it succeeds, so this is
        recorded before the API call — same convention as catalog_apply.
        """
        row = (
            await session.execute(select(AppSettings).where(AppSettings.id == 1))
        ).scalar_one_or_none()
        if row is None:
            row = AppSettings(id=1)
            session.add(row)
        sj = dict(row.settings_json or {})
        quota = sj.get(QUOTA_KEY) or {}
        today = date.today().isoformat()
        used = int(quota.get("used", 0)) if quota.get("date") == today else 0
        sj[QUOTA_KEY] = {"date": today, "used": used + YT_SHORT_UPLOAD_COST}
        row.settings_json = sj
        await session.commit()

    async def _upload(self, session, short: Short) -> None:
        short.status = "uploading"
        await session.commit()
        await activity_log.info(
            "shorts_uploading",
            f"Uploading Short: {short.title!r}",
            filename=os.path.basename(short.file_path),
            platform="youtube",
        )

        await self._record_quota(session)
        _, _, sj = await self._quota_state(session)
        uploader = get_youtube_uploader(sj)

        # YouTube does not accept Matroska and upload_short declares
        # video/mp4, so a .mkv source is stream-copied into a temp .mp4 for
        # the upload only. The watch folder is read-only and the row keeps
        # pointing at the real source file.
        upload_path = short.file_path
        temp_path: Optional[str] = None
        try:
            if Path(short.file_path).suffix.lower() in REMUX_REQUIRED_EXTENSIONS:
                temp_path = await remux_to_mp4(short.file_path)
                upload_path = temp_path
            result = await uploader.upload_short(
                upload_path,
                title=short.title or os.path.basename(short.file_path),
                description=short.description or "",
                tags=list(short.tags or []),
            )
        except Exception as exc:
            short.status = "failed"
            short.error = str(exc)[:2000]
            await session.commit()
            await activity_log.error(
                "shorts_failed",
                f"Short upload failed: {short.title!r} — {exc}",
                filename=os.path.basename(short.file_path),
                platform="youtube",
            )
            return
        finally:
            if temp_path:
                try:
                    os.unlink(temp_path)
                except OSError:  # pragma: no cover - best effort cleanup
                    pass

        short.youtube_video_id = result["video_id"]
        short.youtube_url = result["video_url"]
        short.status = "uploaded"
        short.uploaded_at = datetime.now(timezone.utc)
        short.error = None
        await session.commit()
        await activity_log.info(
            "shorts_uploaded",
            f"Short uploaded: {short.title!r} -> {short.youtube_url}",
            filename=os.path.basename(short.file_path),
            platform="youtube",
            context={"video_id": short.youtube_video_id},
        )

    async def upload_short_by_id(self, short_id: str, manual: bool = False) -> str:
        """Upload one short now. Manual triggers bypass the daily cap (the
        user asked for it) but never the shared quota budget."""
        async with async_session_factory() as session:
            short = (
                await session.execute(select(Short).where(Short.id == short_id))
            ).scalar_one_or_none()
            if short is None:
                raise RuntimeError(f"Short {short_id} not found")
            if short.status in ("uploaded", "uploading"):
                return short.status
            if not short.title or not short.description:
                raise RuntimeError("Short has no metadata yet — analyze/regenerate first")
            allowed, info = await self._can_upload(session, ignore_cap=manual)
            if not allowed:
                short.status = "queued"
                await session.commit()
                await activity_log.info(
                    "shorts_queued",
                    f"Short queued: {short.title!r} — {info}",
                    filename=os.path.basename(short.file_path),
                    platform="youtube",
                )
                return short.status
            await self._upload(session, short)
            return short.status

    @staticmethod
    def _drain_order_key(short: Short) -> Tuple[datetime, str, str]:
        """Sort key approximating the clip's recording moment.

        The Backtrack filename embeds the recording timestamp — the best
        signal the pipeline tracks — with ``detected_at`` (ingest time) as
        the fallback for undated names. Sorted DESCENDING by the drain.
        """
        recorded = parse_recording_date(short.file_path or "")
        if recorded is None:
            recorded = (
                short.detected_at.replace(tzinfo=None)
                if short.detected_at is not None
                else datetime.min
            )
        return (recorded, str(short.detected_at or ""), short.id)

    async def _ensure_queued_metadata(self, short_id: str) -> bool:
        """Metadata gate for the drain: title + description must exist BEFORE
        a queued clip may upload. Returns True when the clip is uploadable.

        A queued row can legitimately lack metadata (e.g. rows requeued by a
        data-repair pass before generation ever ran) — those get the missing
        analyze / track-ID / metadata phases here, reusing the same
        short-session functions as process_short (no lock held across
        ffprobe/Shazam/LLM). When generation fails the clip is parked back in
        ``queued`` with the error recorded — never uploaded raw — so one bad
        clip cannot wedge the drain.
        """
        async with async_session_factory() as session:
            short = await self._load_short(session, short_id)
            if short.title and short.description:
                return True
            needs_probe = short.duration_seconds is None

        if needs_probe:
            probe = await self._analyze_short(short_id)
            if probe is None:
                # Skipped (shape/length) stays terminal; an ffprobe failure
                # goes back to queued (error kept) for a later drain pass.
                async with async_session_factory() as session:
                    short = await self._load_short(session, short_id)
                    if short.status == "failed":
                        short.status = "queued"
                        await session.commit()
                return False

        await self._finish_short(short_id, auto_upload=False)

        async with async_session_factory() as session:
            short = await self._load_short(session, short_id)
            if short.title and short.description:
                short.status = "queued"  # back in line; the drain uploads next
                await session.commit()
                return True
            # Generation failed: _finish_short recorded the error and either
            # left the clip queued for the next drain or gave up on it.
            return False

    async def drain_queue(self) -> Dict[str, Any]:
        """Upload queued shorts, NEWEST RECORDING FIRST, while cap + quota allow.

        Newest-first (Backtrack filename timestamp, ``detected_at`` fallback):
        with a 60+ clip backlog, oldest-first would make a brand-new clip wait
        weeks behind the archive, and recency matters to the Shorts algorithm.

        Every clip passes the metadata gate (:meth:`_ensure_queued_metadata`)
        before uploading — a queued row with no title/description is never
        uploaded raw; missing metadata is generated first, and a generation
        failure leaves that clip queued (error recorded) while the drain
        continues. Steady state this pushes SHORTS_DAILY_UPLOAD_CAP per day
        until the backlog is gone.
        """
        async with self._drain_lock:
            summary = {"uploaded": 0, "remaining": 0}
            async with async_session_factory() as session:
                queued = (
                    (await session.execute(select(Short).where(Short.status == "queued")))
                    .scalars()
                    .all()
                )
                ordered_ids = [
                    s.id
                    for s in sorted(queued, key=self._drain_order_key, reverse=True)
                ]
            for short_id in ordered_ids:
                async with async_session_factory() as session:
                    allowed, _ = await self._can_upload(session)
                if not allowed:
                    break
                if not await self._ensure_queued_metadata(short_id):
                    continue
                async with async_session_factory() as session:
                    short = await self._load_short(session, short_id)
                    if short.status != "queued" or not (
                        short.title and short.description
                    ):
                        continue
                    await self._upload(session, short)
                    if short.status == "uploaded":
                        summary["uploaded"] += 1
            async with async_session_factory() as session:
                summary["remaining"] = (
                    await session.execute(
                        select(sa_func.count())
                        .select_from(Short)
                        .where(Short.status == "queued")
                    )
                ).scalar() or 0
            return summary

    # ------------------------------------------------------------------
    # Stats
    # ------------------------------------------------------------------

    async def stats(self) -> Dict[str, Any]:
        async with async_session_factory() as session:
            uploaded_today = await self._uploads_today(session)
            used, budget, _ = await self._quota_state(session)
            counts_rows = (
                await session.execute(
                    select(Short.status, sa_func.count()).group_by(Short.status)
                )
            ).all()
            counts = {status: n for status, n in counts_rows}
        daily_cap = int(await app_config.resolve("shorts_daily_upload_cap"))
        return {
            "uploaded_today": uploaded_today,
            "daily_cap": daily_cap,
            "cap_reached": uploaded_today >= daily_cap,
            "queued": counts.get("queued", 0),
            "quota_used": used,
            "quota_budget": budget,
            "status_counts": counts,
            "watcher_active": self.watcher_active,
            "watch_path": self._watch_path,
        }

    # ------------------------------------------------------------------
    # Status helpers
    # ------------------------------------------------------------------

    async def _skip(
        self, session, short: Short, reason: str, event: str = "shorts_skipped"
    ) -> str:
        short.status = "skipped"
        short.error = reason
        await session.commit()
        await activity_log.info(
            event,
            f"Short skipped ({reason}): {os.path.basename(short.file_path)}",
            filename=os.path.basename(short.file_path),
            platform="youtube",
        )
        return "skipped"

    async def _fail(self, session, short: Short, reason: str) -> str:
        short.status = "failed"
        short.error = reason[:2000]
        await session.commit()
        await activity_log.error(
            "shorts_failed",
            f"Short failed ({os.path.basename(short.file_path)}): {reason}",
            filename=os.path.basename(short.file_path),
            platform="youtube",
        )
        return "failed"


# ---------------------------------------------------------------------------
# Module singleton
# ---------------------------------------------------------------------------

_service: Optional[ShortsService] = None


def get_shorts_service() -> ShortsService:
    global _service
    if _service is None:
        _service = ShortsService()
    return _service
