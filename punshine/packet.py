"""The packet Punshine reads: subtitled reels and the i+1 roadmap.

Punshine (the language-learning app) shows two things from this project and
nothing else: vertical reels of videos with their subtitles, and the roadmap.
It reads them from one static file built here, offline, because everything
expensive -- the analysis, the alignment, the walk -- is Python and has no
place in a Cloudflare Worker. Punshine only marks what its learner already
knows, from its own progress, and sorts by it.

So the packet carries units by kind and key, never anything about a reader.
It is built from the corpus and a stored plan; the reader schemas are not
read for it, except the decisions that hide a video or a channel, which make
the packet smaller and never larger.

What goes in, and what is refused:

  * Subtitle sentences only, with timing, from videos whose subtitles a person
    wrote. A machine-written track (`transcript_source = 'auto'`), a channel
    marked machine-made, a removed video or a removed channel never reaches
    the file.
  * Written transcripts and generated sentences do not travel at all. Their
    text is not covered by the permission this packet records.
  * A sentence matching `SENSITIVE` is dropped, and a video is dropped whole
    when such lines are both `SENSITIVE_VIDEO` or more and at least
    `SENSITIVE_SHARE` of its lines: a video that keeps returning to those
    topics is about them, while one passing mention in a long video leaves
    only a short gap in its subtitles. A count alone took out 350 long news
    videos for a mention or two each. The list is a backstop, not a review: the
    word cards in Punshine went through a read of every sentence, and this
    has not.
  * A video with fewer than `floor` usable lines is left out, as the reel here
    leaves it out (`watchability.ENOUGH_LINES`).

Written as a directory (`write`): one small index -- the unit table, the
roadmap, and per video only what ranking needs, how often each unit is said
-- and the subtitles in 64 shards, one fetched when a reel in it opens. The
whole corpus in one file was 17 MB gzipped, too much to download before the
first reel.

Deterministic: the same inputs give the same bytes, so the directory is
named by the index's hash and an upload that changes nothing is visible as
such.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping

from corpus.sentence import SUBTITLE, Sentence
from vocab.entry import Unit
from watchability import ENOUGH_LINES

FORMAT = "punshine-sentence-reels"
VERSION = 1
# Emir's decision of 28 Nov 2026: Punshine may use the subtitles of every
# channel in this corpus. Written on the packet and on nothing else, so a
# channel added later is covered only if the decision is renewed here.
PERMISSION = "owner-decision-2026-11-28"
# How many examples of a step's deck are looked through for one that is a
# playable clip. The deck is ranked, so the first subtitle line is the best.
DECK_LOOKUP = 24

# How many files the subtitles are spread over (see `split`).
SHARDS = 64
# A video with at least this many sensitive lines, making up at least this
# share of its lines, is left out whole.
SENSITIVE_VIDEO = 3
SENSITIVE_SHARE = 0.02
# A backstop for the topics a learner's screen is no place for, in German and
# English: politics by name, extremism, religious polemic, slurs, sexual
# content. Deliberately short; it catches the obvious, it does not judge.
SENSITIVE = re.compile(
    r"\b(hitler|nazi\w*|holocaust|terror\w*|dschihad\w*|jihad\w*|isis|"
    r"islamist\w*|zionist\w*|afd|pkk|hamas|putin|erdo[gğ]an|trump|"
    r"vergewaltig\w*|rape[ds]?|porno\w*|sex\w*|"
    r"neger\w*|schwuchtel\w*|kanake\w*|nigger\w*|fotze\w*|"
    r"massaker\w*|v[öo]lkermord\w*|genozid\w*)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class VideoMeta:
    """What the catalogue says about one video."""

    video_id: str
    title: str
    channel_id: str | None
    channel_name: str | None
    minutes: float | None
    machine_written: bool = False


@dataclass(frozen=True)
class Step:
    """One roadmap step as it was stored: the unit, its gain, its deck."""

    position: int
    unit: Unit
    gain: int
    deck: tuple[Sentence, ...] = ()


class _Units:
    """Units by number, so every cue names its words in a few bytes."""

    def __init__(self) -> None:
        self._ids: dict[Unit, int] = {}

    def id(self, unit: Unit) -> int:
        found = self._ids.get(unit)
        if found is None:
            found = self._ids[unit] = len(self._ids)
        return found

    def table(self) -> list[list[str]]:
        return [[unit.kind, unit.key] for unit in self._ids]


def punshine_id(written: str) -> str:
    """The Punshine word id for a study-list headword.

    Punshine names a German word `de-` plus its whole written entry, folded:
    `das Gut` is `de-das-gut` and stays apart from `gut`. The rule is
    Punshine's (`tools/content/german-study-order.mjs`); it is repeated here
    because the two sides are different languages, and the test pins the
    cases where a difference would show.
    """
    folded = unicodedata.normalize("NFC", written).lower()
    for umlaut, plain in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        folded = folded.replace(umlaut, plain)
    return "de-" + re.sub(r"[^a-z0-9]+", "-", folded).strip("-")


def study_ids(text: str) -> dict[str, tuple[str, ...]]:
    """The study list as unit key -> the Punshine ids that teach it.

    Column 2 is the form the matcher speaks, which is the key a unit carries;
    column 1 is the headword Punshine's id is made from. One form can come
    from more than one headword, so the answer is a tuple.
    """
    found: dict[str, list[str]] = defaultdict(list)
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        written, form = (part.strip() for part in line.split("\t"))
        word = punshine_id(written)
        if word not in found[form]:
            found[form].append(word)
    return {form: tuple(words) for form, words in found.items()}


def _seconds(value: float) -> float:
    return round(float(value), 2)


def _usable(sentence: Sentence, machine_texts: frozenset[str]) -> bool:
    return (sentence.origin == SUBTITLE and sentence.timing is not None
            and sentence.text not in machine_texts
            and not SENSITIVE.search(sentence.text))


def build_packet(*, sentences: Iterable[Sentence],
                 videos: Mapping[str, VideoMeta],
                 steps: Iterable[Step],
                 always_known: Iterable[Unit],
                 banned: frozenset[str] = frozenset(),
                 machine_texts: frozenset[str] = frozenset(),
                 not_embeddable: frozenset[str] = frozenset(),
                 fingerprint: Mapping[str, object] | None = None,
                 study_list: str = "",
                 floor: int = ENOUGH_LINES) -> dict:
    """The packet as a plain dictionary, ready for `write`."""
    refused: dict[str, int] = defaultdict(int)
    by_video: dict[str, list[Sentence]] = defaultdict(list)
    flagged: dict[str, int] = defaultdict(int)
    for sentence in sentences:
        if sentence.origin != SUBTITLE or sentence.timing is None:
            refused["not a timed subtitle"] += 1
            continue
        video = sentence.timing.video_id
        meta = videos.get(video)
        if meta is None:
            refused["video not in the catalogue"] += 1
        elif meta.machine_written:
            refused["machine-written subtitles"] += 1
        elif video in banned:
            refused["removed video or channel"] += 1
        elif video in not_embeddable:
            refused["video cannot be embedded"] += 1
        elif sentence.text in machine_texts:
            refused["channel marked machine-made"] += 1
        elif SENSITIVE.search(sentence.text):
            refused["sensitive topic"] += 1
            flagged[video] += 1
        else:
            by_video[video].append(sentence)
    for video, count in flagged.items():
        kept = len(by_video.get(video, ()))
        if (video in by_video and count >= SENSITIVE_VIDEO
                and count >= SENSITIVE_SHARE * (kept + count)):
            refused["video keeps to sensitive topics"] += len(by_video.pop(video))

    units = _Units()
    # The words someone opening this for the first time is credited with:
    # the function words. Punshine adds its learner's own on top.
    known = sorted({units.id(unit) for unit in sorted(
        always_known, key=lambda u: (u.kind, u.key))})

    reels = []
    for video in sorted(by_video):
        lines = sorted(by_video[video],
                       key=lambda s: (s.timing.start, s.timing.end, s.text))
        if len(lines) < floor:
            refused["video too short for the reel"] += len(lines)
            continue
        meta = videos[video]
        reels.append({
            "id": video,
            "title": meta.title or video,
            "channel": {"id": meta.channel_id, "name": meta.channel_name},
            "minutes": round(meta.minutes, 1) if meta.minutes else None,
            # [start, end, German, English or null, unit ids, corrected]
            "cues": [[_seconds(s.timing.start), _seconds(s.timing.end), s.text,
                      s.translation or None,
                      sorted(units.id(u) for u in sorted(
                          s.units, key=lambda u: (u.kind, u.key))),
                      1 if s.was_corrected else 0]
                     for s in lines],
        })

    playable = {reel["id"] for reel in reels}
    roadmap = []
    for step in sorted(steps, key=lambda s: s.position):
        example = None
        for sentence in step.deck[:DECK_LOOKUP]:
            if _usable(sentence, machine_texts) and sentence.timing.video_id in playable:
                surface = next((text for unit, text in sentence.surfaces
                                if unit == step.unit), None)
                example = {"video": sentence.timing.video_id,
                           "start": _seconds(sentence.timing.start),
                           "end": _seconds(sentence.timing.end),
                           "de": sentence.text,
                           "en": sentence.translation or None,
                           "surface": surface}
                break
        roadmap.append({"n": step.position, "unit": units.id(step.unit),
                        "gain": step.gain, "example": example})

    # Unit -> the Punshine words that teach it, for the units this packet
    # names. Punshine credits a unit as known when any of them is.
    teaches = study_ids(study_list)
    words = {str(n): list(teaches[key]) for n, (kind, key) in enumerate(units.table())
             if key in teaches}

    return {
        "format": FORMAT,
        "version": VERSION,
        "language": "de",
        "permission": PERMISSION,
        "translations": "machine, not reviewed",
        "fingerprint": dict(sorted((fingerprint or {}).items())),
        "units": units.table(),
        "words": words,
        "alwaysKnown": known,
        "videos": reels,
        "roadmap": roadmap,
        "stats": {
            "videos": len(reels),
            "cues": sum(len(reel["cues"]) for reel in reels),
            "steps": len(roadmap),
            "stepsWithClip": sum(1 for step in roadmap if step["example"]),
            "unitsWithWord": len(words),
            "refused": dict(sorted(refused.items())),
        },
    }


def _json(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def shard_of(video: str) -> str:
    """The shard a video's subtitles are filed in: `00` to `63`, by hash, so
    a video keeps its shard whatever else the packet holds."""
    return f"{int(hashlib.sha256(video.encode()).hexdigest()[:8], 16) % SHARDS:02d}"


def split(packet: dict) -> tuple[dict, dict[str, bytes]]:
    """The index and the subtitle shards, as JSON bytes by path.

    A video's entry in the index keeps its title, channel and length, its cue
    count, its shard, and `units`: `[unit id, lines saying it]`, which is all
    a ranking by comprehension needs -- the share of a video's words a
    learner knows, counted the way `web.handlers._score_video` counts it.
    Its cues move to `shards/<nn>.json`, `{"videos": {id: cues}}`; the index
    records each shard's SHA-256. Shards rather than one file per video
    because every file is one upload: 64 objects instead of 1,800.
    """
    shards: dict[str, dict[str, list]] = defaultdict(dict)
    entries = []
    for reel in packet["videos"]:
        shard = shard_of(reel["id"])
        shards[shard][reel["id"]] = reel["cues"]
        said: dict[int, int] = defaultdict(int)
        for cue in reel["cues"]:
            for unit in cue[4]:
                said[unit] += 1
        entries.append({key: reel[key] for key in ("id", "title", "channel", "minutes")}
                       | {"cues": len(reel["cues"]), "shard": shard,
                          "units": sorted([unit, n] for unit, n in said.items())})
    files = {f"shards/{shard}.json": _json({"videos": videos})
             for shard, videos in sorted(shards.items())}
    index = {key: value for key, value in packet.items() if key != "videos"}
    index["videos"] = entries
    index["shards"] = {path[len("shards/"):-len(".json")]: hashlib.sha256(body).hexdigest()
                       for path, body in files.items()}
    return index, files


def write(packet: dict, out_dir: Path) -> Path:
    """`out_dir/sentence-reels-<sha256 of index>/`, gzipped files inside.

    Never written over: a directory of the same name already holds the same
    bytes, and one half-written is refused rather than finished.
    """
    index, files = split(packet)
    raw = _json(index)
    target = out_dir / f"sentence-reels-{hashlib.sha256(raw).hexdigest()}"
    if target.exists():
        if (target / "index.json.gz").exists():
            return target
        raise SystemExit(f"{target} exists without an index — remove it and run again")
    staging = out_dir / (target.name + ".partial")
    if staging.exists():
        raise SystemExit(f"{staging} is left from an earlier run — remove it and run again")
    (staging / "shards").mkdir(parents=True)
    for path, body in files.items():
        (staging / (path + ".gz")).write_bytes(gzip.compress(body, compresslevel=9, mtime=0))
    (staging / "index.json.gz").write_bytes(gzip.compress(raw, compresslevel=9, mtime=0))
    staging.rename(target)
    return target
