"""Offline regression tests. No TV, Jellyfin, model, or private cue files required."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import cue_server
import film_extras
import popup


FACT = "The miniature was photographed close to the camera."


def document():
    return {"title": "Test", "offset": 2, "cues": [
        {"t": 13, "text": FACT, "evidence": FACT},
        {"t": 60, "text": "Another fact."},
    ]}


def classify(doc):
    def ask(*args):
        return json.dumps({"effects": [{"id": 0, "hint": "scale", "visible": True, "safe": True},
                                       {"id": 1, "hint": "scale", "visible": True, "safe": True}],
                           "breaks": [2, -1, 3, 2, 5, True, "bogus"]})
    return film_extras.classify(doc, [(10, "One"), (31, "Two"), (32, "Three")], FACT, ask)


class PlaybackTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        for module, attrs in [
            (popup, dict(CUES=tmp.name, STATE=tmp.name, JF_URL="", JF_KEY="", DRY=False)),
            (cue_server, dict(_table=[None, 0])),
        ]:
            cm = patch.multiple(module, **attrs)
            cm.start()
            self.addCleanup(cm.stop)
        self.doc = document()
        self.write("test.json", self.doc)
        self.write("extras/test.json", classify(self.doc))

    def write(self, path, doc):
        path = self.folder / path
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(doc))

    def test_opt_in_and_reveal_boundary(self):
        q = "/v1/cues?title=Test"
        status, old = cue_server.answer(q)
        self.assertEqual(status, 200)
        self.assertNotIn("sceneBreaks", old)
        self.assertEqual(old["cues"][0], dict(t=15, text=FACT, kind="trivia", dur=8))
        self.assertNotIn("hint", str(old))
        jid = "a" * 32
        status, new = cue_server.answer(q + "&scenes=1&kinds=trivia,effect&draws=1&jellyfinId=" + jid)
        self.assertEqual(status, 200)
        self.assertEqual(popup.drawn_elsewhere({"jellyfin_id": jid}), {"effect", "trivia"})
        self.assertEqual(new["sceneBreaks"], [33])
        effect, normal = new["cues"]
        self.assertEqual((effect["kind"], effect["t"], effect["safeAt"]), ("effect", 12, 15))
        self.assertNotIn(FACT, effect["text"] + effect["hint"])
        self.assertEqual(effect["answer"], FACT)
        self.assertEqual(normal["kind"], "trivia")
        self.assertEqual(cue_server.answer(q + "&kinds=effect")[1]["cues"], [effect])
        self.assertNotIn("evidence", str(new))

    def test_no_unearned_questions(self):
        for field, value in [("evidence", "A new unsupported claim"), ("moved_from", "0:00:00"),
                             ("fixed", True), ("t", 15), ("kind", "play")]:
            doc = document()
            doc["cues"][0][field] = value
            self.assertEqual(classify(doc)["effects"], {})
        for bad in [{"visible": False}, {"safe": "yes"}, {"hint": "unreviewed text"}, {"id": False}]:
            row = dict({"id": 0, "visible": True, "safe": True, "hint": "motion"}, **bad)
            result = film_extras.classify(self.doc, [(10, "one")], FACT,
                                          lambda *_: json.dumps({"breaks": [], "effects": [row]}))
            self.assertEqual(result["effects"], {})

    def test_stale_extras_and_moved_shots(self):
        self.doc["cues"][0]["text"] = "Edited."
        self.write("test.json", self.doc)
        loaded = popup.load_cues()["test"]
        self.assertNotIn("effect", loaded["cues"][0])
        self.assertEqual(cue_server.scene_breaks(loaded), [])
        self.write("test.json", document())
        self.write("takes/test.json", {"takes": [{"sure": True, "at": "0:00:21", "start": 21, "len": 80}]})
        self.assertFalse(any("effect" in c for c in popup.load_cues()["test"]["cues"]))

    def test_requires_review_and_verified_downloads_before_asking_model(self):
        target = self.folder / "new" / "extras.json"
        source = self.folder / "test.json"
        response = json.dumps({"breaks": [], "effects": [
            {"id": 0, "hint": "scale", "visible": True, "safe": True}]})
        with patch.object(film_extras.gen_cues, "llm", return_value=response) as ask:
            self.assertFalse(film_extras.write_extras(self.folder, source, target))
            self.write("test.json", dict(self.doc, reviewed=True))
            self.write("subs.srt.source.json", {"sync_verified": False})
            with patch("builtins.print"):
                self.assertFalse(film_extras.write_extras(self.folder, source, target))
            ask.assert_not_called()
            self.assertFalse(target.exists())
            self.write("subs.srt.source.json", {"sync_verified": True})
            (self.folder / "facts.txt").write_text(FACT)
            with patch.object(film_extras.gen_cues, "load_srt", return_value=[(10, "One")]), \
                    patch("builtins.print"):
                self.assertTrue(film_extras.write_extras(self.folder, source, target))
            ask.assert_called_once()
            extras = json.loads(target.read_text())
            self.assertEqual(extras["effects"]["0"]["t"], 10)
            self.assertNotIn(FACT, target.read_text())

    def test_invalid_prompt_falls_back_to_checked_fact(self):
        doc = popup.load_cues()["test"]
        original = cue_server.payload(doc)
        for change in [{"t": 14}, {"t": -1}, {"t": True}, {"hint": FACT}, {"hint": ""}]:
            doc["cues"][0]["effect"] = dict({"t": 10, "hint": "Look up."}, **change)
            self.assertEqual(cue_server.payload(doc, popup.KINDS), original)

    def test_scene_version_and_offset(self):
        doc = popup.load_cues()["test"]
        original = cue_server.payload(doc)
        first = cue_server.payload(doc, scenes=True)
        doc["_measured_breaks"] = [30, 80]
        second = cue_server.payload(doc, scenes=True)
        self.assertEqual(second["sceneBreaks"], [30, 80])
        self.assertNotEqual(first["version"], second["version"])
        self.assertEqual(original, cue_server.payload(doc))
        doc["sceneBreaks"] = [50, 44, 50, None, -1, True, float("nan")]
        self.assertEqual(cue_server.scene_breaks(doc), [46, 52])

    def test_lineup_placement(self):
        self.write("formations/test.json", {"formations": [
            {"t": 10, "offense": "A", "defense": "B", "left": "defense", "note": "Term"}]})
        doc = popup.load_cues()["test"]
        lineup = doc["cues"][0]
        cue, = cue_server.payload(doc, ["lineup"])["cues"]
        self.assertEqual(cue["t"], 10)
        self.assertEqual(cue["y"], popup.LINEUP_Y)
        sent = []
        with patch.object(popup, "renderer", return_value="own"), patch.object(popup, "post", sent.append):
            popup.show_lineup(lineup, "Test")
            self.assertEqual([c["y"] for c in sent[:2]], [popup.LINEUP_Y] * 2)
            self.assertEqual([c["x"] for c in sent[:2]], [cue["xRight"], cue["xLeft"]])
            self.assertEqual((sent[2]["corner"], sent[2]["width"]), ("bottom_start", .24))
            sent.clear()
            popup.show_lineup(lineup, "Test", note_ok=False)
            self.assertEqual([c["y"] for c in sent], [popup.LINEUP_Y_BUSY] * 2)

    def test_legacy_cue_seek_and_rewind(self):
        # A queue without "at", like the README sample. Wobble must not duplicate it.
        positions = [14, 15, 14, 15, None, 8, 14, 15, 80, 81]
        sessions = [None if p is None else ("app", "Test", p, None, {}) for p in positions]
        with patch.object(popup, "ensure_forward"), patch.object(popup, "log"), \
             patch.object(popup.time, "sleep", side_effect=[None] * len(sessions)), \
             patch.object(popup, "PIC", popup.Picture()), \
             patch.object(popup, "playing", side_effect=sessions), \
             patch.object(popup, "show", return_value=8) as shown:
            with self.assertRaises(StopIteration):
                popup.main()
        self.assertEqual([call.args[0] for call in shown.call_args_list], [FACT, FACT])

    def test_cut_needs_a_dialogue_break(self):
        frames = self.folder / "frames.txt"
        frames.write_text("".join("frame:%d pts_time:%s\nlavfi.scd.mafd=%d\n" %
                                  (i, i/25, 14 if i in (250, 500) else 1) for i in range(1100)))
        srt = self.folder / "test.srt"
        srt.write_text("1\n00:00:02,000 --> 00:00:12,000\nOne\n\n2\n00:00:23,000 --> 00:00:33,000\nTwo\n")
        dest = self.folder / "scan.json"
        subprocess.run([sys.executable, "-I", "-B", str(ROOT / "find_takes.py"), "--frames", str(frames),
                        "--srt", str(srt), "--out", str(dest)], capture_output=True, check=True)
        self.assertEqual(json.loads(dest.read_text())["sceneBreaks"], [20])


if __name__ == "__main__":
    unittest.main()
