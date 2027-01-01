#!/usr/bin/env python3
"""Generate a pop-up trivia cue file for one film.

    gen_cues.py --title "Sully" --srt subs.srt --facts facts.txt --out cues/sully.json

The LLM is given the timed subtitle lines (any language) and a facts file, and must
pick facts FROM THE FACTS FILE and pin each to a moment. It never gets to recall trivia.
Stdlib only.
"""
import argparse, json, os, re, sys, time, urllib.request

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from model_call import completion

LLM_URL = os.environ.get("LLM_URL", "http://localhost:8020/v1/chat/completions")     # any OpenAI-compatible chat endpoint
LLM_MODEL = os.environ.get("LLM_MODEL", "default")

SYSTEM = """You write "Pop-Up Video" style trivia bubbles for a film the viewer is watching right now.

You get (1) FACTS: reference text, and (2) SUBTITLES: the film's dialogue with timestamps, possibly in another language.

Rules:
- Every bubble must state something that is written in FACTS. Do not use anything you merely remember. If FACTS does not say it, do not write it.
- Pin each bubble to one specific subtitle line: the line where the character, actor, place or event the fact relates to is speaking or mentioned. Give that line's timestamp exactly as it appears in SUBTITLES. Never place bubbles on a regular grid or on round minutes; every bubble needs its own reason for being at that line.
- Write in English. One or two short sentences, at most 140 characters. Dry, punchy, a little playful. No "Did you know".
- NEVER give away the story. The viewer is seeing the film for the first time. A bubble may only mention story events the film has ALREADY shown by that timestamp. Never say how the scene in progress or a later scene turns out, what a character is about to do, decide or find out, the result of a test, hearing, trial or mission, who lives or dies, or how it ends. This also covers the real-life outcome of events the film dramatizes: hold such a fact until AFTER the film has shown that outcome, or leave it out. Production and cast facts are always safe.
- Bubbles must be at least 75 seconds apart and spread over the whole running time, start to end. Aim for the requested count.
- Mix kinds: production, cast, real event vs film, the film's subject explained (how the real thing works, what the film gets right or wrong), numbers, reception, music, small details.
- If the user message has a VIEWER'S INTEREST line, about half of the bubbles should serve it, as far as FACTS has material. Explaining how something shown on screen is really done is welcome once the film has shown it; if the film itself reveals the method later, hold the explanation until after that reveal. Draw on ALL the sources in FACTS, not mostly one; at most a third of the bubbles from any single source.
- A fact about an actor goes where their character is speaking or central to the scene (use the CAST list to map characters to actors). A fact about a real event goes where the film shows it.
- Prefer the surprising and specific over the generic. Skip facts that just restate what the scene already shows.
- Do not narrate or explain the plot; the viewer is watching it. Do not work out new claims yourself (age differences, sums, comparisons, "first", "only") unless FACTS states them in those terms.
- Do not repeat a fact.
- If FACTS has something about Purdue University or the Indianapolis Colts that fits a scene, do not leave it out. Every rule above still applies to it.

Output ONLY a JSON array, no prose, no code fence. Each element:
{"line": "H:MM:SS", "text": "the bubble", "why_here": "the subtitle line it is pinned to and why", "evidence": "exact quote copied from FACTS that supports it"}"""


def load_srt(path):
    with open(path, encoding="utf-8", errors="replace") as captions:
        raw = captions.read().replace("\r", "")
    rows = []
    for block in re.split(r"\n\s*\n", raw):
        m = re.search(r"(\d+):(\d\d):(\d\d)[,.]\d+\s*-->", block)
        if not m:
            continue
        secs = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
        text = block[m.end():].split("\n", 1)[1] if "\n" in block[m.end():] else ""
        text = re.sub(r"<[^>]+>|\{[^}]*\}", "", text).replace("\n", " ").strip()
        if text:
            rows.append((secs, text))
    return rows


