#!/usr/bin/env python3
"""Big-play heads-ups for a recorded sports game.

    find_plays.py --srt work/<slug>/subs.srt --league NFL --title "Team A vs Team B" --out cues/plays/<slug>.json

Reads the broadcast's captions a few minutes at a time and asks the LLM where the big plays are. The player shows
"Heads-up: big play coming." shortly before each (popup.py, add_plays). The bubble never says what happens.
The output file holds times, a strength (2 = big gain or stop, 3 = score or turnover) and which of the two teams the
play is good for ("for": 0 or 1), but no description. The model's raw answers, which do describe the plays, stay in the
work folder. The screen flash that goes with a heads-up is tinted towards the colour of the team it is good for,
to find out whether a viewer can be trained to tell from the colour whose play it is; "tints" holds one colour per team.
"""
import argparse, colorsys, json, os, re, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import gather      # noqa: E402
import gen_sports  # noqa: E402

WINDOW, OVERLAP = 300, 25      # seconds of captions per question
LEAD = 22                      # the heads-up comes this long before the caption line that starts calling the play
                               # (live captions run a few seconds behind the picture, so about 15 s before the play)
MIN_GAP = 75                   # two heads-ups closer than this become one
MAX_PLAYS = 18
BASE = (255, 213, 79)          # the heads-up's own yellow (#FFD54F)
TINT = float(os.environ.get("PLAY_TINT", "0.1"))    # how far the flash goes from yellow towards the team's colour (0..1)
LONE = 240                     # a level-2 play gets a heads-up only when no other one is within this many seconds

PROMPT = """Below is part of the TV commentary (closed captions, each line with its time) of a recorded {league} game, {title}.

List the moments in this part that a viewer who looked away would be sorry to have missed. A "big play" here means
something out of the ordinary, not every score:
- level 3: a turnover (interception, lost fumble), a blocked kick, a safety, a return for a score, a trick play, a
  touchdown or gain of about 40 yards or more in one play, a catch, run or hit the commentators get loud about, a
  fight, a scuffle or an ejection, a disputed call or a review that overturns one and matters, a play that decides or
  ties the game in the last minutes;
- level 2: a gain of about 25 to 40 yards, a fourth-down try that matters, a sack or stop that swings the game, a
  goal-line stand, a heated exchange between players or coaches.
Do NOT list the ordinary end of a drive: a short run or pass into the end zone after a long march, a routine field
goal, a stop on third down. List one of those only when it decides the game late or is spectacular in itself.
Do NOT list: ordinary first downs, routine penalties, punts, extra points, replays and talk about earlier plays,
highlights of other games, studio talk, adverts.

For each, give the time of the caption line where the commentators START calling that play as it happens (the snap,
the drop back, the kick), not the celebration or the replay after it. If the part holds no big play, answer with nothing.
"for" is the team the play is GOOD for: the team that scores, gains, takes the ball away or makes the stop. Use
exactly "{team0}" or "{team1}", or "" when you cannot tell or when it is good for neither (a fight, a disputed call).
One JSON object per line and nothing else: {{"t": "<h:mm:ss of that line>", "level": 2 or 3, "for": "<team>", "what": "<three or four words>"}}

{lines}"""


def secs(s):
    p = [int(x) for x in s.strip().split(":")]
    return p[-1] + 60 * (p[-2] if len(p) > 1 else 0) + 3600 * (p[-3] if len(p) > 2 else 0)


COLOURS = """What are the two main team colours of each of these {league} teams, as hex codes? The colour named first is the
team's primary colour. Answer with one JSON object per line and nothing else: {{"team": "<name as given>", "colours": ["#RRGGBB", "#RRGGBB"]}}

{team0}
{team1}"""


def hue_of(hexcode):
    """-> (hue 0..1, how vivid 0..1) of '#RRGGBB', or None for black, white and greys."""
    m = re.fullmatch(r"#?([0-9a-fA-F]{6})", hexcode.strip())
    if not m:
        return None
    r, g, b = (int(m.group(1)[i:i + 2], 16) / 255.0 for i in (0, 2, 4))
    h, sat, val = colorsys.rgb_to_hsv(r, g, b)
    return (h, sat * max(val, 0.35)) if sat >= 0.25 and val >= 0.08 else None


