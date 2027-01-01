#!/usr/bin/env python3
"""Long-take finder: reads per-frame difference data of a film and lists the shots that run a long time without a cut.

Input is what add_film.sh writes to work/<film>/frames.txt:
    ffmpeg -i <film> -an -sn -vf "scale=320:-2,format=gray,scdet=threshold=0,metadata=print:file=-" -f null -
(one `frame:N pts:.. pts_time:T` line and one `lavfi.scd.mafd=X` line per frame; mafd = how much the picture changed
from the frame before, 0-100).

    find_takes.py --frames work/<film>/frames.txt --out cues/takes/<film>.json [--srt work/<film>/subs.srt]
                  [--min 60] [--list 30]

A cut is a one-frame spike in mafd well above the frames around it. A shot is reported as a take when it lasts
--list seconds or more; it is marked "sure" (and so announced by the player) only when it lasts --min seconds or
more AND there is not even a weak spike inside it. That is deliberately strict: a missed long take costs nothing,
an announced one that turns out to have cuts in it looks silly. A fade through black is caught (the still black
frames end the shot). Not caught: dissolves (two shots joined by one count as a single shot), and cuts hidden on
purpose (which is the point of a stitched "oner").
Shots after the last line of dialogue (credits) and shots where nothing moves (title cards, black) are left out.
To overrule it for one take, set "sure" and add "by_hand": "<why>" in the output file; a re-run keeps that.
Stdlib only.
"""
import argparse, bisect, json, os, re, time

ap = argparse.ArgumentParser()
ap.add_argument("--frames", required=True)
ap.add_argument("--out", required=True)
ap.add_argument("--srt")
ap.add_argument("--title", default="")
ap.add_argument("--min", type=float, default=60, help="shortest shot the player announces, seconds")
ap.add_argument("--list", type=float, default=30, help="shortest shot written to the file at all, seconds")
a = ap.parse_args()

T, M = [], []
cur = None
for line in open(a.frames, errors="replace"):
    if line.startswith("frame:"):
        m = re.search(r"pts_time:([0-9.]+)", line)
        cur = float(m.group(1)) if m else None
    elif line.startswith("lavfi.scd.mafd=") and cur is not None:
        T.append(cur); M.append(float(line.split("=", 1)[1])); cur = None
n = len(T)
if n < 1000:
    raise SystemExit("only %d frames in %s" % (n, a.frames))
fps = (n - 1) / (T[-1] - T[0])
W = 12                                              # frames looked at on each side


def around(i):
    nb = sorted(M[max(0, i - W):i] + M[i + 1:i + 1 + W])
    return nb[len(nb) // 2] if nb else 0.0


hard, weak = [], []                                 # frame numbers where a new shot starts / might start
for i in range(1, n):
    v = M[i]
    if v < 1.0:
        continue
    med = around(i)
    if v >= max(4.0, 3 * med + 2.0):
        hard.append(i)
    elif v >= max(1.5, 2.2 * med + 0.8):
        weak.append(i)

# A stretch where the picture does not change at all (digital black between scenes, a title card) also ends a shot:
# real camera footage never repeats a frame exactly (grain, noise), so this catches a fade through black, which has
# no one-frame jump. Without it, studio logos plus the opening shot counted as one 69 s "take" (Greyhound).
still, i = [], 1
while i < n:
    if M[i] < 0.01:
        j = i
        while j < n and M[j] < 0.01:
            j += 1
        if j - i >= 6:
            still += [i, j]
        i = j
    else:
        i += 1

last_line = None
# A cut on its own is usually just a reverse angle. Suggest a scene transition
# only for a fade or a pronounced cut in a sustained break in the dialogue.
transitions = {T[b] for b in still[1::2] if b < n}
if a.srt and os.path.exists(a.srt):
    stamp = r"(\d+):(\d\d):(\d\d)[,.](\d+)"

    def seconds(h, mi, s, ms):
        return int(h) * 3600 + int(mi) * 60 + int(s) + int(ms[:3].ljust(3, "0")) / 1000

    cuts = [T[b] for b in hard if M[b] >= 10.0]
    with open(a.srt, errors="replace") as f:
        for match in re.finditer(stamp + r"\s*-->\s*" + stamp, f.read()):
            start, end = seconds(*match.groups()[:4]), seconds(*match.groups()[4:])
            if last_line is not None and start - last_line >= 6:
                k = bisect.bisect_right(cuts, start) - 1
                if k >= 0 and cuts[k] > last_line:
                    transitions.add(cuts[k])
            last_line = max(last_line or 0, end)


def hms(x):
    x = int(x)
    return "%d:%02d:%02d" % (x // 3600, x % 3600 // 60, x % 60)


bounds = sorted(set([0] + hard + [b for b in still if 0 < b < n] + [n]))
lengths = sorted(T[min(b, n - 1)] - T[a_] for a_, b in zip(bounds, bounds[1:]))
takes = []
wi = 0
for s, e in zip(bounds, bounds[1:]):
    start, end = T[s], T[min(e, n - 1)]
    ln = end - start
    if ln < a.list:
        continue
    inside = [w for w in weak if s + 2 < w < e - 2]
    move = sum(M[s + 1:e]) / max(1, e - s - 1)
    why = None
    if last_line is not None and start > last_line:
        why = "after the last line of dialogue (credits)"
    elif last_line is None and start > T[0] + 0.88 * (T[-1] - T[0]):
        why = "in the last 12 % of the film and no subtitles to tell where the dialogue ends (may be credits)"
    elif start > T[0] + 0.93 * (T[-1] - T[0]):
        why = "in the last 7 % of the film (credit roll; subtitles with song lyrics can run on into the credits)"
    elif move < 0.12:
        why = "nothing moves (title card or black)"
    elif inside:
        why = "%d weak spike(s) inside, first at %s: may contain a cut" % (len(inside), hms(T[inside[0]]))
    elif ln < a.min:
        why = "shorter than %d s" % a.min
    takes.append({"start": round(start, 2), "end": round(end, 2), "len": round(ln, 1), "at": hms(start),
                  "movement": round(move, 2), "weak_spikes": len(inside), "sure": why is None,
                  **({"why_not": why} if why else {})})

try:                                                # a take switched on or off by hand keeps that across re-runs
    for o in json.load(open(a.out))["takes"]:
        if "by_hand" in o:
            for t in takes:
                if abs(t["start"] - o["start"]) < 1:
                    t["sure"], t["by_hand"] = o["sure"], o["by_hand"]
                    if o["sure"]:
                        t.pop("why_not", None)
except (FileNotFoundError, KeyError, ValueError):
    pass
doc = {"title": a.title, "made": time.strftime("%Y-%m-%d %H:%M"), "frames": n, "fps": round(fps, 3),
       "shots": len(bounds) - 1, "median_shot_s": round(lengths[len(lengths) // 2], 2),
       "announce_from_s": a.min, "takes": takes,
       "sceneBreaks": sorted({round(t, 2) for t in transitions if 0 < t < (last_line or T[-1])})}
os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
json.dump(doc, open(a.out, "w"), indent=1)
print("%d frames, %.3f fps, %d shots, median shot %.1f s" % (n, fps, doc["shots"], doc["median_shot_s"]))
for t in takes:
    print("%s  %5.0f s  movement %.2f  %s" % (t["at"], t["len"], t["movement"], "ANNOUNCE" if t["sure"] else "no: " + t["why_not"]))
print("%d to announce -> %s" % (sum(t["sure"] for t in takes), a.out))
