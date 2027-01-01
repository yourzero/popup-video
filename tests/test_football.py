"""Synthetic football commentary and rendering fixtures. No network, TV or library required."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cue_server
import find_plays as plays
import popup


class FootballTest(unittest.TestCase):
    def test_routine_score_is_never_a_highlight_by_rank_alone(self):
        for candidate in ({"level": 3, "what": "short TD pass"}, {"level": 2, "touchdown": True},
                          {"level": 3, "what": "goal line run"}):
            ask = Mock(return_value='{"verdict":"routine"}')
            self.assertFalse(plays.review_play(100, candidate, [(100, "The snap."), (105, "Touchdown!")], {}, ask))
            ask.assert_called_once()
        for invalid in ("", "bad json", '{"verdict":"other"}',
                        '{"verdict":"critical","quote":"last play of overtime"}'):
            self.assertFalse(plays.review_play(100, {"touchdown": True}, [(100, "A short pass.")], {},
                                               lambda _: invalid))

    def test_unrelated_plays_and_mentions_survive(self):
        ask = Mock(return_value='{"verdict":"other"}')
        self.assertTrue(plays.review_play(100, {"what": "strip sack"}, [(100, "The ball is loose!")], {}, ask))
        ask.assert_not_called()
        self.assertTrue(plays.review_play(100, {}, [(100, "A fumble."), (114, "Earlier they scored a TD.")], {}, ask))
        ask.assert_called_once()
        self.assertTrue(plays.football("NCAAF"))
        self.assertFalse(plays.football("NBA"))

    def test_pivotal_or_astonishing_with_caption_support(self):
        for label, text in (("critical", "no time left"), ("spectacular", "a one-handed catch over two defenders")):
            rows = [(99, text.upper()), (102, "Touchdown!")]
            reviews = {}
            ask = Mock(return_value=json.dumps(dict(verdict=label, quote=text)))
            for fn in (ask, None):
                self.assertTrue(plays.review_play(100, {"touchdown": True}, rows, reviews, fn))
            ask.assert_called_once()
            self.assertFalse(plays.review_play(100, {"touchdown": True}, [(100, "Other commentary.")], reviews, None))

    def test_filter_precedes_merging_and_reuse_is_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out.json"
            argv = ["find_plays.py", "--league", "NFL", "--title", "A vs B",
                    "--srt", str(Path(tmp) / "subs.srt"), "--out", str(out)]
            rows = [(i, "A play.") for i in range(0, 300, 3)]
            raw = '\n'.join(json.dumps(x) for x in [
                dict(t="0:00:45", level=2, what="remarkable catch"),
                dict(t="0:01:15", level=3, touchdown=True, what="one yard TD"),
            ])
            with patch.object(plays.gen_sports, "read_srt", return_value=rows), patch("builtins.print"), \
                    patch.object(plays.gather, "llm", side_effect=[
                        {"content": raw}, {"content": '{"verdict":"routine"}'}, {"content": ""}
                    ]) as llm:
                for mode in ([], ["--reuse"]):
                    with patch.object(sys, "argv", argv + mode):
                        plays.main()
                    self.assertEqual([p["t"] for p in json.loads(out.read_text())["plays"]], [45 - plays.LEAD])
                self.assertEqual(llm.call_count, 3)
                self.assertNotIn("TD", out.read_text())


class ThemeTest(unittest.TestCase):
    def test_both_colours_in_fixed_order_regardless_of_outcome(self):
        shades = [plays.team_shade(["#FF4000"]), plays.team_shade(["#FFFFFF", "#08347A"])]
        self.assertEqual(shades[0], "#641900")
        self.assertEqual(plays.team_shade([]), "#070911")
        self.assertNotEqual(*shades)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.json"
            path.write_text(json.dumps({"teams": ["East Stars", "West Moons"], "shades": shades,
                                        "plays": [{"t": 10, "for": 0}, {"t": 110, "for": 1}]}))
            doc = {"title": "Teams", "cues": []}
            popup.add_plays(doc, path)
            path.write_text(json.dumps({"formations": [
                {"t": 210, "left": "defense", "offense": "A", "defense": "B", "offenseTeam": "Moons"},
                {"t": 240, "offense": "A", "defense": "B"}]}))
            popup.add_formations(doc, path)
            with patch.object(popup, "PLAY_FLASH", 0):
                a, b, lineup, unknown = cue_server.payload(doc, popup.KINDS)["cues"]
            for warning in (a, b):
                self.assertEqual([warning["shade"], warning["shade2"]], shades)
                self.assertNotIn("flash", warning)
            self.assertEqual([lineup["shade"], lineup["shade2"]], shades[::-1])
            self.assertNotIn("shade", unknown)
            self.assertNotIn("offenseTeam", lineup)

    def test_target_uses_only_valid_coordinates_for_the_right_shot(self):
        cue = {"t": 15, "text": "Notice the sign.", "target": {"x": .2, "y": .7, "extra": "private"}}
        doc = {"title": "Test", "cues": [cue]}
        self.assertEqual(cue_server.payload(doc)["cues"][0]["target"], {"x": .2, "y": .7})
        for bad in (None, True, -1, 1.1, float("nan"), "0.3"):
            self.assertFalse(cue_server.target_fields({"target": {"x": bad, "y": .7}}))
        self.assertFalse(cue_server.target_fields(dict(cue, moved_from="0:00:12")))
        cue["effect"] = {"t": 12, "hint": "Look up."}
        self.assertNotIn("target", cue_server.payload(doc, popup.KINDS)["cues"][0])
        cue["effect"]["target"] = {"x": .1, "y": .25}
        self.assertEqual(cue_server.payload(doc, popup.KINDS)["cues"][0]["target"], {"x": .1, "y": .25})


if __name__ == "__main__":
    unittest.main()