def hms(s):
    return "%d:%02d:%02d" % (s // 3600, s % 3600 // 60, s % 60)


def parse_t(t):
    parts = [int(x) for x in str(t).strip().split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    return parts[0] * 3600 + parts[1] * 60 + parts[2]


def norm(x):
    x = x.lower()
    for a, b in (("\u2018", "'"), ("\u2019", "'"), ("\u201c", '"'), ("\u201d", '"'), ("\u2014", "-"), ("\u2013", "-"), ("\u2212", "-")):
        x = x.replace(a, b)
    return " ".join(x.split())


def evidence_ok(ev, facts_norm):
    """The quoted evidence must be in the facts file. Several quotes may be joined with " / " or an ellipsis; each
    piece is checked on its own. A piece passes when it is there literally, or when at least 70 % of its 6-word
    runs are (a long quote with a word or two changed)."""
    pieces = [p.strip(" \"'.,;:") for p in re.split(r"\[\.\.\.\]|\.\.\.|\u2026|\s/\s|\s\|\s", norm(ev))]
    pieces = [p for p in pieces if len(p) >= 15]
    if not pieces or max(len(p) for p in pieces) < 25:
        return False
    for p in pieces:
        if p in facts_norm:
            continue
        w = p.split()
        runs = [" ".join(w[i:i + 6]) for i in range(max(1, len(w) - 5))]
        if len(w) < 8 or sum(r in facts_norm for r in runs) / len(runs) < 0.7:
            return False
    return True


STOP = set("that this with from have were which their about after before film movie real also than them they when what into over more most only just very".split())


def words(x):
    return {w for w in re.findall(r"[a-z0-9]{4,}", norm(x)) if w not in STOP}


def quality_filter(cues, facts):
    """Drop bubbles whose evidence is not in the sources, that correct themselves, or that repeat an earlier one."""
    fn, kept, dropped = norm(facts), [], []
    for c in cues:
        w = words(c["text"])
        why = None
        if not evidence_ok(c["evidence"], fn):
            why = "evidence not found in sources"
        elif re.search(r"\bwait\b|\boops\b|\bi mean\b|that's actually|, no,", c["text"], re.I):
            why = "self-correction"
        else:
            for k in kept:
                kw = words(k["text"])
                if len(w & kw) >= 6 or len(w & kw) / max(1, len(w | kw)) >= 0.35:
                    why = "repeats %s" % k["at"]
                    break
        (dropped if why else kept).append(dict(c, dropped=why) if why else c)
    return kept, dropped


REVIEW = """You check trivia bubbles for spoilers and for accuracy. The viewer is watching the film for the first time; each bubble appears on screen at its timestamp.

You get SUBTITLES (the film's dialogue with timestamps, possibly in another language) and BUBBLES (numbered, each with the time it appears and its EVIDENCE: the quote from the reference material it was written from).

A bubble is a spoiler if it tells or strongly hints at something the film has not shown yet at that time: how the scene in progress or a later scene turns out, what a character will do, decide or find out, the result of a test, simulation, hearing, trial, game or mission, who lives or dies, a twist, or the ending. This includes the real-life outcome of events the film is dramatizing when the film has not reached that outcome yet. Facts about the production, the cast, or about things the film has already shown are not spoilers.

A bubble is unsupported if it states anything (a number, name, date, or a claim about the film or about reality) that its EVIDENCE does not say. Claims about what "the film shows" or "the film changes" count: they need to be in the EVIDENCE too.

For each bubble, find in SUBTITLES where the film shows the story event the bubble talks about, then judge. Output ONLY a JSON array, one element per bubble, in the same order:
{"id": 1, "about": "the story event the bubble refers to, or none", "shown_at": "H:MM:SS at which the film has finished showing that event, or null if it refers to no story event", "spoiler": true or false, "supported": true or false}"""


def llm(system, user, temperature, max_tokens):
    body = {"model": LLM_MODEL, "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": temperature, "max_tokens": max_tokens, "chat_template_kwargs": {"enable_thinking": False}}
    t0 = time.time()
    req = urllib.request.Request(LLM_URL, json.dumps(body).encode(), {"Content-Type": "application/json"})
    for wait in (0, 20, 60, 120):             # the LLM server sometimes drops a connection or restarts
        time.sleep(wait)
        try:
            resp = completion(req, timeout=900)
            break
        except Exception as e:
            err = e
            print("llm call failed (%s)%s" % (e, ", retrying" if wait < 120 else ""), file=sys.stderr)
    else:
        raise err
    print("llm: %.0fs, usage %s, finish %s" % (time.time() - t0, resp.get("usage"), resp["choices"][0].get("finish_reason")), file=sys.stderr)
    return resp["choices"][0]["message"]["content"]


def objects(out):
    """Every flat JSON object in the model's output; a malformed one is skipped instead of sinking the run."""
    for m in re.finditer(r"\{[^{}]*\}", out):
        try:
            it = json.loads(m.group(0))
            if isinstance(it, dict):
                yield it
        except ValueError:
            pass


GAP = 45    # seconds between bubbles, at least


def spoiler_review(cues, subs, title, end, raw_path):
    """Second LLM pass: a bubble that gives away something the film shows later is moved to just after that moment
    (when the reviewer can say when that is and there is room), otherwise dropped."""
    listing = "\n".join("%d. [%s] %s\n   EVIDENCE: %s" % (n + 1, c["at"], c["text"], c.get("evidence", "")) for n, c in enumerate(cues))
    out = llm(REVIEW, "FILM: %s\n\n=== SUBTITLES ===\n%s\n\n=== BUBBLES ===\n%s\n" % (title, subs, listing), 0.2, 9000)
    open(raw_path, "w").write(out)
    verdict = {}
    for it in objects(out):
        try:
            verdict[int(it["id"])] = it
        except (KeyError, TypeError, ValueError):
            pass
    if len(verdict) < len(cues) * 0.8:
        sys.exit("spoiler review answered for %d of %d bubbles; not installing an unchecked file (see %s)" % (len(verdict), len(cues), raw_path))
    kept, moved, dropped = [], [], []
    for n, c in enumerate(cues):
        v = verdict.get(n + 1)
        if v is None:
            dropped.append(dict(c, dropped="spoiler review gave no verdict"))
            continue
        if v.get("supported") is False:
            dropped.append(dict(c, dropped="says more than its evidence quote"))
            continue
        try:
            shown = parse_t(v["shown_at"]) if v.get("shown_at") not in (None, "", "null") else None
        except ValueError:
            shown = None
        if shown is not None and shown > c["t"] + 15:           # the film shows it later: hold the bubble until then
            moved.append(dict(c, want=shown + 6, moved_from=c["at"], spoiler_of=str(v.get("about", ""))[:160]))
        elif v.get("spoiler") is True:
            dropped.append(dict(c, dropped="spoiler: " + str(v.get("about", ""))[:160]))
        else:
            kept.append(c)
    for c in sorted(moved, key=lambda x: x["want"]):
        t = c.pop("want")
        taken = sorted(k["t"] for k in kept)
        while any(abs(t - k) < GAP for k in taken):             # first free slot after the reveal
            t = min(k for k in taken if abs(t - k) < GAP) + GAP
        if t > min(end + 60, parse_t(c["moved_from"]) + 1800) or t - (parse_t(c["moved_from"])) > 1800:
            dropped.append(dict(c, dropped="spoiler, and no free slot after the scene: " + c["spoiler_of"]))
            continue
        kept.append(dict(c, t=t, at=hms(t)))
    kept.sort(key=lambda x: x["t"])
    return kept, dropped


STRICT = """You are the last editor of trivia bubbles that pop up over a film for someone watching it for the first time. Nobody checks your work after you, so when in doubt, cut.

For each numbered bubble you get the time it appears, its TEXT, its EVIDENCE (the quote from the reference material it was written from) and DIALOGUE (the film's own lines just before and at that time).

Give one verdict per bubble:
- "keep": every statement in TEXT is stated in EVIDENCE, and none of the faults below applies.
- "trim": part of TEXT is good. Rewrite it so that it says only what EVIDENCE says, using the words of TEXT and EVIDENCE, in at most 140 characters, and give the result as "text".
- "drop": nothing worth showing is left.

Faults:
1. TEXT states something EVIDENCE does not say: a number, name, date, reason, comparison, or a second clause that goes beyond the quote. Trim that part away.
2. TEXT retells the story: what is happening on screen, what a character does, wants, feels, knows or is about to do. A bubble has to be a fact about how the film was made, about its cast, or about the real world behind it. Trim to that fact, or drop.
3. TEXT gives away anything the film has not shown by this time: what happens later, what is about to appear, how something turns out, who a character really is, who lives or dies, or the real-life outcome of events the film is dramatizing. Drop, or trim when the rest stands on its own.
4. TEXT gives away the story of another film, series or book (a sequel, an earlier film in the series, the book's ending). Trim that part away, or drop.
5. TEXT is vague, says nothing concrete, judges the film ("iconic", "masterful"), or talks to the viewer ("watch for", "notice how"). Drop, unless a concrete fact is left after trimming.

Output ONLY a JSON array, one element per bubble, in the same order:
{"id": 1, "verdict": "keep" or "trim" or "drop", "fault": 0 to 5, "text": "the trimmed text; only with trim"}"""

STORY = """You protect someone who is watching a film for the first time from spoilers.

You get DIALOGUE SO FAR: every line spoken in the film up to this moment. The viewer has seen exactly this much and nothing more. Then one trivia BUBBLE that is about to pop up on the screen now.

Step 1. List every statement in the BUBBLE about the film's own story: what a character does, is, wants, knows or becomes; what happens to a character; how something turns out; that someone or something will appear; what a later scene, the last act or the ending contains or is about; and also what really happened to the real people or events the film portrays. Statements about how the film was made (casting, pay, filming, effects, music, release, awards), about the actors' own lives and other work, or about the real world in general (history, places, weapons, organisations, words) are NOT story statements; leave them out.
Trivia about the making of a film often carries story inside it, and that counts. "The stunt where the hero jumps from the burning tower was done without a double" contains the story statement "the hero jumps from a burning tower". "She was the first choice to play Anna Kowalski, the killer" contains "there is a character called Anna Kowalski" and "Anna Kowalski is the killer". So also list every character name the BUBBLE uses, every description of what a character is (villain, traitor, somebody's brother, survivor), and every event of the plot it mentions (an explosion, a death, a chase, a robbery, an escape), however briefly.
Step 2. For each story statement, decide whether DIALOGUE SO FAR has already made it known. Only what was actually said counts: a character's name is known only if that name has been spoken, an event only if the dialogue shows it has happened. If you are not sure, it is not known.
Step 3. If every story statement is already known, or there are none, the verdict is "safe". Otherwise the verdict is "spoiler", and you write "safe_text": the BUBBLE with the not-yet-known story statements cut out, using only words from the BUBBLE, if a complete and interesting fact is left; else "".

Output ONLY this JSON object:
{"story_statements": [{"statement": "...", "already_known": true or false}], "verdict": "safe" or "spoiler", "safe_text": ""}"""


TITLES = set("captain colonel general major sergeant lieutenant officer detective inspector agent doctor professor "
             "father mother sister brother uncle aunt young older voice man woman girl uncredited".split())


def unsaid_name(text, t, rows, names):
    """-> (name, when the film first says it) for a character name in a bubble that the film only speaks later, else None.
    Names the film never speaks cannot be judged this way and are left to the LLM."""
    worst = None
    for w in sorted({w for n in names for w in re.findall(r"[A-Za-z][A-Za-z'-]{3,}", n) if w.lower() not in TITLES}):
        pat = re.compile(r"\b%s\b" % re.escape(w), re.I)
        if not pat.search(text):
            continue
        first = next((s0 for s0, line in rows if pat.search(line)), None)
        if first is not None and first > t + 20 and (worst is None or first > worst[1]):
            worst = (w, first)
    return worst


def story_check(cues, rows, title, raw_path, names=()):
    """One call per bubble with the dialogue up to its moment and nothing after it, so the judge knows exactly what the
    viewer knows. Calls go in film order: each prompt starts with the previous one, which the server has cached.
    Before that, a rule without an LLM: a bubble that uses a character's name before the film has spoken it waits
    until just after the film does (if that slot is free), else it is dropped."""
    kept, dropped, raw, todo = [], [], [], []
    for c in sorted(cues, key=lambda x: x["t"]):
        hit = unsaid_name(c["text"], c["t"], rows, names)
        if hit:
            t = hit[1] + 8
            why = "names %s before the film does (%s)" % (hit[0], hms(hit[1]))
            if any(abs(t - o["t"]) < GAP for o in cues if o is not c) or any(abs(t - o["t"]) < GAP for o in todo):
                dropped.append(dict(c, dropped="strict: " + why + ", and no free slot after that"))
                continue
            c = dict(c, t=t, at=hms(t), moved_from=c["at"], spoiler_of=why)
        todo.append(c)
    for c in sorted(todo, key=lambda x: x["t"]):
        sofar = "\n".join("[%s] %s" % (hms(s0), t) for s0, t in rows if s0 <= c["t"] + 2)
        out = llm(STORY, "FILM: %s\n\n=== DIALOGUE SO FAR ===\n%s\n=== END OF DIALOGUE SO FAR ===\n\nThe film is now at %s.\nBUBBLE: %s\n"
                  % (title, sofar, c["at"], c["text"]), 0.1, 700)
        raw.append("[%s] %s\n%s" % (c["at"], c["text"], out))
        m = re.search(r"\{.*\}", out, re.S)
        try:
            v = json.loads(m.group(0)) if m else None
        except ValueError:
            v = None
        if not isinstance(v, dict) or v.get("verdict") not in ("safe", "spoiler"):
            dropped.append(dict(c, dropped="strict: the story check gave no verdict"))
            continue
        unknown = [str(x.get("statement", "")) for x in v.get("story_statements") or [] if isinstance(x, dict) and x.get("already_known") is False]
        if v["verdict"] == "safe" and not unknown:
            kept.append(c)
            continue
        why = "gives away: " + ("; ".join(unknown) or "story")[:160]
        new = " ".join(str(v.get("safe_text") or "").split())
        extra = words(new) - words(c["text"])
        nums = set(re.findall(r"\d+", new)) - set(re.findall(r"\d+", c["text"]))
        if 30 <= len(new) <= 160 and not extra and not nums and new != c["text"]:
            kept.append(dict(c, text=new, strict_from=c["text"], strict_fault=why))
        else:
            dropped.append(dict(c, dropped="strict: " + why))
    open(raw_path, "w").write("\n\n".join(raw))
    return kept, dropped


FAULT = {1: "says more than its evidence", 2: "retells the story", 3: "gives away what comes later", 4: "gives away another film or book",
         5: "vague, judging or talking to the viewer"}


def strict_review(cues, rows, title, raw_path):
    """Third LLM pass, for runs nobody checks by hand: each bubble is kept, cut down to what its evidence says, or
    dropped. A rewrite may only use what the bubble and its evidence already said; anything else is dropped."""
    kept, dropped, raw = [], [], []
    for i in range(0, len(cues), 12):
        part = cues[i:i + 12]
        blocks = []
        for n, c in enumerate(part):
            near = "\n".join("     [%s] %s" % (hms(s0), t) for s0, t in rows if c["t"] - 100 <= s0 <= c["t"] + 10) or "     (no dialogue)"
            blocks.append("%d. TIME %s\n   TEXT: %s\n   EVIDENCE: %s\n   DIALOGUE:\n%s" % (n + 1, c["at"], c["text"], c.get("evidence", ""), near))
        out = llm(STRICT, "FILM: %s\n\n%s\n" % (title, "\n\n".join(blocks)), 0.1, 4000)
        raw.append(out)
        verdict = {}
        for it in objects(out):
            try:
                verdict[int(it["id"])] = it
            except (KeyError, TypeError, ValueError):
                pass
        for n, c in enumerate(part):
            v = verdict.get(n + 1)
            what = str(v.get("verdict", "")).lower() if v else ""
            try:
                fault = FAULT.get(int(v.get("fault") or 0), "") if v else ""
            except (TypeError, ValueError):
                fault = ""
            if what == "keep":
                kept.append(c)
            elif what == "trim":
                new = " ".join(str(v.get("text", "")).split())
                src = c["text"] + " " + c.get("evidence", "")
                extra = words(new) - words(src)
                nums = set(re.findall(r"\d+", new)) - set(re.findall(r"\d+", src))
                if not 30 <= len(new) <= 160:
                    dropped.append(dict(c, dropped="strict: %s, and the rewrite is %d characters" % (fault or "trim", len(new))))
                elif len(extra) > 2 or nums:
                    dropped.append(dict(c, dropped="strict: %s, and the rewrite adds %s" % (fault or "trim", ", ".join(sorted(extra | nums)))))
                else:
                    kept.append(dict(c, text=new, strict_from=c.get("strict_from", c["text"]), strict_fault=fault))
            else:
                dropped.append(dict(c, dropped="strict: " + (fault or ("no verdict" if not v else "dropped"))))
    open(raw_path, "w").write("\n\n".join(raw))
    return kept, dropped


def clashes(c, others):
    """Why bubble c cannot join the bubbles in `others` (too close in time, or says the same thing), else None."""
    w = words(c["text"])
    for k in others:
        kw = words(k["text"])
        if abs(c["t"] - k["t"]) < GAP:
            return "too close to %s" % k["at"]
        if len(w & kw) >= 6 or len(w & kw) / max(1, len(w | kw)) >= 0.35:
            return "repeats %s" % k["at"]
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--title", required=True)
    ap.add_argument("--srt", required=True)
    ap.add_argument("--facts", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--count", type=int, default=45)
    ap.add_argument("--meta", help="meta.json from gather.py (cast list, extra titles)")
    ap.add_argument("--from-raw", action="store_true", help="re-run the checks on <out>.raw.txt without calling the LLM")
    ap.add_argument("--match", action="append", default=[], help="extra title strings the player may report")
    ap.add_argument("--review-only", action="store_true", help="run only the spoiler review on the existing --out file")
    ap.add_argument("--no-review", action="store_true", help="skip the spoiler review")
    ap.add_argument("--strict", action="store_true", help="add the strict last edit (for runs nobody checks by hand)")
    ap.add_argument("--names", help="file with the film's character names, one per line (the strict check uses them)")
    ap.add_argument("--strict-only", action="store_true", help="run only the strict last edit on the existing --out file")
    ap.add_argument("--more", action="store_true", help="write another batch into the gaps of the existing --out file and add what passes the checks")
    a = ap.parse_args()

    rows = load_srt(a.srt)
    end = rows[-1][0]
    subs = "\n".join("[%s] %s" % (hms(s), t) for s, t in rows)
    facts = open(a.facts, encoding="utf-8").read()
    if a.review_only:
        doc = json.load(open(a.out))
        before = len(doc["cues"])
        doc["cues"], spoiled = spoiler_review(doc["cues"], subs, a.title, end, a.out + ".review.txt")
        doc["dropped"] = doc.get("dropped", []) + spoiled
        doc["reviewed"] = time.strftime("%Y-%m-%d %H:%M")
        json.dump(doc, open(a.out, "w"), indent=1, ensure_ascii=False)
        report(a.out, doc["cues"], before, spoiled)
        return
    names = []                                  # character names, for the strict check: from the cast list ("X as Y") and --names
    if a.meta and os.path.exists(a.meta):
        names += [c.split(" as ", 1)[1] for c in json.load(open(a.meta)).get("cast", []) if " as " in c]
    if a.names and os.path.exists(a.names):
        names += [l.strip() for l in open(a.names, encoding="utf-8") if l.strip()]
    if a.strict_only:
        doc = json.load(open(a.out))
        before = len(doc["cues"])
        doc["cues"], cut0 = story_check(doc["cues"], rows, a.title, a.out + ".story.txt", names)
        doc["cues"], cut = strict_review(doc["cues"], rows, a.title, a.out + ".strict.txt")
        cut = cut0 + cut
        doc["dropped"] = doc.get("dropped", []) + cut
        doc["strict"] = time.strftime("%Y-%m-%d %H:%M")
        json.dump(doc, open(a.out, "w"), indent=1, ensure_ascii=False)
        report(a.out, doc["cues"], before, cut)
        return
    cast = ""
    if a.meta:
        meta = json.load(open(a.meta))
        cast = "CAST: " + "; ".join(meta.get("cast", [])) + "\nDIRECTOR: " + meta.get("director", "") + "\n"
        if meta.get("focus"):
            cast += "VIEWER'S INTEREST: " + meta["focus"] + "\n"
        if meta.get("original_title") and meta["original_title"] != a.title:
            a.match.append(meta["original_title"])
    user = ("FILM: %s\n%sRUNNING TIME (last subtitle): %s\nBUBBLES WANTED: about %d\n\n=== FACTS ===\n%s\n\n=== SUBTITLES ===\n%s\n"
            % (a.title, cast, hms(end), a.count, facts, subs))
    old = json.load(open(a.out)) if a.more else None
    tag = ".more" if old else ""
    if old:
        user += ("\n=== ALREADY WRITTEN (do not repeat any of these; write NEW bubbles that fall in the gaps between them, "
                 "and favour the VIEWER'S INTEREST if one is given) ===\n%s\n" % "\n".join("[%s] %s" % (c["at"], c["text"]) for c in old["cues"]))
    if a.from_raw:
        out = open(a.out + tag + ".raw.txt").read()
    else:
        for attempt in (1, 2, 3):               # the model now and then answers with nothing at all; ask again
            out = llm(SYSTEM, user, 0.6, 9000)
            open(a.out + tag + ".raw.txt", "w").write(out)
            if any(it.get("text") for it in objects(out)):
                break
            print("attempt %d returned no bubbles (%r), retrying" % (attempt, out[:80]), file=sys.stderr)
    items = [it for it in objects(out) if it.get("text") and (it.get("line") or it.get("t"))]
    if not items:
        sys.exit("the model returned no usable bubbles; see %s.raw.txt" % a.out)
    starts = sorted({s0 for s0, _ in rows})

    def anchor(it):
        """Bubble time = 3 s after the subtitle line it names; a time that is not a real line snaps to the nearest one."""
        want = parse_t(it.get("line") or it.get("t"))
        near = min(starts, key=lambda x: abs(x - want))
        return (near if abs(near - want) <= 20 else want) + 3

    cues, last = [], -999
    for it in sorted(items, key=anchor):
        t = anchor(it)
        text = " ".join(str(it["text"]).split())
        if t - last < GAP or t > end + 120 or not text:
            continue
        ev = " ".join(str(it.get("evidence", "")).split())
        # crude grounding check: do the evidence words appear in the facts file?
        ew = [w for w in re.findall(r"[A-Za-z0-9]{4,}", ev.lower())]
        hit = sum(1 for w in ew if w in facts.lower()) / max(1, len(ew))
        cues.append({"t": t, "at": hms(t), "text": text, "why_here": it.get("why_here", ""), "evidence": ev,
                     "evidence_match": round(hit, 2)})
        last = t
    cues, dropped = quality_filter(cues, facts)
    if old:                                     # only what fits between the existing bubbles goes on to the review
        fit = []
        for c in cues:
            why = clashes(c, old["cues"])
            (dropped if why else fit).append(dict(c, dropped=why) if why else c)
        cues = fit
    doc = {"title": a.title, "match": [a.title] + a.match, "generated": time.strftime("%Y-%m-%d %H:%M"),
           "model": LLM_MODEL, "cues": cues, "dropped": dropped}
    if not a.no_review and cues:
        doc["cues"], spoiled = spoiler_review(cues, subs, a.title, end, a.out + tag + ".review.txt")
        doc["dropped"] = dropped = dropped + spoiled
        doc["reviewed"] = time.strftime("%Y-%m-%d %H:%M")
    if a.strict and doc["cues"]:
        doc["cues"], cut0 = story_check(doc["cues"], rows, a.title, a.out + tag + ".story.txt", names)
        doc["cues"], cut = strict_review(doc["cues"], rows, a.title, a.out + tag + ".strict.txt")
        doc["dropped"] = dropped = dropped + cut0 + cut
        doc["strict"] = time.strftime("%Y-%m-%d %H:%M")
    if old:
        merged = list(old["cues"])
        for c in doc["cues"]:                   # the review may have moved some; check the fit again
            why = clashes(c, merged)
            if why:
                dropped.append(dict(c, dropped=why))
            else:
                merged.append(dict(c, batch=2))
        added = len(merged) - len(old["cues"])
        doc = dict(old, cues=sorted(merged, key=lambda c: c["t"]), dropped=old.get("dropped", []) + dropped,
                   more=time.strftime("%Y-%m-%d %H:%M"))
        print("added %d bubbles to the %d already there" % (added, len(old["cues"])), file=sys.stderr)
    json.dump(doc, open(a.out, "w"), indent=1, ensure_ascii=False)
    report(a.out, doc["cues"], len(items), dropped)


def report(path, cues, before, dropped):
    print("wrote %s: %d cues kept of %d" % (path, len(cues), before), file=sys.stderr)
    for c in cues:
        if c.get("strict_from"):
            print("  trimmed %s (%s): %s\n        -> %s" % (c["at"], c.get("strict_fault", ""), c["strict_from"][:110], c["text"][:140]), file=sys.stderr)
        if c.get("moved_from"):
            print("  moved %s -> %s (held until the film shows: %s): %s" % (c["moved_from"], c["at"], c["spoiler_of"][:60], c["text"][:70]), file=sys.stderr)
    for d in dropped:
        print("  dropped %s (%s): %s" % (d["at"], d["dropped"][:70], d["text"][:90]), file=sys.stderr)


if __name__ == "__main__":
    main()