def tints(colours):
    """Two flash colours, one per team: yellow moved a little towards a strong version of a team colour. A colour too
    close to the yellow itself, or to the other team's, is passed over for the team's next one, so the two can be told apart."""
    base_h = colorsys.rgb_to_hsv(*(c / 255.0 for c in BASE))[0]

    def far(a, b):
        return min(abs(a - b), 1 - abs(a - b))

    cand = [[h for h in (hue_of(c) for c in cs) if h and far(h[0], base_h) > 0.07] for cs in colours]
    best, pick = -1, None
    for i, a in enumerate(cand[0] or [None]):
        for j, b in enumerate(cand[1] or [None]):
            d = far(a[0], b[0]) if a and b else 0.2
            score = d - 0.03 * (i + j)                    # prefer the primary colours when they differ enough
            if score > best:
                best, pick = score, (a, b)
    if pick[0] and pick[1] and far(pick[0][0], pick[1][0]) < 0.05:
        pick = (pick[0], None)                             # same colour: the first team gets the tint, the second plain yellow
    out = []
    for h in pick:
        if not h:
            out.append("")
            continue
        r, g, b = colorsys.hsv_to_rgb(h[0], 1.0, 1.0)
        mix = [round(BASE[k] * (1 - TINT) + 255 * c * TINT) for k, c in enumerate((r, g, b))]
        out.append("#%02X%02X%02X" % tuple(mix))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--srt", required=True)
    ap.add_argument("--title", required=True)
    ap.add_argument("--league", default="")
    ap.add_argument("--out", required=True)
    ap.add_argument("--raw", help="where the model's raw answers go (default: beside the captions)")
    ap.add_argument("--reuse", action="store_true", help="do not ask the model again; work from the raw answers of the last run")
    a = ap.parse_args()
    rows = gen_sports.read_srt(a.srt)
    teams = ([t.strip() for t in re.split(r"\s+(?:vs\.?|v\.?|@|at)\s+", a.title) if t.strip()] + ["", ""])[:2]

    def side(x):
        f = str(x.get("for") or "").strip().lower()
        return 0 if f and f == teams[0].lower() else 1 if f and f == teams[1].lower() else -1
    if len(rows) < 50:
        sys.exit("too few caption lines")
    raw = a.raw or os.path.join(os.path.dirname(a.srt), "plays.raw.txt")
    end, found, start = rows[-1][0], [], 0.0
    if a.reuse:
        for x in gen_sports.json_lines(open(raw).read()):
            try:
                if int(x.get("level", 0)) >= 2:
                    found.append((secs(str(x["t"])), min(int(x["level"]), 3), side(x)))
            except (KeyError, ValueError):
                pass
        start = end
    else:
        open(raw, "w").close()
    while start < end:
        part = [(t, x) for t, x in rows if start <= t < start + WINDOW + OVERLAP]
        if len(part) >= 5:
            lines = "\n".join("%s  %s" % (gen_sports.hms(t), x) for t, x in part)
            out = gen_sports.ask(PROMPT.format(league=a.league or "sports", title=a.title, lines=lines, team0=teams[0], team1=teams[1]), raw,
                                 "%s-%s" % (gen_sports.hms(start), gen_sports.hms(start + WINDOW)), 500)
            for x in gen_sports.json_lines(out):
                try:
                    t, level = secs(str(x["t"])), int(x.get("level", 2))
                except (KeyError, ValueError):
                    continue
                if part[0][0] - 2 <= t <= part[-1][0] + 2 and level >= 2:
                    found.append((t, min(level, 3), side(x)))
        start += WINDOW
    found.sort()
    plays = []
    for t, level, who in found:                            # the same play seen in two windows, or a lead-up and its score
        if plays and t - plays[-1][0] < MIN_GAP:
            if level > plays[-1][1]:
                plays[-1] = (t, level, who)                # the heads-up belongs to the stronger of the two
        else:
            plays.append((t, level, who))
    strong = [p for p in plays if p[1] == 3]
    for p in plays:                                        # a level-2 play only where no other heads-up is near
        if p[1] == 2 and len(strong) < MAX_PLAYS and all(abs(p[0] - q[0]) >= LONE for q in strong):
            strong.append(p)
    plays = sorted(strong)

    tint, craw = ["", ""], os.path.join(os.path.dirname(raw), "colours.raw.txt")
    if all(teams):
        try:
            if not (a.reuse and os.path.exists(craw)):
                open(craw, "w").close()
                gen_sports.ask(COLOURS.format(league=a.league or "sports", team0=teams[0], team1=teams[1]), craw, "colours", 200)
            got = {str(x.get("team", "")).strip().lower(): [c for c in x.get("colours", []) if isinstance(c, str)][:3]
                   for x in gen_sports.json_lines(open(craw).read())}
            tint = tints([got.get(teams[0].lower(), []), got.get(teams[1].lower(), [])])
        except Exception as e:
            print("no team colours:", e, file=sys.stderr)
    doc = {"title": a.title, "made": time.strftime("%Y-%m-%d %H:%M"), "lead": LEAD, "teams": teams, "tints": tint,
           "plays": [{"t": max(5.0, t - LEAD), "at": gen_sports.hms(max(5, t - LEAD)), "level": level, "for": who}
                     for t, level, who in plays]}
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    tmp = a.out + ".part"
    with open(tmp, "w") as f:
        json.dump(doc, f, indent=1)
    os.replace(tmp, a.out)
    print("%d big plays (%d of level 3, %d with a team) in %s of captions; flash tints %s -> %s" % (
        len(plays), sum(1 for p in plays if p[1] == 3), sum(1 for p in plays if p[2] >= 0), gen_sports.hms(end), tint, a.out))


if __name__ == "__main__":
    main()
