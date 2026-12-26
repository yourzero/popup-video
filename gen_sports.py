#!/usr/bin/env python3
"""Trivia bubbles for a recorded sports game.

    gen_sports.py --title "Chicago Bears vs Green Bay Packers" --league NFL --date 2026-12-25 \
                  --srt work/<slug>/subs.srt --out work/<slug> [--name "<title as the player shows it>"]

A game has no script and its result is the spoiler, so this is not the film pipeline:
  - sources are Wikipedia only: both teams, their rivalry, the home stadium, and the people the commentators name
    most often (found in the game's caption track);
  - every sentence that mentions the season of the game or a later year is thrown away before the model sees it, so
    the bubbles can only be history and background ("not too timely"), never this game or this season;
  - bubbles about a person are shown a few seconds after the commentators name him; the rest fill the gaps evenly.
Without captions (--srt missing) only the general bubbles are made, spread evenly over --minutes.
Writes <out>/cues.json (same format as a film's), <out>/sports.log and the raw model answers.
Stdlib only; uses gather.py for Wikipedia and the LLM. Run it where the LLM and the internet are reachable.
"""
import argparse, json, os, re, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import gather  # noqa: E402

SPORT = {"nfl": "American football", "ncaaf": "American football", "ncaa football": "American football",
         "nba": "basketball", "ncaab": "basketball", "ncaa basketball": "basketball", "wnba": "basketball",
         "mlb": "baseball", "nhl": "ice hockey", "mls": "soccer"}
NOT_NAMES = set("""a an and as at but by for from he her his i if in it its let lets my no not now of oh on or our she so
that the their then there these they this those to we well what when where who why with yes you your here just all
both after before first second third fourth last next one two three big good great nice merry happy christmas new
thanks thank coming welcome back still also again even every each another other some any how was is are were will
would could should can did does do have has had been being green bay chicago kansas city los angeles san francisco
york england orleans vegas tampa super bowl pro monday sunday thursday saturday friday tuesday wednesday week""".split())
STALE = re.compile(r"\b(currently|tonight|this season|this year|this game|today|so far|as of|right now|reigning|"
                   r"defending champion|at the moment|these days|this week|this afternoon|this evening)\b", re.I)
# Easter egg: whoever wrote this roots for these, so their trivia gets a slight edge. It is asked for a little more
# warmly and it is first in line for a place on screen. It gets no pass on the checks.
EDGE = re.compile(r"\b(Purdue|Boilermakers?|Colts)\b", re.I)
HOME = "- If the source has a good fact that involves Purdue University or the Indianapolis Colts, be sure to use it.\n"
MIN_GAP = 150          # seconds between two bubbles, start to start
FIRST = 75             # nothing before this
AFTER_NAME = 7         # a person's bubble comes this long after the commentators name him


def log(*a):
    gather.log(*a)


def hms(t):
    t = int(t)
    return "%d:%02d:%02d" % (t // 3600, t % 3600 // 60, t % 60)


def read_srt(path):
    rows = []
    for b in re.split(r"\n\s*\n", open(path, encoding="utf-8", errors="replace").read().strip()):
        m = re.search(r"(\d+):(\d\d):(\d\d)[,.](\d+)\s*-->", b)
        if m:
            t = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) + int(m.group(4)[:3].ljust(3, "0")) / 1000
            text = " ".join(l.strip() for l in b.split("\n") if "-->" not in l and not l.strip().isdigit())
            text = re.sub(r"<[^>]+>|\[[A-Z .']+\]|>>", " ", text)
            rows.append((t, " ".join(text.split())))
    return rows


def scrub(text, banned):
    """Keep only sentences that mention no banned year and make no claim about the present."""
    keep = []
    for s in re.split(r"(?<=[.!?])\s+|\n+", text):
        s = s.strip()
        if len(s) < 25 or s.startswith("=") or any(y in s for y in banned) or STALE.search(s):
            continue
        keep.append(s)
    return " ".join(keep)


class Wiki:
    """Wikipedia through gather.py, kept on disk (a rerun asks for nothing twice) and patient with rate limits."""

    def __init__(self, path):
        self.path = path
        try:
            self.d = json.load(open(path))
        except (OSError, ValueError):
            self.d = {}

    def get(self, kind, arg):
        key = kind + ":" + arg
        if key not in self.d:
            fn = gather.wiki_extract if kind == "page" else gather.t_wiki_search
            for wait in (0, 45, 90):
                time.sleep(wait + 1.5)
                try:
                    self.d[key] = fn(arg)
                    break
                except Exception as e:
                    log("wikipedia %s %r failed: %s" % (kind, arg, e))
            else:
                return (None, None) if kind == "page" else []
            with open(self.path, "w") as f:
                json.dump(self.d, f)
        return self.d[key]

    def page(self, title):
        return tuple(self.get("page", title))

    def search(self, query):
        return self.get("search", query)


