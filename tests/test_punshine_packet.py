"""The packet Punshine reads: what reaches it, what is refused, and its bytes."""
from __future__ import annotations

import gzip
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from alignment import Timing
from corpus.sentence import GENERATED, SUBTITLE, TRANSCRIPT, Sentence
from punshine import (PERMISSION, Step, VideoMeta, build_packet, punshine_id, shard_of,
                      split, study_ids, write)
from vocab.entry import Unit

ICH, HABEN, ZEIT, HUND = (Unit.lemma("ich"), Unit.lemma("haben"),
                          Unit.lemma("zeit"), Unit.lemma("hund"))


def line(video: str, at: float, text: str, units=(ICH, HABEN),
         origin: str = SUBTITLE, translation: str | None = None,
         raw: str | None = None) -> Sentence:
    return Sentence(text=text, origin=origin, translation=translation,
                    raw_text=raw, units=frozenset(units),
                    timing=Timing(video, at, at + 2.0))


def meta(video: str, **extra) -> VideoMeta:
    return VideoMeta(video_id=video, title=f"Title {video}", channel_id="UC1",
                     channel_name="Kanal", minutes=12.0, **extra)


def lines(video: str, n: int, **extra) -> list[Sentence]:
    return [line(video, float(i), f"Satz {video} {i}.", **extra) for i in range(n)]


