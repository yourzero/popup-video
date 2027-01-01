#!/usr/bin/env python3
"""Automatic runner: makes the bubbles for a film that is being watched and has none (container `popup-auto`).

The player (popup.py) leaves a request in the shared state folder when a film has played for a minute without a cue
file. This runner then, one film at a time:
  1. finds the film in the Jellyfin library (by item id, or by exact title for films played in another app);
     only films, only ones that are in the library;
  2. gets the dialogue: a text subtitle track through the Jellyfin API; when the film has only image subtitles, a
     download (get_subs.py), sync-checked against the timings of the image track when Jellyfin can hand that out;
  3. runs gather.py (research) and gen_cues.py --strict (bubbles, with the two extra checks that stand in for a
     person reading them), installs cues/<slug>.json, then tries one more batch for the gaps.
It tells the viewer what it is doing through say-*.json files the player shows as bubbles.

Nobody reads these bubbles before they are shown; that is what --strict is for, and why the file says "auto".
Limits: one film at a time, AUTO_PER_DAY films a day (default 8), one retry per film per day, nothing while the
LLM server does not answer. No long-take scan (that needs ffmpeg on the film file; run add_takes.sh by hand).

Needs no Docker socket and no access to the film files: it runs as an ordinary user with the project folder read-only
and only work/, cues/ and the state folder writable. Stdlib only. See README.md.
"""
import json, os, re, struct, subprocess, sys, threading, time, urllib.parse, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)                        # python -I leaves the script's folder out
import popup                                    # slug, norm, log, JF_URL, JF_KEY, CUES, STATE

STATE = popup.STATE or "/state"
WORK = os.environ.get("WORK", os.path.join(HERE, "work"))
PER_DAY = int(os.environ.get("AUTO_PER_DAY", "8"))
LLM_MODELS = os.environ.get("LLM_MODELS_URL") or re.sub(r"/chat/completions/?$", "/models",
                 os.environ.get("LLM_URL", "http://localhost:8020/v1/chat/completions"))   # asked to see whether the LLM server is up