def ask(prompt, raw, tag, max_tokens=3500):
    out = gather.llm([{"role": "user", "content": prompt}], max_tokens=max_tokens).get("content") or ""
    with open(raw, "a") as f:
        f.write("===== %s =====\n%s\n\n" % (tag, out))
    return out


def json_lines(out):
    got = []
    for line in out.splitlines():
        m = re.search(r"\{.*\}", line)
        if m:
            try:
                got.append(json.loads(m.group(0)))
            except ValueError:
                pass
    return got


def candidates(rows):
    """Capitalised two-word names in the captions, most frequent first."""
    count = {}
    text = " ".join(r[1] for r in rows)
    for m in re.finditer(r"(?=\b((?:[A-Z][a-z]+|[A-Z]\.[A-Z]\.|[A-Z][a-z]*[A-Z][a-z]+)) ((?:Mc|Mac|De|St\. )?[A-Z][a-zA-Z'\-]+)\b)", text):
        a, b = m.group(1), m.group(2)
        if a.lower().strip(".") in NOT_NAMES or b.lower() in NOT_NAMES:
            continue
        count[a + " " + b] = count.get(a + " " + b, 0) + 1
    return sorted(count.items(), key=lambda kv: -kv[1])


PEOPLE = """Below are two-word phrases that the TV commentators said during a {league} game, {title}, with how often.
Captions are imperfect. Pick the ones that are names of real people taking part in this game: players and coaches of
the two teams (not commentators, not sponsors, not places, not teams). At most {n}, the most often named first.
Answer with a JSON list of the names exactly as written below, nothing else.

{cands}"""

TEAM_FACTS = """You write bubbles for a "Pop-Up Video" style trivia track: short facts that appear on screen while someone
watches a RECORDING of a sports game: {league}, {title}, played on {date}. The viewer does not know how the game ends.

Write {n} bubbles from the SOURCE TEXT below, and only from it.

Rules:
- History and background only: how the teams began, records, traditions, the stadium, the rivalry's past, famous past
  games and players, odd facts a fan would repeat to a friend. Put the year on anything that could have changed since.
- Nothing about this game or the {season} season: no standings, form, injuries, predictions, "so far".
- No claims about the present ("currently", "still", "the current coach"). Rosters, coaches and records change.
- One fact per bubble, one or two short sentences, at most 190 characters. Plain words. No emoji, no "Did you know".
- Each bubble must make sense on its own and say exactly what the source says. Names in full on first use.
- Spread them over both teams, the rivalry and the stadium. No two bubbles on the same fact.
{home}
Answer with one JSON object per line and nothing else: {{"about": "<team name, stadium name or general>", "text": "<the bubble>"}}

SOURCE TEXT
{sources}"""

PERSON_FACTS = """You write bubbles for a "Pop-Up Video" style trivia track: short facts that appear on screen while someone
watches a RECORDING of a sports game: {league}, {title}, played on {date}. The viewer does not know how the game ends.
A bubble about a person appears just after the commentators say his name.

For each person below, write up to 2 bubbles from that person's SOURCE TEXT, and only from it. If the text is about a
different person than someone taking part in this game, or holds nothing worth a bubble, write none for him.

Rules:
- Background only: where he grew up, college, the draft, earlier teams, records and awards with their year, odd facts.
- Nothing about this game or the {season} season, no injuries, no form, no predictions.
- No claims about the present ("currently", "is the starting ..."). Say what happened and when.
- One fact per bubble, one or two short sentences, at most 190 characters. Plain words. No emoji, no "Did you know".
- Use the person's full name in the bubble. Say exactly what the source says.
{home}
Answer with one JSON object per line and nothing else: {{"about": "<the person's name exactly as in the heading>", "text": "<the bubble>"}}

{sources}"""

