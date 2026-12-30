"""Name several genres for a mix when it really has them, and only then.

``track_genres`` already gives each stretch of a set one genre, weighted by
how long it played. A title still named one genre (``genres[0]``), so a set
that was 45% drum and bass, 30% house and 25% trance went out as a
"Drum & Bass Mix", and a set with no clear leader went out as "Open Format".

This module turns those time-weighted segments into a label:

- A genre is named when it played for at least :data:`MIN_LABEL_SHARE` of the
  set AND most of that time is backed by more than the tempo
  (:data:`MIN_SUPPORTED_FRACTION`). Tempo alone can't tell house from techno
  from trance at 128 BPM, or drum and bass from a half-time reading, so it is
  never enough to add a genre to a title.
- Two or more such genres make a multi-genre label, biggest share first, at
  most :data:`MAX_LABEL_GENRES`: "Drum & Bass / House / Trance".
- One such genre is a single-genre mix, labelled as it is today.
- When the biggest genre rests on tempo alone, or nothing qualifies, the
  answer is "uncertain" and nothing new is claimed: the caller keeps today's
  single-genre behaviour. Weak evidence says less, not more.

Evidence strength for a stretch of the set:

- ``strong``: the recognizer's own specific genre, or a genre label in the
  track title.
- ``medium``: the per-track LLM answer when the measured tempo agrees with it.
- ``weak``: the tempo alone, or an LLM answer the tempo contradicts.
"""

from typing import Any, Dict, Iterable, List, Optional

STRONG = "strong"
MEDIUM = "medium"
WEAK = "weak"
EVIDENCE_LEVELS = (STRONG, MEDIUM, WEAK)

# A genre has to have played this long (share of the set) to be named.
MIN_LABEL_SHARE = 0.20
# ...and at least this much of its time must be backed by more than tempo.
MIN_SUPPORTED_FRACTION = 0.5
# Never name more than this many; a fourth genre is noise in a title.
MAX_LABEL_GENRES = 3

MULTI = "multi"
SINGLE = "single"
UNCERTAIN = "uncertain"

# How a genre is written in a title.
TITLE_TERMS: Dict[str, str] = {
    "drum and bass": "Drum & Bass",
    "house": "House",
    "techno": "Techno",
    "trance": "Trance",
    "dubstep": "Dubstep",
    "trap": "Trap",
    "garage": "UK Garage",
    "breakbeat": "Breakbeat",
    "ambient": "Ambient",
}

# How a genre is written in running text and as hashtags (Shorts).
TEXT_TERMS: Dict[str, str] = {
    "drum and bass": "drum and bass",
    "garage": "UK garage",
}
HASHTAGS: Dict[str, str] = {
    "drum and bass": "#dnb",
    "house": "#house",
    "techno": "#techno",
    "trance": "#trance",
    "dubstep": "#dubstep",
    "trap": "#trap",
    "garage": "#ukgarage",
    "breakbeat": "#breakbeat",
    "ambient": "#ambient",
}


def segment(genre: Optional[str], seconds: float, evidence: str) -> Dict[str, Any]:
    """One stretch of a set: its genre, how long it played and how sure."""
    if evidence not in EVIDENCE_LEVELS:
        raise ValueError(f"unknown evidence level {evidence!r}")
    return {"genre": genre, "seconds": float(seconds), "evidence": evidence}


