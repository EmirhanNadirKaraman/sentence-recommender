"""`export-punshine` — the reels and roadmap packet Punshine reads.

Reads the cached subtitle corpus, the catalogue and one stored plan, and
writes the directory `sentence-reels-<sha256>/` into `--out`: a small
index and one subtitle file per video (`punshine.packet.write`). It runs no walk: the
plan is whatever `build-roadmap` last stored under `--plan`, by default the
beginner plan, which starts from the function words alone -- the right seed
for a packet that Punshine personalises from its own progress.

Nothing here writes to the database. The upload to Punshine is a separate
step on Punshine's side, and each one is the owner's decision.

`--check-embeds` asks YouTube's public oEmbed endpoint, video by video,
whether each video may be embedded: Punshine can only play what the official
player is allowed to show. Only video ids are sent. The answers are kept in
`--out/embeds.json`, so a second run asks only about new videos.
"""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from db import Database
from fingerprint import analyser_fingerprint
from punshine import Step, VideoMeta, build_packet, write
from roadmap.store import RoadmapStore, current_stamp
from watchability import ENOUGH_LINES

BEGINNER_PLAN = "generated+subtitle+transcript:good:strict:goals:beginner"
OEMBED = "https://www.youtube.com/oembed"


class ExportPunshineCommand:
    def run(self, app, out_dir: Path, plan: str = BEGINNER_PLAN,
            builds: tuple[str, ...] = ("subtitle",),
            check_embeds: bool = False) -> Path:
        out_dir.mkdir(parents=True, exist_ok=True)
        store = RoadmapStore(app.settings.state)
        stored = store.load(plan)
        if not stored:
            known = ", ".join(store.labels()) or "none"
            raise SystemExit(f"no stored plan '{plan}' — plans: {known}")
        stamp = store.stamp(plan)
        current = current_stamp(app.settings.language)
        if stamp != current:
            print(f"warning: plan '{plan}' was stored by other rules "
                  f"({stamp}); a plan built now would be {current}")
        decks = store.decks(plan, stored)
        steps = [Step(position=s.position, unit=s.unit, gain=s.gain,
                      deck=tuple(decks.get(s.position, ())))
                 for s in stored]

        # Strict, as the plan was walked: a word the list teaches under
        # another name is counted under that name in both.
        sentences = app.corpus(*builds, teachable_only=False, strict=True)
        videos = self._videos(app)
        not_embeddable = frozenset()
        if check_embeds:
            lines: dict[str, int] = {}
            for sentence in sentences:
                if sentence.timing:
                    lines[sentence.timing.video_id] = lines.get(sentence.timing.video_id, 0) + 1
            candidates = sorted(v for v, n in lines.items()
                                if n >= ENOUGH_LINES and v in videos
                                and not videos[v].machine_written)
            not_embeddable = self._not_embeddable(candidates, out_dir / "embeds.json")

        packet = build_packet(
            sentences=sentences, videos=videos, steps=steps,
            always_known=app.beginner_set().units,
            banned=app.banned_videos(), machine_texts=app.machine_made(),
            not_embeddable=not_embeddable,
            # The same file Punshine pins (`content/german/study_list.txt`):
            # its column 1 names the word ids Punshine knows.
            study_list=app.settings.goal_words.read_text(encoding="utf-8"),
            fingerprint={
                "analyser": analyser_fingerprint(app.settings.language),
                "builds": "+".join(builds),
                "corpus": app.corpus_store.vintage(),
                "embedsChecked": check_embeds,
                "plan": plan,
                "studyList": hashlib.sha256(app.settings.goal_words.read_bytes()).hexdigest(),
                "planStamp": stamp,
            },
        )
        path = write(packet, out_dir)
        stats = packet["stats"]
        index = (path / "index.json.gz").stat().st_size
        total = sum(f.stat().st_size for f in path.rglob("*.gz"))
        print(f"{path}")
        print(f"  index {index / 1e6:.2f} MB gzip · all files {total / 1e6:.1f} MB gzip")
        print(f"  {stats['unitsWithWord']:,} units map to a Punshine word")
        print(f"  {stats['videos']:,} videos · {stats['cues']:,} cues · "
              f"{stats['steps']:,} roadmap steps, {stats['stepsWithClip']:,} with a clip")
        for reason, count in stats["refused"].items():
            print(f"  left out: {count:,} lines — {reason}")
        return path

    @staticmethod
    def _videos(app) -> dict[str, VideoMeta]:
        with Database(app.settings.own) as db:
            rows = db.rows(
                "SELECT v.video_id, v.title, v.duration, v.transcript_source,"
                " c.youtube_channel_id, c.channel_name FROM video v"
                " LEFT JOIN channel c ON c.id = v.channel_id")
        return {video: VideoMeta(video_id=video, title=title or "",
                                 channel_id=channel, channel_name=name,
                                 minutes=duration / 60 if duration else None,
                                 machine_written=source == "auto")
                for video, title, duration, source, channel, name in rows}

    @staticmethod
    def _not_embeddable(videos: list[str], cache: Path) -> frozenset[str]:
        """The videos YouTube's player will not show off YouTube.

        oEmbed answers 200 for an embeddable video, 401 where the owner has
        turned embedding off and 404 or 400 for one that is private or gone;
        those are answers, and kept. A 429 or a 5xx is not an answer about the
        video: the pass stops there, nothing more is asked, and every video
        not yet answered is left out of this packet and asked again next run.
        A network failure is treated the same way for its one video.
        """
        import requests                                   # noqa: PLC0415

        known: dict[str, int] = json.loads(cache.read_text()) if cache.exists() else {}
        # A cache from before status codes were kept said true or false.
        known = {v: (200 if s is True else 401 if s is False else s)
                 for v, s in known.items()}
        session = requests.Session()
        session.headers["User-Agent"] = "sentence-recommender-export"
        unanswered = set()
        asked = 0
        stopped = None
        for video in videos:
            if video in known:
                continue
            if stopped is not None:
                unanswered.add(video)
                continue
            try:
                reply = session.get(OEMBED, timeout=10, params={
                    "url": f"https://www.youtube.com/watch?v={video}",
                    "format": "json"})
            except requests.RequestException:
                unanswered.add(video)
                continue
            if reply.status_code == 429 or reply.status_code >= 500:
                stopped = reply.status_code
                unanswered.add(video)
                print(f"  oEmbed answered {stopped}: stopping, the rest is asked next run",
                      flush=True)
                continue
            known[video] = reply.status_code
            asked += 1
            if asked % 100 == 0:
                cache.write_text(json.dumps(known, sort_keys=True, indent=0))
                print(f"  … asked about {asked} videos", flush=True)
            time.sleep(0.2)
        cache.write_text(json.dumps(known, sort_keys=True, indent=0))
        refused = {v for v in videos if v in known and known[v] != 200}
        print(f"  embeds: {len(videos) - len(refused) - len(unanswered):,} playable, "
              f"{len(refused):,} not embeddable, {len(unanswered):,} unanswered")
        return frozenset(refused | unanswered)