REVIEW = """These bubbles will appear on screen while someone watches a RECORDING of {league}, {title}, played on {date}.
The viewer does not know how the game ends, and the bubbles may only hold history and background.

Judge each bubble on its own. Most should stay: a fact about a person's youth, college, draft or earlier career is
exactly what is wanted. Drop a bubble only when it:
- says or hints anything about this game, the {season} season or anything later;
- states something about the present that may no longer be true (someone's current job or team, a record "still" held);
- repeats a fact an earlier bubble already gave;
- cannot be understood on its own.
Answer with one JSON object per bubble you drop and nothing else: {{"n": <its number>, "why": "<the reason, a few words>"}}
No output at all is fine when none should go.

{items}"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--title", required=True, help='"Team A vs Team B"')
    ap.add_argument("--name", help="the title as the player shows it (goes into the cue file's match list)")
    ap.add_argument("--league", default="")
    ap.add_argument("--date", required=True, help="YYYY-MM-DD, the day of the game")
    ap.add_argument("--srt", help="the game's caption track")
    ap.add_argument("--minutes", type=float, help="length of the recording, when there are no captions")
    ap.add_argument("--out", required=True)
    ap.add_argument("--people", type=int, default=14)
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    gather.LOG = open(os.path.join(a.out, "sports.log"), "a")
    wiki = Wiki(os.path.join(a.out, "wiki-cache.json"))
    raw = os.path.join(a.out, "sports.raw.txt")
    open(raw, "w").close()

    year, month = int(a.date[:4]), int(a.date[5:7])
    season = year if month >= 8 else year - 1              # a season that runs over New Year is named for its first year
    banned = [str(y) for y in range(season, year + 2)]
    season_txt = "%d" % season if month >= 8 else "%d-%02d" % (season, year % 100)
    teams = [t.strip() for t in re.split(r"\s+(?:vs\.?|v\.?|@|at)\s+", a.title) if t.strip()][:2]
    sport = SPORT.get(a.league.lower(), a.league or "sport")
    rows = read_srt(a.srt) if a.srt and os.path.exists(a.srt) else []
    length = rows[-1][0] if rows else (a.minutes or 150) * 60
    log("game: %s | %s | %s | season %s | teams %s | captions: %d lines, %s long" % (a.title, a.league, a.date, season_txt, teams, len(rows), hms(length)))
    fmt = dict(league=a.league or sport, title=a.title, date=a.date, season=season_txt, home=HOME)

    # ---- sources: teams, rivalry, stadium
    src, used = [], []
    for t in teams:
        name, text = wiki.page(t)
        if not text:
            hits = wiki.search("%s %s team" % (t, sport))
            name, text = wiki.page(hits[0]["title"]) if hits else (None, None)
        if text:
            m = re.search(r"home games at (?:the )?([A-Z][A-Za-z.'&\- ]{3,40}?)(?:,| in | on | since|\.| \()", text)
            src.append(("TEAM: " + name, scrub(text, banned)[:16000]))
            used.append(name)
            if m and len(src) == 1:                        # the first team in the title is the home team
                sn, st = wiki.page(m.group(1).strip())
                if st:
                    src.append(("STADIUM: " + sn, scrub(st, banned)[:7000]))
                    used.append(sn)
    if len(teams) == 2:
        for h in wiki.search("%s %s rivalry" % (teams[0], teams[1]))[:4]:
            if "rivalry" in h["title"].lower() and all(t.split()[-1].lower() in h["title"].lower() for t in teams):
                rn, rt = wiki.page(h["title"])
                if rt:
                    src.append(("RIVALRY: " + rn, scrub(rt, banned)[:12000]))
                    used.append(rn)
                break
    log("general sources:", ", ".join("%s (%d chars)" % (n, len(t)) for n, t in src))
    facts = []
    if src:
        out = ask(TEAM_FACTS.format(n=26, sources="\n\n".join("--- %s ---\n%s" % s for s in src), **fmt), raw, "teams", 4500)
        facts = [dict(f, kind="general") for f in json_lines(out) if f.get("text")]
    log("general bubbles written:", len(facts))

    # ---- people the commentators name
    people, mentions = [], {}
    if rows:
        cands = candidates(rows)[:70]
        out = ask(PEOPLE.format(n=a.people, cands="\n".join("%s (%d)" % c for c in cands), **fmt), raw, "people", 600)
        try:
            picked = json.loads(re.search(r"\[.*\]", out, re.S).group(0))
        except Exception:
            picked = []
        known = dict(cands)
        people = [p for p in picked if isinstance(p, str) and p in known][:a.people]
        log("people named most:", ", ".join("%s (%d)" % (p, known[p]) for p in people))
        psrc = []
        for p in people:
            last = p.split()[-1]
            times = [t for t, x in rows if p in x]
            if len(times) < 3 and len(last) >= 6:
                times = sorted(set(times + [t for t, x in rows if re.search(r"\b%s\b" % re.escape(last), x)]))
            mentions[p] = times
            hits = wiki.search("%s %s" % (p, sport))
            hit = next((h for h in hits if last.lower() in h["title"].lower() and "list of" not in h["title"].lower()), None)
            if not hit:
                continue
            name, text = wiki.page(hit["title"])
            if not text or not any(w in text for w in (sport, a.league or sport, teams[0], teams[-1])):
                continue
            psrc.append("=== %s ===  (Wikipedia: %s)\n%s" % (p, name, scrub(text, banned)[:3200]))
            used.append(name)
        for i in range(0, len(psrc), 5):
            out = ask(PERSON_FACTS.format(sources="\n\n".join(psrc[i:i + 5]), **fmt), raw, "people %d" % i, 2500)
            facts += [dict(f, kind="person") for f in json_lines(out) if f.get("text") and f.get("about") in people]
        log("bubbles after the people step:", len(facts))

    # ---- checks: by rule, then by the model
    dropped, ok, seen = [], [], set()
    for f in facts:
        text = " ".join(str(f["text"]).split())
        key = re.sub(r"[^a-z0-9]+", " ", text.lower())[:60]
        why = ("mentions %s or later" % season if any(y in text for y in banned) else
               "claims something about the present" if STALE.search(text) else
               "too long" if len(text) > 230 else "too short" if len(text) < 40 else "duplicate" if key in seen else "")
        if why:
            dropped.append({"text": text, "why": why})
            continue
        seen.add(key)
        ok.append(dict(f, text=text))
    if ok:
        out = ask(REVIEW.format(items="\n".join("%d. %s" % (i + 1, f["text"]) for i, f in enumerate(ok)), **fmt), raw, "review", 1500)
        bad = {}
        for x in json_lines(out):
            if isinstance(x.get("n"), int) and str(x.get("why") or "").strip():
                bad[x["n"]] = str(x["why"])[:120]
        if len(bad) > len(ok) // 2:                        # a review that throws out most of them has misread its job
            log("the review wanted to drop %d of %d; ignored" % (len(bad), len(ok)))
            bad = {}
        dropped += [{"text": f["text"], "why": "review: " + bad[i + 1]} for i, f in enumerate(ok) if i + 1 in bad]
        ok = [f for i, f in enumerate(ok) if i + 1 not in bad]
    log("kept %d, dropped %d" % (len(ok), len(dropped)))

    # ---- timing
    end = length * 0.95
    placed = []

    def free(t):
        return FIRST <= t <= end and all(abs(t - c["t"]) >= MIN_GAP for c in placed)

    def put(t, f):
        placed.append({"t": round(t, 1), "at": hms(t), "text": f["text"], "about": f.get("about", "general")})

    per = {}
    for f in ok:
        if f["kind"] == "person":
            per.setdefault(f["about"], []).append(f)
    late = []
    for p in per:
        per[p].sort(key=lambda f: not EDGE.search(f["text"]))          # stable: a favourite goes first, the rest keep their order
    for p in sorted(per, key=lambda p: (not EDGE.search(per[p][0]["text"]), (mentions.get(p) or [1e9])[0])):
        t0 = next((t + AFTER_NAME for t in mentions.get(p, []) if free(t + AFTER_NAME)), None)
        if t0 is not None:
            put(t0, per[p][0])
            if len(per[p]) > 1:
                late.append((p, t0, per[p][1]))
    for p, t0, f in late:                                  # a second bubble on the same person, at least 25 minutes later
        t1 = next((t + AFTER_NAME for t in mentions.get(p, []) if t > t0 + 1500 and free(t + AFTER_NAME)), None)
        if t1 is not None:
            put(t1, f)
    general = [f for f in ok if f["kind"] == "general"]
    by = {}
    for f in general:
        by.setdefault(f.get("about", "general"), []).append(f)
    order = []
    while any(by.values()):                                # take turns between the teams, the stadium, the rivalry
        for k in list(by):
            if by[k]:
                order.append(by[k].pop(0))
    order.sort(key=lambda f: not EDGE.search(f["text"]))   # stable: favourites pick their gap first
    for f in order:                                        # each goes into the middle of the widest gap left
        edges = sorted([FIRST - MIN_GAP] + [c["t"] for c in placed] + [end + MIN_GAP])
        gap, lo = max((b - x, x) for x, b in zip(edges, edges[1:]))
        if gap < 2 * MIN_GAP + 60:
            dropped.append({"text": f["text"], "why": "no room left"})
            continue
        put(lo + gap / 2, f)
    placed.sort(key=lambda c: c["t"])
    name = a.name or a.title
    doc = {"title": name, "match": [name], "kind": "sports", "league": a.league, "date": a.date,
           "made": time.strftime("%Y-%m-%d %H:%M"), "sources": used, "cues": placed, "dropped": dropped}
    tmp = os.path.join(a.out, "cues.json.part")
    with open(tmp, "w") as f:
        json.dump(doc, f, indent=1, ensure_ascii=False)
    os.replace(tmp, os.path.join(a.out, "cues.json"))
    log("wrote %d bubbles (%d about people) to %s" % (len(placed), sum(1 for c in placed if c["about"] in per), a.out))


if __name__ == "__main__":
    main()