def breakdown(segments: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """Per-genre share of the set and how well each share is backed.

    Returns ``{"shares": {genre: 0-1}, "strong": {genre: 0-1},
    "supported": {genre: 0-1}, "seconds": total}``. ``strong`` and
    ``supported`` are fractions of that genre's own time: ``supported`` counts
    strong + medium evidence. Genres are ordered biggest share first.
    """
    seconds: Dict[str, Dict[str, float]] = {}
    for seg in segments:
        genre, amount = seg.get("genre"), float(seg.get("seconds") or 0.0)
        if not genre or amount <= 0:
            continue
        per = seconds.setdefault(genre, {STRONG: 0.0, MEDIUM: 0.0, WEAK: 0.0})
        per[seg.get("evidence") or WEAK] += amount

    total = sum(sum(v.values()) for v in seconds.values())
    if not total:
        return {"shares": {}, "strong": {}, "supported": {}, "seconds": 0.0}
    ranked = sorted(seconds.items(), key=lambda kv: sum(kv[1].values()), reverse=True)
    shares, strong, supported = {}, {}, {}
    for genre, per in ranked:
        own = sum(per.values())
        shares[genre] = own / total
        strong[genre] = per[STRONG] / own
        supported[genre] = (per[STRONG] + per[MEDIUM]) / own
    return {"shares": shares, "strong": strong, "supported": supported, "seconds": total}


def _qualifies(b: Dict[str, Any], genre: str) -> bool:
    return (
        b["shares"].get(genre, 0.0) >= MIN_LABEL_SHARE
        and b["supported"].get(genre, 0.0) >= MIN_SUPPORTED_FRACTION
    )


def label_genres(segments: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """Decide how many genres a set may be labelled with. Pure, no I/O.

    Returns ``{"kind", "genres", "confidence", "reason", "shares", "strong",
    "supported"}``. ``kind`` is :data:`MULTI`, :data:`SINGLE` or
    :data:`UNCERTAIN`; ``genres`` is what may be named (empty when
    uncertain); ``confidence`` is ``high``, ``medium`` or ``low``.
    """
    b = breakdown(segments)
    shares = b["shares"]
    out = {
        "shares": {g: round(s, 3) for g, s in shares.items()},
        "strong": {g: round(s, 3) for g, s in b["strong"].items()},
        "supported": {g: round(s, 3) for g, s in b["supported"].items()},
    }
    if not shares:
        return {**out, "kind": UNCERTAIN, "genres": [], "confidence": "low",
                "reason": "no genre evidence"}

    top = next(iter(shares))
    if not _qualifies(b, top):
        return {**out, "kind": UNCERTAIN, "genres": [], "confidence": "low",
                "reason": (
                    f"the biggest genre ({top}, {shares[top]:.0%}) rests mostly on "
                    "tempo alone" if shares[top] >= MIN_LABEL_SHARE
                    else "no genre has a real share of the set"
                )}

    named = [g for g in shares if _qualifies(b, g)][:MAX_LABEL_GENRES]
    confidence = (
        "high" if all(b["strong"][g] >= MIN_SUPPORTED_FRACTION for g in named)
        else "medium"
    )
    left_out = [
        g for g in shares
        if g not in named and shares[g] >= MIN_LABEL_SHARE
    ]
    reason = ", ".join(f"{g} {shares[g]:.0%}" for g in named)
    if left_out:
        reason += "; not named (tempo only or over the cap): " + ", ".join(
            f"{g} {shares[g]:.0%}" for g in left_out
        )
    kind = MULTI if len(named) > 1 else SINGLE
    return {**out, "kind": kind, "genres": named, "confidence": confidence,
            "reason": reason}


def title_term(label: Optional[Dict[str, Any]]) -> Optional[str]:
    """"Drum & Bass / House / Trance" for a multi-genre label, else None.

    None means "keep today's single-genre title keyword".
    """
    if not label or label.get("kind") != MULTI:
        return None
    terms = [TITLE_TERMS.get(g, g.title()) for g in label.get("genres") or []]
    return " / ".join(terms) if len(terms) > 1 else None


def text_list(genres: List[str]) -> str:
    """"drum and bass, house and trance" for running text."""
    words = [TEXT_TERMS.get(g, g) for g in genres]
    if len(words) <= 1:
        return "".join(words)
    return ", ".join(words[:-1]) + " and " + words[-1]


def hashtags(genres: List[str]) -> List[str]:
    """One hashtag per genre, in the same order."""
    return [HASHTAGS[g] for g in genres if g in HASHTAGS]