class PacketTest(unittest.TestCase):
    def packet(self, sentences, videos=None, steps=(), **extra):
        videos = videos or {v: meta(v) for v in {s.timing.video_id for s in sentences
                                                  if s.timing}}
        return build_packet(sentences=sentences, videos=videos, steps=steps,
                            always_known=[ICH], floor=3, **extra)

    def test_a_video_becomes_a_reel_with_timed_cues_and_unit_ids(self) -> None:
        packet = self.packet(lines("v1", 3, translation="I have."))
        self.assertEqual(packet["permission"], PERMISSION)
        (reel,) = packet["videos"]
        self.assertEqual(reel["id"], "v1")
        self.assertEqual(reel["channel"], {"id": "UC1", "name": "Kanal"})
        start, end, german, english, units, corrected = reel["cues"][0]
        self.assertEqual((start, end, german, english, corrected),
                         (0.0, 2.0, "Satz v1 0.", "I have.", 0))
        table = packet["units"]
        self.assertEqual(sorted(tuple(table[i]) for i in units),
                         [("lemma", "haben"), ("lemma", "ich")])
        self.assertEqual([tuple(table[i]) for i in packet["alwaysKnown"]],
                         [("lemma", "ich")])

    def test_machine_written_removed_and_unembeddable_videos_never_travel(self) -> None:
        sentences = lines("ok", 3) + lines("auto", 3) + lines("gone", 3) + lines("blocked", 3)
        videos = {"ok": meta("ok"), "auto": meta("auto", machine_written=True),
                  "gone": meta("gone"), "blocked": meta("blocked")}
        packet = self.packet(sentences, videos, banned=frozenset({"gone"}),
                             not_embeddable=frozenset({"blocked"}))
        self.assertEqual([reel["id"] for reel in packet["videos"]], ["ok"])
        refused = packet["stats"]["refused"]
        self.assertEqual(refused["machine-written subtitles"], 3)
        self.assertEqual(refused["removed video or channel"], 3)
        self.assertEqual(refused["video cannot be embedded"], 3)

    def test_transcripts_generated_lines_and_machine_channels_are_left_out(self) -> None:
        sentences = lines("v1", 3) + [
            Sentence(text="Aus einem Transkript.", origin=TRANSCRIPT),
            Sentence(text="Vom Modell.", origin=GENERATED),
            line("v1", 9.0, "Maschine sagt das."),
        ]
        packet = self.packet(sentences, machine_texts=frozenset({"Maschine sagt das."}))
        texts = [cue[2] for cue in packet["videos"][0]["cues"]]
        self.assertNotIn("Maschine sagt das.", texts)
        self.assertEqual(packet["stats"]["refused"]["not a timed subtitle"], 2)
        self.assertEqual(packet["stats"]["refused"]["channel marked machine-made"], 1)

    def test_a_sensitive_line_is_dropped_and_a_short_video_is_not_a_reel(self) -> None:
        sentences = lines("v1", 3) + [line("v1", 7.0, "Das war Hitler.")] + lines("tiny", 2)
        packet = self.packet(sentences)
        self.assertEqual([reel["id"] for reel in packet["videos"]], ["v1"])
        self.assertEqual(len(packet["videos"][0]["cues"]), 3)
        self.assertEqual(packet["stats"]["refused"]["sensitive topic"], 1)
        self.assertEqual(packet["stats"]["refused"]["video too short for the reel"], 2)

    def test_a_roadmap_step_takes_the_first_playable_clip_of_its_deck(self) -> None:
        sentences = lines("v1", 3)
        deck = (
            Sentence(text="Nur geschrieben.", origin=TRANSCRIPT, units=frozenset({ZEIT})),
            line("elsewhere", 1.0, "Nicht im Paket.", units=(ZEIT,)),
            Sentence(text="Ich habe Zeit.", origin=SUBTITLE, translation="I have time.",
                     units=frozenset({ICH, HABEN, ZEIT}), surfaces=((ZEIT, "Zeit"),),
                     timing=Timing("v1", 4.5, 6.25)),
        )
        steps = [Step(position=2, unit=HUND, gain=1), Step(position=1, unit=ZEIT,
                                                           gain=7, deck=deck)]
        packet = self.packet(sentences, steps=steps)
        first, second = packet["roadmap"]
        self.assertEqual((first["n"], first["gain"]), (1, 7))
        self.assertEqual(first["example"], {"video": "v1", "start": 4.5, "end": 6.25,
                                            "de": "Ich habe Zeit.", "en": "I have time.",
                                            "surface": "Zeit"})
        self.assertEqual(packet["units"][first["unit"]], ["lemma", "zeit"])
        self.assertIsNone(second["example"])
        self.assertEqual(packet["stats"]["stepsWithClip"], 1)

    def test_a_corrected_line_says_so(self) -> None:
        sentences = lines("v1", 2) + [line("v1", 5.0, "Ich habe es.", raw="ich habe es")]
        cues = self.packet(sentences)["videos"][0]["cues"]
        self.assertEqual([cue[5] for cue in cues], [0, 0, 1])

    def test_a_video_that_keeps_to_sensitive_topics_is_left_out_whole(self) -> None:
        sentences = lines("v1", 3) + lines("news", 5) + [
            line("news", 10.0 + i, f"Die AfD sagt {i}.") for i in range(3)]
        packet = self.packet(sentences)
        self.assertEqual([reel["id"] for reel in packet["videos"]], ["v1"])
        self.assertEqual(packet["stats"]["refused"]["video keeps to sensitive topics"], 5)

    def test_a_passing_mention_in_a_long_video_drops_only_those_lines(self) -> None:
        sentences = lines("long", 200) + [
            line("long", 300.0 + i, f"Die AfD sagt {i}.") for i in range(3)]
        packet = self.packet(sentences)
        self.assertEqual(len(packet["videos"][0]["cues"]), 200)
        self.assertEqual(packet["stats"]["refused"]["sensitive topic"], 3)
        self.assertNotIn("video keeps to sensitive topics", packet["stats"]["refused"])

    def test_the_index_ranks_without_cues_and_names_each_shard(self) -> None:
        index, files = split(self.packet(lines("v1", 3)))
        (entry,) = index["videos"]
        self.assertEqual(entry["cues"], 3)
        shard = shard_of("v1")
        self.assertEqual(entry["shard"], shard)
        body = files[f"shards/{shard}.json"]
        self.assertEqual(index["shards"], {shard: hashlib.sha256(body).hexdigest()})
        self.assertEqual(len(json.loads(body)["videos"]["v1"]), 3)
        ids = {tuple(index["units"][u]): n for u, n in entry["units"]}
        self.assertEqual(ids, {("lemma", "ich"): 3, ("lemma", "haben"): 3})

    def test_a_video_keeps_its_shard_whatever_else_is_in_the_packet(self) -> None:
        self.assertEqual(shard_of("dQw4w9WgXcQ"), shard_of("dQw4w9WgXcQ"))
        self.assertTrue(all(0 <= int(shard_of(f"video{i}")) < 64 for i in range(500)))
        self.assertGreater(len({shard_of(f"video{i}") for i in range(500)}), 50)

    def test_the_directory_and_its_bytes_do_not_depend_on_input_order(self) -> None:
        sentences = lines("v2", 3) + lines("v1", 3)
        with tempfile.TemporaryDirectory() as one, tempfile.TemporaryDirectory() as two:
            a = write(self.packet(sentences), Path(one))
            b = write(self.packet(list(reversed(sentences))), Path(two))
            self.assertEqual(a.name, b.name)
            raw = gzip.decompress((a / "index.json.gz").read_bytes())
            self.assertEqual(a.name, f"sentence-reels-{hashlib.sha256(raw).hexdigest()}")
            for path in sorted(p.relative_to(a) for p in a.rglob("*.gz")):
                self.assertEqual((a / path).read_bytes(), (b / path).read_bytes())
            self.assertEqual(sorted(p.name for p in (a / "shards").iterdir()),
                             sorted({f"{shard_of('v1')}.json.gz", f"{shard_of('v2')}.json.gz"}))
            # Again into the same place: the same name, nothing rewritten.
            self.assertEqual(write(self.packet(sentences), Path(one)), a)

    def test_units_map_to_the_punshine_words_that_teach_them(self) -> None:
        study = ("# header\n\nhaben\tetw./jdn. (Akk) haben\nZeit\tdie Zeit\n"
                 "die Zeit\tdie Zeit\nzeitlos\tzeitlos\n")
        time = Unit("pattern", "die Zeit")
        sentences = lines("v1", 3, units=(ICH, time))
        packet = build_packet(sentences=sentences, videos={"v1": meta("v1")}, steps=(),
                              always_known=[ICH], floor=3, study_list=study)
        named = {tuple(packet["units"][int(n)]): ids for n, ids in packet["words"].items()}
        self.assertEqual(named, {("pattern", "die Zeit"): ["de-zeit", "de-die-zeit"]})
        self.assertEqual(packet["stats"]["unitsWithWord"], 1)


class PunshineIdTest(unittest.TestCase):
    def test_the_id_folds_the_whole_entry_as_punshine_does(self) -> None:
        cases = {"das Gut": "de-das-gut", "gut": "de-gut", "Geschäftsjahr": "de-geschaeftsjahr",
                 "die Haustür": "de-die-haustuer", "groß": "de-gross",
                 "sich Sorgen machen": "de-sich-sorgen-machen",
                 "etw./jdn. (Akk) haben": "de-etw-jdn-akk-haben", "Öl": "de-oel"}
        self.assertEqual({w: punshine_id(w) for w in cases}, cases)

    def test_study_ids_reads_the_two_columns_and_skips_comments(self) -> None:
        self.assertEqual(study_ids("# a\tb\n\nsagen\tsagen\n"), {"sagen": ("de-sagen",)})

if __name__ == "__main__":
    unittest.main()