TEXT_CODECS = ("subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "vtt", "text")
LANGS = ["eng", "spa", "fre", "fra", "ger", "deu", "ita", "por", "dut", "nld"]
HISTORY = os.path.join(STATE, "auto-history.json")
log = popup.log


def alive():
    with open(os.path.join(STATE, "runner.alive"), "w") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S\n"))


def say(title, text):
    """A line for the viewer; the player shows it as a bubble if that film is still on."""
    name = "say-%d-%04x.json" % (time.time(), int.from_bytes(os.urandom(2), "big"))
    tmp = os.path.join(STATE, "." + name)
    with open(tmp, "w") as f:
        json.dump({"title": title, "text": text}, f)
    os.replace(tmp, os.path.join(STATE, name))
    log("say [%s]: %s" % (title, text))


def jf(path, raw=False, timeout=60):
    req = urllib.request.Request(popup.JF_URL + path, headers={"Authorization": 'MediaBrowser Token="%s"' % popup.JF_KEY})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read() if raw else json.load(r)


def resolve(req):
    """-> (Jellyfin item, None) or (None, why not). Only a film that is in the library."""
    fields = "fields=Path,ProviderIds,MediaStreams,MediaSources,People"
    jid = str(req.get("jellyfin_id") or "")
    if jid:
        if not re.fullmatch(r"[0-9a-f]{32}", jid):
            return None, "bad item id"
        items = jf("/Items?ids=%s&%s" % (jid, fields)).get("Items", [])
    else:
        title = str(req.get("title") or "")[:200]
        if not title.strip():
            return None, "no title"
        found = jf("/Items?searchTerm=%s&includeItemTypes=Movie&recursive=true&limit=20&%s" % (urllib.parse.quote(title), fields)).get("Items", [])
        items = [it for it in found if popup.norm(it.get("Name") or "") == popup.norm(title)]
        if len(items) > 1:
            return None, "more than one film with this title in the library"
    if not items:
        return None, "not in the library"
    it = items[0]
    if not it.get("Path") or not (it.get("Type") == "Movie" or is_game(it)):
        return None, "not a film"
    return it, None


def is_game(it):
    """A recorded sports game: Sportarr files them as episodes of a league and tags them with its own id."""
    return it.get("Type") == "Episode" and bool((it.get("ProviderIds") or {}).get("Sportarr"))


def make_game(req, it, title):
    """A game gets general, not-too-timely bubbles (gen_sports.py): its result is the spoiler, so nothing of this season."""
    name = it.get("Name") or title
    m = re.match(r"(.+?)\s*\((\d{4}-\d\d-\d\d)\)\s*$", name)
    teams = (m.group(1) if m else name).strip()
    date = (it.get("PremiereDate") or "")[:10] or (m.group(2) if m else "")
    league = str(it.get("SeriesName") or "")[:40]
    if not re.fullmatch(r"\d{4}-\d\d-\d\d", date) or not re.search(r"\s(vs\.?|v\.?|@|at)\s", teams):
        return log("request %r: not a game between two teams with a date; nothing to do" % title)
    slug = popup.slug("%s %s %s" % (league, date, teams))
    dst = os.path.join(popup.CUES, slug + ".json")
    if os.path.exists(dst):
        return log("request %r: %s.json is already there" % (title, slug))
    day = [x for x in history() if time.time() - x.get("t", 0) < 86400]
    if len([x for x in day if x["slug"] == slug]) >= 2:
        return log("request %r: already tried twice today (%s)" % (title, slug))
    if len(day) >= PER_DAY:
        return log("request %r: the limit of %d runs a day is reached" % (title, PER_DAY))
    if not llm_up():
        note(slug, "llm server down")
        return say(title, "No trivia for this game yet, and the trivia writer is not answering right now.")
    log("== %s: making bubbles for the game %r, asked by %s" % (slug, name, req.get("source")))
    say(title, "No trivia for this game yet. Making some now; that takes about five minutes.")
    w = os.path.join(WORK, slug)
    os.makedirs(w, exist_ok=True)
    logf, srt = os.path.join(w, "auto.log"), os.path.join(w, "subs.srt")
    args = [os.path.join(HERE, "gen_sports.py"), "--title", teams, "--name", name, "--league", league, "--date", date, "--out", w]
    msid = ((it.get("MediaSources") or [{}])[0].get("Id")) or it["Id"]
    if not re.fullmatch(r"[0-9a-f]{32}", msid):
        msid = it["Id"]
    s = pick(it.get("MediaStreams") or [], True)
    try:
        if s:                                              # the broadcast's captions: who the commentators name, and when
            log("captions: text stream %s (%s, %s)" % (s.get("Index"), s.get("Codec"), s.get("Language")))
            with open(srt, "wb") as f:
                f.write(jf("/Videos/%s/%s/Subtitles/%d/0/Stream.srt" % (it["Id"], msid, int(s["Index"])), raw=True, timeout=1200))
    except Exception as e:
        log("could not read the captions:", e)
    if os.path.exists(srt) and open(srt, encoding="utf-8", errors="replace").read().count("-->") > 50:
        args += ["--srt", srt]
    else:
        args += ["--minutes", "%.1f" % ((it.get("RunTimeTicks") or 0) / 600000000.0 or 150)]
    if run(args, logf, 1500) != 0 or not os.path.exists(os.path.join(w, "cues.json")):
        note(slug, "writing failed")
        return say(title, "Could not make trivia for this game: the writing step failed.")
    n = len(json.load(open(os.path.join(w, "cues.json"))).get("cues", []))
    if n < 4:
        note(slug, "only %d bubbles passed the checks" % n)
        return say(title, "Could not make trivia for this game: too few facts passed the checks.")
    n = install(os.path.join(w, "cues.json"), dst, [name, title])
    log("installed %s.json with %d bubbles" % (slug, n))
    say(title, "Trivia for this game is ready: %d bubbles." % n)
    plays = ""
    if "--srt" in args:                                    # heads-ups before the big plays, found in the captions
        if run([os.path.join(HERE, "find_plays.py"), "--srt", srt, "--title", teams, "--league", league,
                "--out", os.path.join(popup.CUES, "plays", slug + ".json")], logf, 1500) == 0:
            plays = ", big-play heads-ups added"
        else:
            log("the big-play step failed; the trivia stays")
    note(slug, "ok, %d bubbles (game)%s" % (n, plays))


def pick(streams, text):
    """The best subtitle stream of one kind (text or image), or None: English first, plain before hearing-impaired."""
    c = [s for s in streams if s.get("Type") == "Subtitle" and not s.get("IsForced")
         and bool(s.get("IsTextSubtitleStream") or (s.get("Codec") or "").lower() in TEXT_CODECS) == text]
    if not text:
        c = [s for s in c if (s.get("Language") or "") == "eng" and (s.get("Codec") or "").lower() in ("pgssub", "hdmv_pgs_subtitle")]
    c.sort(key=lambda s: (LANGS.index(s.get("Language")) if s.get("Language") in LANGS else 99,
                          bool(s.get("IsHearingImpaired")) or "SDH" in (s.get("DisplayTitle") or ""), s.get("Index", 0)))
    return c[0] if c else None


def pgs_times(data):
    """Presentation times (seconds) of the pictures in a .sup image subtitle file."""
    out, i = set(), 0
    while i + 13 <= len(data) and data[i:i + 2] == b"PG":
        pts, _dts, kind, size = struct.unpack(">IIBH", data[i + 2:i + 13])
        if kind == 0x16:
            out.add(round(pts / 90000.0, 3))
        i += 13 + size
    return sorted(out)


def run(args, logf, timeout=2400):
    """Run one of our own scripts; its output goes to the film's auto.log. -> exit code (124 = took too long)."""
    with open(logf, "a") as f:
        f.write("\n$ %s\n" % " ".join(args))
        f.flush()
        p = subprocess.Popen([sys.executable, "-u", "-I"] + args, stdout=f, stderr=subprocess.STDOUT, cwd="/")
        t0 = time.time()
        while p.poll() is None:
            alive()
            if time.time() - t0 > timeout:
                p.kill()
                p.wait()
                return 124
            time.sleep(5)
        return p.returncode


def install(src, dst, names):
    d = json.load(open(src))
    d["auto"] = time.strftime("%Y-%m-%d %H:%M")           # made and installed without a person reading it
    d["match"] = list(dict.fromkeys(d.get("match", []) + [n for n in names if n]))
    tmp = dst + ".part"                                   # not *.json: the player must not read a half-written file
    with open(tmp, "w") as f:
        json.dump(d, f, indent=1, ensure_ascii=False)
    os.replace(tmp, dst)
    return len(d.get("cues", []))


def history():
    try:
        return json.load(open(HISTORY))
    except (OSError, ValueError):
        return []


def note(slug, result):
    h = [x for x in history() if time.time() - x.get("t", 0) < 7 * 86400]
    h.append({"t": int(time.time()), "at": time.strftime("%Y-%m-%d %H:%M"), "slug": slug, "result": result})
    with open(HISTORY + ".part", "w") as f:
        json.dump(h, f, indent=1)
    os.replace(HISTORY + ".part", HISTORY)


def llm_up():
    try:
        urllib.request.urlopen(LLM_MODELS, timeout=10).read()
        return True
    except Exception:
        return False


def make(req):
    title = str(req.get("title") or "")[:200]
    it, why = resolve(req)
    if not it:
        log("request %r from %s: %s; nothing to do" % (title, req.get("source"), why))
        return
    if is_game(it):
        return make_game(req, it, title)
    name, year = it.get("Name") or title, it.get("ProductionYear")
    slug = popup.slug(os.path.basename(os.path.dirname(it["Path"])))
    if not slug:
        return log("request %r: no folder name" % title)
    dst = os.path.join(popup.CUES, slug + ".json")
    if os.path.exists(dst):
        return log("request %r: %s.json is already there" % (title, slug))
    day = [x for x in history() if time.time() - x.get("t", 0) < 86400]
    if len([x for x in day if x["slug"] == slug]) >= 2:
        return log("request %r: already tried twice today (%s)" % (title, slug))
    if len(day) >= PER_DAY:
        return log("request %r: the limit of %d films a day is reached" % (title, PER_DAY))
    for _ in range(30):                                   # the LLM server is sometimes down for a test or a restart
        if llm_up():
            break
        alive()
        time.sleep(30)
    else:
        note(slug, "llm server down")
        return say(title, "No trivia for this film yet, and the trivia writer is not answering right now.")

    log("== %s: making bubbles for %r (%s), asked by %s" % (slug, name, year, req.get("source")))
    say(title, "No trivia for this film yet. Making some now; that takes about five minutes.")
    w = os.path.join(WORK, slug)
    os.makedirs(w, exist_ok=True)
    logf, srt = os.path.join(w, "auto.log"), os.path.join(w, "subs.srt")
    for old in ("subs.srt", "subs.srt.source.json", "ref_times.txt"):
        if os.path.exists(os.path.join(w, old)):
            os.remove(os.path.join(w, old))
    imdb = (it.get("ProviderIds") or {}).get("Imdb") or ""
    if not re.fullmatch(r"tt\d{5,10}", imdb):
        imdb = ""
    msid = ((it.get("MediaSources") or [{}])[0].get("Id")) or it["Id"]
    if not re.fullmatch(r"[0-9a-f]{32}", msid):
        msid = it["Id"]
    streams, checked = it.get("MediaStreams") or [], True
    s = pick(streams, True)
    if s:
        log("subtitles: text stream %s (%s, %s)" % (s.get("Index"), s.get("Codec"), s.get("Language")))
        data = jf("/Videos/%s/%s/Subtitles/%d/0/Stream.srt" % (it["Id"], msid, int(s["Index"])), raw=True, timeout=1200)
        with open(srt, "wb") as f:
            f.write(data)
    elif imdb:
        ref, s = [], pick(streams, False)
        if s:                                             # the image track cannot be read, but its timings can
            try:
                log("no text track; reading the timings of image stream %s (Jellyfin reads the whole file once)" % s.get("Index"))
                alive()
                ref = pgs_times(jf("/Videos/%s/%s/Subtitles/%d/0/Stream.sup" % (it["Id"], msid, int(s["Index"])), raw=True, timeout=1500))
            except Exception as e:
                log("could not read the image track:", e)
        args = [os.path.join(HERE, "get_subs.py"), "--imdb", imdb, "--out", srt]
        if len(ref) > 100:
            with open(os.path.join(w, "ref_times.txt"), "w") as f:
                f.write("\n".join("%.3f" % t for t in ref) + "\n")
            args += ["--ref", os.path.join(w, "ref_times.txt")]
        if run(args, logf, 900) != 0:
            note(slug, "no subtitles")
            return say(title, "Could not make trivia for this film: no usable subtitles were found.")
        try:
            checked = bool(json.load(open(srt + ".source.json")).get("sync_verified"))
        except (OSError, ValueError):
            checked = False
    else:
        note(slug, "no subtitles")
        return say(title, "Could not make trivia for this film: it has no text subtitles.")
    if not os.path.exists(srt) or open(srt, encoding="utf-8", errors="replace").read().count("-->") <= 50:
        note(slug, "subtitles empty")
        return say(title, "Could not make trivia for this film: its subtitles came out empty.")

    args = [os.path.join(HERE, "gather.py"), "--title", name, "--srt", srt, "--out", w]
    if year:
        args += ["--year", str(int(year))]
    if imdb:
        args += ["--imdb", imdb]
    if run(args, logf) != 0:
        note(slug, "research failed")
        return say(title, "Could not make trivia for this film: the research step failed.")
    try:
        ftitle = json.load(open(os.path.join(w, "meta.json"))).get("title") or name
    except (OSError, ValueError):
        ftitle = name
    roles = [str(p.get("Role") or "").strip() for p in it.get("People") or [] if p.get("Type") == "Actor"]
    with open(os.path.join(w, "characters.txt"), "w", encoding="utf-8") as f:    # for the strict check: no name before the film says it
        f.write("\n".join(r[:80] for r in roles if r) + "\n")
    gen = [os.path.join(HERE, "gen_cues.py"), "--title", ftitle, "--srt", srt, "--facts", os.path.join(w, "facts.txt"),
           "--meta", os.path.join(w, "meta.json"), "--out", os.path.join(w, "cues.json"), "--strict",
           "--names", os.path.join(w, "characters.txt")]
    if run(gen, logf) != 0 or not os.path.exists(os.path.join(w, "cues.json")):
        note(slug, "writing failed")
        return say(title, "Could not make trivia for this film: the writing step failed.")
    n = len(json.load(open(os.path.join(w, "cues.json"))).get("cues", []))
    if n < 4:
        note(slug, "only %d bubbles passed the checks" % n)
        return say(title, "Could not make trivia for this film: too few facts passed the checks.")
    n = install(os.path.join(w, "cues.json"), dst, [name, title])
    log("installed %s.json with %d bubbles" % (slug, n))
    say(title, "Trivia for this film is ready: %d bubbles.%s" % (n, "" if checked else " Their timing could not be checked, so they may come early or late."))
    if run(gen + ["--more"], logf) == 0:                  # a second batch for the gaps; the first is already on screen
        n2 = install(os.path.join(w, "cues.json"), dst, [name, title])
        log("second batch: %s.json now has %d bubbles" % (slug, n2))
        n = n2
    if checked:
        extras = os.path.join(popup.CUES, "extras", slug + ".json")
        if run([os.path.join(HERE, "film_extras.py"), w, dst, extras], logf, 300) != 0:
            log("optional film extras unavailable; the checked trivia stays")
    note(slug, "ok, %d bubbles%s" % (n, "" if checked else ", timing unchecked"))


def main():
    if not (popup.JF_URL and popup.JF_KEY):
        log("no Jellyfin URL and key (JELLYFIN_URL, JELLYFIN_KEY): the runner cannot look films up; idle")
        while True:
            time.sleep(3600)
    os.makedirs(WORK, exist_ok=True)

    def beat():                                           # a long download from Jellyfin must not look like a dead runner
        while True:
            try:
                alive()
            except OSError:
                pass
            time.sleep(20)
    threading.Thread(target=beat, daemon=True).start()
    log("automatic runner started; state folder %s, at most %d films a day" % (STATE, PER_DAY))
    while True:
        alive()
        reqs = sorted(n for n in os.listdir(STATE) if n.startswith("req-") and n.endswith(".json"))
        for n in os.listdir(STATE):                       # tidy: old viewer lines and marks nobody will read any more
            p = os.path.join(STATE, n)
            if n.startswith(("say-", "drawn-", ".req-", ".say-")) and popup.age(p) > 3600:
                try:
                    os.remove(p)
                except OSError:
                    pass
        if not reqs:
            time.sleep(5)
            continue
        path = os.path.join(STATE, reqs[0])
        try:
            fresh = popup.age(path) < 1800 and os.path.getsize(path) < 4096
            req = json.load(open(path)) if fresh else None
        except (OSError, ValueError):
            req = None
        try:
            os.remove(path)
        except OSError as e:
            log("cannot remove %s: %s; stopping so requests do not repeat" % (path, e))
            time.sleep(600)
            continue
        if isinstance(req, dict):
            try:
                make(req)
            except Exception as e:
                log("request failed:", repr(e))


if __name__ == "__main__":
    main()
