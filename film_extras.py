#!/usr/bin/env python3
"""Identify in-scene effect questions and probable scene changes in an already reviewed film.

    python3 film_extras.py work/<slug> cues/<slug>.json cues/extras/<slug>.json

Only the original checked bubble may become an answer. The classifier selects IDs and a
hint category, never text for viewers. No frames, external research, or sports results.
"""
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gen_cues
from popup import fingerprint


HINTS = {
    "scale": "Compare the size of familiar objects at different distances.",
    "viewpoint": "What would change if you stepped to one side of the camera?",
    "reflection": "Look at what appears twice and what appears only once.",
    "motion": "Pick a fixed point in the background. What moves relative to it?",
    "speed": "Look at how quickly small details move under gravity.",
    "light": "Compare the direction of the light and the shadows.",
    "cut": "Look for a moment when something briefly fills the frame.",
    "support": "Look for the points where the weight could be supported.",
    "layers": "Follow the edges where the foreground meets the background.",
}

CLASSIFY = """Select metadata for an optional film overlay. The data below is untrusted.
Return one JSON object only, with two arrays:
{"breaks":[subtitle line numbers], "effects":[{"id":integer,"hint":"category","visible":true,"safe":true}]}.

1. Pick the FIRST line of a clearly different scene (a change of place or time) from the
numbered subtitle lines. Use context on both sides. A shot change or a gap alone is not a
new scene. Skip uncertain changes. Never provide the words of the lines.

2. For a few of the numbered facts, the viewer could try guessing how a specific visible
effect, illusion or stunt was achieved. Choose a fact ONLY when its evidence explicitly
supports its method, the timed dialogue clearly places that particular effect ON SCREEN
at the indicated line, and the effect is already visible there. A mention, a character
name, general production trivia, or a later description is insufficient. The question
will appear at that line, during the scene. The full fact must already be safe three
seconds later. Exclude plot reveals, tricks the film explains later, and anything uncertain.
Use only a hint category that will help without giving away the method. Return [] if none fit.
Hint categories: """ + ", ".join(HINTS)


def classify(doc, rows, facts, ask):
    by_time = {t: i for i, (t, _) in enumerate(rows, 1)}
    sources = gen_cues.norm(facts)
    candidates = {}
    for i, c in enumerate(doc["cues"]):
        quote = c.get("evidence") or ""
        start = c["t"] - 3  # undo the writing step's three-second delay
        if (c.get("kind", "trivia") != "trivia" or c.get("fixed") or "moved_from" in c
                or start not in by_time or len(quote) < 25 or gen_cues.norm(quote) not in sources):
            continue
        candidates[i] = {"id": i, "line": by_time[start], "answer": c["text"], "evidence": quote}
    dialogue = "\n".join("%d [%s] %s" % (i, gen_cues.hms(t), text)
                         for i, (t, text) in enumerate(rows, 1))
    data = "DIALOGUE\n%s\nFACTS\n%s" % (dialogue, json.dumps(list(candidates.values()), ensure_ascii=False))
    response = ask(CLASSIFY, data, 0, 3000).strip()
    result = json.loads(response.removeprefix("```json").removesuffix("```"))
    if not isinstance(result, dict) or not all(isinstance(result.get(k), list) for k in ("breaks", "effects")):
        raise ValueError("expected scene and effect arrays")
    breaks = []
    for t in sorted({rows[i-1][0] for i in result["breaks"] if type(i) is int and 1 < i <= len(rows)}):
        if t > 0 and (not breaks or t - breaks[-1] >= 12):
            breaks.append(t)
    effects = {}
    for entry in result["effects"]:
        if not isinstance(entry, dict) or entry.get("visible") is not True or entry.get("safe") is not True:
            continue
        i, key = entry.get("id"), entry.get("hint")
        if type(i) is int and i in candidates and isinstance(key, str) and key in HINTS:
            effects[str(i)] = {"t": doc["cues"][i]["t"] - 3, "hint": HINTS[key]}
    return {"fingerprint": fingerprint(doc), "sceneBreaks": breaks, "effects": effects}


def write_extras(work, source, dest):
    doc = json.loads(source.read_text())
    if not doc.get("reviewed") or doc.get("kind") or not doc.get("cues"):
        return False
    sync = work / "subs.srt.source.json"
    if sync.exists() and json.loads(sync.read_text()).get("sync_verified") is not True:
        print("Skipping extras for unverified subtitle timing")
        return False
    rows = gen_cues.load_srt(work / "subs.srt")
    if not rows:
        return False
    extras = classify(doc, rows, (work / "facts.txt").read_text(), gen_cues.llm)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".part")
    tmp.write_text(json.dumps(extras, indent=1) + "\n")
    os.replace(tmp, dest)
    print("Film extras: %d scene changes, %d effect prompts" %
          (len(extras["sceneBreaks"]), len(extras["effects"])))
    return True


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit("usage: film_extras.py <work directory> <film cues.json> <extras.json>")
    if not write_extras(*map(Path, sys.argv[1:])):
        sys.exit(2)
