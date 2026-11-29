"""`export-punshine --check-embeds`: answers are kept, a rate limit stops the pass."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from commands.export_punshine import ExportPunshineCommand


class Reply:
    def __init__(self, status: int) -> None:
        self.status_code = status


class Session:
    """Answers by video id, and records what was asked."""

    def __init__(self, answers: dict[str, int]) -> None:
        self.answers, self.asked, self.headers = answers, [], {}

    def get(self, url, timeout, params):
        video = params["url"].rsplit("=", 1)[1]
        self.asked.append(video)
        return Reply(self.answers[video])


class EmbedCheckTest(unittest.TestCase):
    def check(self, videos, answers, cached=None):
        session = Session(answers)
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch("requests.Session", return_value=session), \
                mock.patch("time.sleep"):
            cache = Path(folder) / "embeds.json"
            if cached is not None:
                cache.write_text(json.dumps(cached))
            refused = ExportPunshineCommand._not_embeddable(videos, cache)
            return refused, session.asked, json.loads(cache.read_text())

    def test_owner_refusals_are_kept_and_playable_videos_pass(self) -> None:
        refused, _, cache = self.check(["a", "b", "c"], {"a": 200, "b": 401, "c": 404})
        self.assertEqual(refused, {"b", "c"})
        self.assertEqual(cache, {"a": 200, "b": 401, "c": 404})

    def test_a_rate_limit_stops_the_pass_and_answers_nothing_about_the_rest(self) -> None:
        refused, asked, cache = self.check(["a", "b", "c", "d"],
                                           {"a": 200, "b": 429, "c": 200, "d": 200})
        self.assertEqual(asked, ["a", "b"])
        # Left out of this packet, but not recorded as refused: asked next run.
        self.assertEqual(refused, {"b", "c", "d"})
        self.assertEqual(cache, {"a": 200})

    def test_an_old_cache_of_true_and_false_is_still_read(self) -> None:
        refused, asked, cache = self.check(["a", "b"], {}, cached={"a": True, "b": False})
        self.assertEqual((refused, asked), ({"b"}, []))
        self.assertEqual(cache, {"a": 200, "b": 401})


if __name__ == "__main__":
    unittest.main()
