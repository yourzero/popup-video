#!/usr/bin/env python3
"""Pop-up trivia player: watches what the Android TV box is playing (any app, via its media session over adb; apps
that publish no media session via the Jellyfin server's session list) and posts timed bubbles from cues/<film>.json
to the overlay app on the box (`popup-overlay`, see overlay-app/; falls back to TvOverlay's card format when that is
what answers on the port). The box is called SHIELD in this file because the first one was an Nvidia Shield.

    popup.py            run
    popup.py --dry      log what would be shown, post nothing
Stdlib only. Runs as container `popup-video`; see README.md.
"""
import calendar, glob, hashlib, json, os, re, struct, subprocess, sys, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ADB = os.environ.get("ADB", "adb")
SHIELD = os.environ.get("SHIELD", "192.168.1.50:5555")     # adb address of the TV box; the overlay app is on the same host
CUES = os.environ.get("CUES", os.path.join(HERE, "cues"))
LOCAL_PORT, TV_PORT = 15001, 5001
POLL = 1.5            # seconds between position checks while a film with a cue file is playing
IDLE_POLL = 10        # ... and while nothing (or nothing we have cues for) is playing
LEAD = 0.5            # fire this many seconds early (adb + overlay latency)
SEEK_JUMP = 8.0       # a position jump bigger than this is a seek: skip, do not replay the backlog
REWIND = 4.0          # a step back bigger than this is the viewer rewinding: bubbles that lie ahead again are shown again
CORNER = "top_start"  # bottom_start | bottom_end | top_start | top_end
DURATION = 11         # seconds on screen (TvOverlay cards)
WIDTH = 0.45          # own overlay app: the widest a bubble may get, as a fraction of the screen width
TEXT_SIZE = 17        # own overlay app: text size in sp
BG = "#99141A26"      # own overlay app: bubble background as #AARRGGBB; AA = opacity (FF solid, 99 = 60 %, 00 invisible)
# Second source, optional: the Jellyfin server's session list, for apps on the TV that publish no Android media session.
# A bubble that sits mostly over the picture (not over a letterbox bar) is drawn much more see-through
OVER_SHARE = float(os.environ.get("OVER_SHARE", "0.60"))   # this share of the bubble's height over the picture, or more: use the quiet look
BG_OVER = os.environ.get("BG_OVER", "#40141A26")           # quiet look: background 25 % opaque (the text keeps its shadow)
ACCENT_OVER = os.environ.get("ACCENT_OVER", "#66FFD54F")   # quiet look: border 40 % opaque
BAR_BLACK = 28        # a screenshot row counts as black when no sampled pixel is brighter than this (0-255)
BARS_FIRST, BARS_EVERY, BARS_TRIES = 20, 45, 8   # first screenshot this long after a film starts, then this often, at most this many

JF_URL = os.environ.get("JELLYFIN_URL", "").rstrip("/")
JF_KEY = os.environ.get("JELLYFIN_KEY", "")
JF_DEVICES = [x.strip().lower() for x in os.environ.get("JELLYFIN_DEVICES", "shield").split(",") if x.strip()]   # device names (part of) that are this TV
JF_SKIP_CLIENTS = [x.strip().lower() for x in os.environ.get("JELLYFIN_SKIP_CLIENTS", "").split(",") if x.strip()]  # clients that draw their own bubbles
JF_MAX_AHEAD = 12     # run a reported position on for at most this long (clients report about every 10 s)
JF_STALE = 45         # no sign of life from the client for this long: treat as stopped
STATE = os.environ.get("STATE", "")      # folder shared with the cue service and the automatic runner; empty = neither is used
DRAWN_FOR = 180       # an app that draws a film's bubbles itself says so through the cue service; we stay quiet this long after
ASK_APPS = [x.strip().lower() for x in os.environ.get("ASK_APPS", "plex,jellyfin,emby,kodi,mctheatre").split(",") if x.strip()]  # apps (part of the package name) that play films from the library
ASK_AFTER = 60        # a film without a cue file has to play this long before the automatic runner is asked to make one
TAKE_LEAD = 6         # a long take is announced this many seconds before it starts
DRY = "--dry" in sys.argv


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def adb(*args, timeout=10):
    return subprocess.run([ADB, "-s", SHIELD, *args], capture_output=True, text=True, timeout=timeout).stdout


def ensure_forward():   # now only (re)connects adb; TvOverlay is reached directly (router rule 2026-12-25)
    subprocess.run([ADB, "connect", SHIELD], capture_output=True, timeout=15)


def now_playing():
    """-> (package, title, position_seconds) of the session that is playing, else None."""
    out = adb("shell", "dumpsys media_session; echo UPTIME $(cat /proc/uptime)")
    m = re.search(r"UPTIME (\d+\.\d+)", out)
    if not m:
        return None
    up_ms = float(m.group(1)) * 1000
    for blk in re.split(r"\n(?=\s+\S+ \S+/\S+ \(userId=\d+\)\n)", out):
        st = re.search(r"state=PlaybackState \{state=(\d+), position=(-?\d+),.*?speed=([\d.]+), updated=(\d+)", blk)
        pk = re.search(r"package=(\S+)", blk)
        md = re.search(r"metadata: size=\d+, description=(.*)", blk)
        if not (st and pk and md) or st.group(1) != "3":
            continue
        pos = int(st.group(2)) + (up_ms - int(st.group(4))) * float(st.group(3))
        title = md.group(1).rsplit(", ", 2)[0].strip()
        return pk.group(1), title, pos / 1000.0
    return None


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def jf_time(s):
    """Jellyfin UTC timestamp ('2026-12-26T09:27:01.1234567Z') -> epoch seconds, or None."""
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?", s or "")
    if not m:
        return None
    return calendar.timegm(time.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S")) + float(m.group(2) or 0)


def jf_sessions():
    req = urllib.request.Request(JF_URL + "/Sessions?activeWithinSeconds=120",
                                 headers={"Authorization": 'MediaBrowser Token="%s"' % JF_KEY})
    return json.load(urllib.request.urlopen(req, timeout=5))


_jf = {"key": None, "ticks": None, "chk": None, "base": 0.0, "pos": 0.0, "err_at": 0.0}


def jf_now_playing(now=None):
    """-> ("jellyfin:<client>", title, position_seconds, slug of the film's folder, info) for something playing on the TV
    through Jellyfin, else None. The position is the last one the server has, run on with the clock: a client reports
    only now and then (some clients: every 10 s, and not at once on pause or seek), so a pause or a seek can show up to
    10 s late. Works whether or not the server itself advances the position between reports."""
    if not (JF_URL and JF_KEY):
        return None
    now = now or time.time()
    try:
        sessions = jf_sessions()
    except Exception as e:
        if now - _jf["err_at"] > 300:
            log("jellyfin error:", e)
            _jf["err_at"] = now
        return None
    for s in sessions:
        it, ps = s.get("NowPlayingItem"), s.get("PlayState") or {}
        if not it or ps.get("IsPaused") or ps.get("PositionTicks") is None:
            continue
        if JF_DEVICES and not any(d in (s.get("DeviceName") or "").lower() for d in JF_DEVICES):
            continue
        if (s.get("Client") or "").lower() in JF_SKIP_CLIENTS:
            continue
        chk, act = jf_time(s.get("LastPlaybackCheckIn")), jf_time(s.get("LastActivityDate"))
        alive = max(x for x in (chk, act, 0) if x is not None)
        if now - alive > JF_STALE:              # the app went away without reporting a stop
            continue
        key, ticks = (s.get("Id"), it.get("Id")), ps["PositionTicks"]
        if _jf["key"] != key or _jf["ticks"] != ticks:
            # a new position: it was true at the client's report if that is new too; else the server moved it on by
            # itself (Jellyfin adds a second every second between reports) and stamped LastActivityDate; else about now
            fresh = chk is not None and chk != _jf["chk"] and 0 <= now - chk < JF_MAX_AHEAD
            ticked = act is not None and 0 <= now - act < JF_MAX_AHEAD
            same = _jf["key"] == key
            _jf.update(key=key, ticks=ticks, chk=chk, base=chk if fresh else act if ticked else now)
            if not same:
                _jf["pos"] = -1.0
        pos = ticks / 1e7 + min(max(now - _jf["base"], 0.0), JF_MAX_AHEAD)
        if 0 < _jf["pos"] - pos < 4:            # a report a little behind our running clock: hold, do not step back
            pos = _jf["pos"]
        _jf["pos"] = pos
        folder = os.path.basename(os.path.dirname(it.get("Path") or ""))
        info = {"jellyfin_id": it.get("Id"), "type": it.get("Type"), "year": it.get("ProductionYear"),
                "width": it.get("Width"), "height": it.get("Height")}
        if it.get("Type") == "Episode":                    # an episode's folder is its season: no use as a film folder
            folder = ""
            if (it.get("ProviderIds") or {}).get("Sportarr"):
                info["game"] = True                        # a recorded sports game (Sportarr tags its files)
        return "jellyfin:" + (s.get("Client") or "?"), it.get("Name") or "", pos, slug(folder), info
    _jf["key"] = None
    return None


def playing():
    """What is on: the Shield's media session first, then Jellyfin.
    -> (source, title, position, folder slug or None, info: {} or the Jellyfin item's id, type and year)"""
    np = now_playing()
    return np + (None, {}) if np else jf_now_playing()


def age(path):
    try:
        return time.time() - os.path.getmtime(path)
    except OSError:
        return 1e9


KINDS = ("trivia", "take", "play", "formation", "lineup", "effect")


def drawn_elsewhere(info):
    """-> the kinds of bubble the app that plays the film draws itself, or None when it draws none.
    The app asks the cue service with draws=1 and the kinds it knows; the service notes them in <state>/drawn-<item id>.
    We keep drawing the kinds the app did not ask for, so a new kind shows before the app has learned it."""
    jid = info.get("jellyfin_id") or ""
    mark = os.path.join(STATE, "drawn-" + jid) if STATE else ""
    if not (mark and re.fullmatch(r"[0-9a-f]{32}", jid) and age(mark) < DRAWN_FOR):
        return None
    try:
        with open(mark) as f:
            named = {k for k in f.read(200).split(",") if k in KINDS}
    except OSError:
        named = set()
    return named or set(KINDS)                 # a mark without kinds (older service): the app draws everything


def ask_for_film(pkg, title, info):
    """Leave a request for the automatic runner (auto_runner.py) to make this film's cue file. The runner decides."""
    if not STATE or age(os.path.join(STATE, "runner.alive")) > 180:
        return False
    jid = info.get("jellyfin_id") or ""
    if re.fullmatch("[0-9a-f]{32}", jid) and age(os.path.join(STATE,"managed-"+jid)) < DRAWN_FOR:
        return False  # McTheater already has this copy under Poparr review or playback.
    if pkg.startswith("jellyfin:"):
        if info.get("type") != "Movie" and not info.get("game"):
            return False
    elif not any(a in pkg.lower() for a in ASK_APPS):      # YouTube and the like: never a film from the library
        return False
    req = dict(info, title=title, source=pkg, at=time.strftime("%Y-%m-%d %H:%M:%S"))
    name = "req-%d-%04x.json" % (time.time(), int.from_bytes(os.urandom(2), "big"))
    tmp = os.path.join(STATE, "." + name)
    with open(tmp, "w") as f:
        json.dump(req, f)
    os.chmod(tmp, 0o644)
    os.replace(tmp, os.path.join(STATE, name))
    return True


def runner_says(title):
    """Messages the runner left for the viewer of this film (say-*.json: {"title", "text"}); each is shown once."""
    out = []
    if not STATE:
        return out
    for name in sorted(os.listdir(STATE)):
        if not (name.startswith("say-") and name.endswith(".json")):
            continue
        path = os.path.join(STATE, name)
        try:
            if age(path) < 600:
                d = json.load(open(path))
                if norm(str(d.get("title", ""))) != norm(title):
                    continue                     # for another film; it stays until that film is on, or it is too old
                out.append(str(d.get("text", ""))[:300])
            os.remove(path)
        except (OSError, ValueError):
            pass
    return out


def norm(s):
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def fingerprint(doc):
    """An edited or regenerated film must never inherit a stale question."""
    rows = [(c["t"], c["text"], c.get("evidence")) for c in doc["cues"]]
    return hashlib.sha256(json.dumps([doc["title"], rows]).encode()).hexdigest()


def add_extras(d, path):
    try:
        with open(path) as f:
            extras = json.load(f)
        if not isinstance(extras, dict) or extras.get("fingerprint") != fingerprint(d):
            return
        if isinstance(extras.get("sceneBreaks"), list):
            d["_dialogue_breaks"] = extras["sceneBreaks"]
        effects = extras.get("effects")
        if isinstance(effects, dict):
            for i, cue in enumerate(d["cues"]):
                if isinstance(effects.get(str(i)), dict):
                    cue.setdefault("effect", effects[str(i)])
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError, KeyError) as e:
        log("bad film extras", path, type(e).__name__)


def load_cues():
    table = {}
    for f in glob.glob(os.path.join(CUES, "*.json")):
        try:
            with open(f) as source:
                d = json.load(source)
        except Exception as e:
            log("bad cue file", f, e)
            continue
        add_extras(d, os.path.join(CUES, "extras", os.path.basename(f)))
        add_takes(d, os.path.join(CUES, "takes", os.path.basename(f)))
        add_plays(d, os.path.join(CUES, "plays", os.path.basename(f)))
        add_formations(d, os.path.join(CUES, "formations", os.path.basename(f)))
        table["file:" + os.path.basename(f)[:-5]] = d          # cue file name = slug of the film's folder name
        for name in d.get("match", [d["title"]]):
            table[norm(name)] = d
    return table


def add_takes(d, path):
    """Long takes measured from the film file (find_takes.py): a heads-up bubble just before each one starts.
    Kept in their own file (cues/takes/<film>.json) so rewriting the trivia never loses them."""
    try:
        with open(path) as f:
            scan = json.load(f)
        takes = [t for t in scan["takes"] if t.get("sure")]
        if scan.get("sceneBreaks"):
            d["_measured_breaks"] = scan["sceneBreaks"]
    except FileNotFoundError:
        return
    except Exception as e:
        log("bad takes file", path, e)
        return
    for t in takes:
        at = t["start"] - TAKE_LEAD
        ln = int(round(t["len"] / 5.0) * 5)
        length = "%d min %02d s" % (ln // 60, ln % 60) if ln >= 60 else "%d s" % ln
        for c in d["cues"]:                       # a trivia bubble that would land on top of the heads-up waits
            if not c.get("fixed") and abs(c["t"] + d.get("offset", 0) - at) < 14:
                c["t"] = at + 16 - d.get("offset", 0)
                c.pop("effect", None)  # A question about a shot cannot follow it to a new time.
                c.pop("target", None)
        d["cues"].append({"t": at, "at": t["at"], "fixed": True, "kind": "take",
                          "text": "Long take coming up: the next shot runs about %s without a cut." % length})
    d["cues"].sort(key=lambda c: c["t"])


PLAY_TEXT = "Heads-up: big play coming."
PLAY_FLASH = int(os.environ.get("PLAY_FLASH", "2"))   # a big-play heads-up blinks a yellow frame around the screen this often; 0 = off
PLAY_FLASH_MS = max(350, int(os.environ.get("PLAY_FLASH_MS", "800")))   # how long one blink takes; never faster than about 3 a second
PLAY_FLASH_DP = int(os.environ.get("PLAY_FLASH_DP", "9"))               # how thick the frame is


def play_shades(d, offense=None):
    """Use a fixed pair for warnings. Only a known pre-snap offense can change label order."""
    shades = d.get("_shades")
    if not (isinstance(shades, list) and len(shades) == 2 and
            all(isinstance(s, str) and re.fullmatch(r"#[0-9A-Fa-f]{6}", s) for s in shades)):
        return {}
    first = 0
    if offense is not None:
        teams = d.get("_teams")
        if not (isinstance(teams, list) and len(teams) == 2 and isinstance(offense, str) and norm(offense)):
            return {}
        matches = [i for i, team in enumerate(teams) if isinstance(team, str) and
                   (" " + norm(team)).endswith(" " + norm(offense))]
        if len(matches) != 1:
            return {}
        first = matches[0]
    return {"shade": shades[first], "shade2": shades[1-first]}


def add_plays(d, path):
    """Big plays of a recorded game (find_plays.py): a heads-up bubble shortly before each. The file gives the moment
    the bubble should show; the bubble never says what happens. Kept in cues/plays/<game>.json, like the long takes."""
    try:
        with open(path) as f:
            pd = json.load(f)
        plays, tints = pd["plays"], pd.get("tints") or []
        d["_teams"], d["_shades"] = pd.get("teams"), pd.get("shades")
    except FileNotFoundError:
        return
    except Exception as e:
        log("bad plays file", path, e)
        return
    shades = play_shades(d)
    for p in plays:
        at = float(p["t"])
        who = p.get("for", -1)
        tint = tints[who] if isinstance(who, int) and 0 <= who < len(tints) else ""   # the flash leans towards the colour of the team it is good for
        d["cues"] = [c for c in d["cues"] if c.get("fixed") or not (-25 < c["t"] + d.get("offset", 0) - at < 40)]   # no trivia over a big play
        d["cues"].append({"t": at, "at": p.get("at", ""), "fixed": True, "kind": "play", "text": PLAY_TEXT,
                          "tint": tint, **shades})
    d["cues"].sort(key=lambda c: c["t"])


LINEUP_Y = float(os.environ.get("LINEUP_Y", "0.085"))        # line-up labels: how far down the screen their centre is (0 top, 1 bottom); above the players
LINEUP_Y_BUSY = float(os.environ.get("LINEUP_Y_BUSY", "0.32"))   # ...while a bubble is up in the top corner: just below it
LINEUP_DX = float(os.environ.get("LINEUP_DX", "0.19"))       # ...and how far left and right of the middle
LINEUP_SECS = float(os.environ.get("LINEUP_SECS", "2.5"))    # ...how long they stand before they start to fade
LINEUP_FADE_MS = int(os.environ.get("LINEUP_FADE_MS", "1800"))   # ...and how slowly they fade out
LINEUP_WIDTH = float(os.environ.get("LINEUP_WIDTH", "0.30"))
LINEUP_BG = os.environ.get("LINEUP_BG", "#B3141A26")


def add_formations(d, path):
    """How both teams line up before a snap (experimental). The file gives the moment and the words; it never says
    what the play turns out to be. Two shapes of row:
      {"t", "text", "secs"}                          kind "formation": one bubble in the usual corner
      {"t", "offense", "defense", "left", "note"}    kind "lineup": two short labels at the top of the screen,
                                                     each on its team's side of the ball ("left": which of the two
                                                     is on the left), gone after a few seconds, or with "secs" and
                                                     "fadeMs" timed to be gone at the snap; "note" (optional) is a
                                                     line that explains a term, shown as a normal bubble
    Kept in cues/formations/<game>.json."""
    try:
        with open(path) as f:
            rows = json.load(f)["formations"]
    except FileNotFoundError:
        return
    except Exception as e:
        log("bad formations file", path, e)
        return
    for r in rows:
        try:
            if "offense" in r or "defense" in r:
                o, f = str(r.get("offense", ""))[:120], str(r.get("defense", ""))[:120]
                d["cues"].append({"t": float(r["t"]), "at": str(r.get("at", "")), "fixed": True, "kind": "lineup",
                                  **play_shades(d, r.get("offenseTeam") or ""),
                                  "text": " | ".join(x.replace("\n", ", ") for x in (o, f) if x), "offense": o, "defense": f,
                                  "left": "defense" if r.get("left") == "defense" else "offense", "note": str(r.get("note", ""))[:200],
                                  "secs": max(1.0, min(14.0, float(r.get("secs", LINEUP_SECS)))),      # up until about the snap, when the file knows it
                                  "fade_ms": max(100, min(5000, int(r.get("fadeMs", LINEUP_FADE_MS))))})
            else:
                d["cues"].append({"t": float(r["t"]), "at": str(r.get("at", "")), "fixed": True, "kind": "formation",
                                  **play_shades(d, r.get("offenseTeam")),
                                  "text": str(r["text"])[:300], "secs": max(3.0, min(12.0, float(r.get("secs", 5))))})
        except (KeyError, TypeError, ValueError):
            pass
    d["cues"].sort(key=lambda c: c["t"])


TITLE_MAX, BODY_MAX = 44, 112   # what TvOverlay's default layout shows: 2 bold lines + 4 normal lines


def cut(text, limit):
    """-> (head, rest): head is at most `limit` chars, broken at a word boundary."""
    if len(text) <= limit:
        return text, ""
    k = text.rfind(" ", 0, limit + 1)
    if k < limit // 2:
        k = limit
    return text[:k].rstrip(), text[k:].lstrip()


def pages(text):
    """Split one bubble into as many (title, body) cards as it needs so nothing is cut off."""
    title, rest = cut(text, TITLE_MAX)
    body, over = cut(rest, BODY_MAX)
    if not over:
        return [(title, body)]
    # too long for one card: break near the middle, at a sentence end if there is one, else a clause, else a word
    mid = len(text) // 2
    for pat, reach in ((r"[.?!] ", 0.30), (r" [\u2014-] |[,;:] ", 0.25), (r" ", 0.5)):
        spots = [m.end() for m in re.finditer(pat, text) if abs(m.end() - mid) <= len(text) * reach]
        if spots:
            k = min(spots, key=lambda x: abs(x - mid))
            return pages(text[:k].strip()) + pages(text[k:].strip())
    return [(title, body)]


def screen_bars():
    """One screenshot of the Shield (read-only) -> (black rows at the top, black rows at the bottom, screen height),
    or None. Only the right half is looked at, where no bubble of ours can be."""
    raw = subprocess.run([ADB, "-s", SHIELD, "exec-out", "screencap"], capture_output=True, timeout=25).stdout
    return bars_of(raw)


def bars_of(raw):
    if len(raw) < 16:
        return None
    w, h, fmt = struct.unpack("<III", raw[:12])
    off = len(raw) - w * h * 4                  # 12-byte header, or 16 with a colour space field
    if fmt != 1 or off not in (12, 16) or not (300 <= h <= 4320):
        return None
    x0, x1 = int(w * 0.52), int(w * 0.97)

    def black(y):
        row = raw[off + (y * w + x0) * 4: off + (y * w + x1) * 4]
        return max(max(row[0::32]), max(row[1::32]), max(row[2::32])) <= BAR_BLACK     # every 8th pixel, R G B

    top = bot = 0
    while top < h // 2 and black(top):
        top += 1
    while bot < h // 2 and black(h - 1 - bot):
        bot += 1
    return top, bot, h


class Picture:
    """Where the film's picture sits on the screen, for the film that is on now. Letterbox bars are black in every
    frame and equal top and bottom; a dark scene or an on-screen menu is not. So a screenshot counts only when its
    top and bottom bars are equal, and the answer is taken when two screenshots agree."""

    def __init__(self):
        self.key, self.bar, self.h, self.how = None, None, 1080, ""
        self.samples, self.tries, self.next = [], 0, 0.0

    def start(self, key, info, store_key):
        self.key, self.bar, self.how, self.samples, self.tries = key, None, "", [], 0
        self.next, self.store_key = time.time() + BARS_FIRST, store_key
        known = self.stored().get(store_key)
        if isinstance(known, dict) and isinstance(known.get("bar"), int):
            self.bar, self.h, self.how = known["bar"], known.get("h", 1080), "measured earlier"
        elif info.get("width") and info.get("height"):       # until measured: the file's own shape (misses bars baked into the file)
            self.bar = max(0, round((self.h - self.h * 16 / 9 * info["height"] / info["width"]) / 2))
            self.how = "from the file's size %sx%s" % (info["width"], info["height"])
        if self.bar is not None:
            log("picture: %d px black bar top and bottom (%s)" % (self.bar, self.how))

    def stored(self):
        try:
            return json.load(open(os.path.join(STATE, "picture.json"))) if STATE else {}
        except (OSError, ValueError):
            return {}

    def measure(self):
        """Called while the film plays; takes a screenshot when one is due."""
        if self.tries >= BARS_TRIES or time.time() < self.next or self.how == "measured":
            return
        self.tries, self.next = self.tries + 1, time.time() + BARS_EVERY
        try:
            got = screen_bars()
        except Exception as e:
            return log("screenshot failed:", e)
        if not got:
            return log("screenshot not understood")
        top, bot, h = got
        if abs(top - bot) > 8 or top > 0.35 * h:
            return                                   # a dark scene, a fade or a menu: says nothing about the bars
        bar = (top + bot) // 2
        if any(abs(bar - b) <= 4 for b in self.samples):
            self.bar, self.h, self.how = bar, h, "measured"
            log("picture: %d px black bar top and bottom of %d (measured on the screen, %d screenshots)" % (bar, h, self.tries))
            if STATE:
                d = self.stored()
                d[self.store_key] = {"bar": bar, "h": h, "at": time.strftime("%Y-%m-%d %H:%M")}
                try:
                    with open(os.path.join(STATE, ".picture.json"), "w") as f:
                        json.dump(d, f, indent=1)
                    os.chmod(os.path.join(STATE, ".picture.json"), 0o644)
                    os.replace(os.path.join(STATE, ".picture.json"), os.path.join(STATE, "picture.json"))
                except OSError as e:
                    log("could not save the picture size:", e)
        self.samples.append(bar)

    def share(self, text):
        """How much of this bubble's height would lie over the picture (0..1), or None when the bars are not known."""
        if self.bar is None:
            return None
        k = self.h / 1080.0                              # the overlay app's sizes, for a 1080p screen at density 2
        text_px, pad_v, max_text = TEXT_SIZE * 2 * k, 26 * k, self.h * 16 / 9 * WIDTH - 72 * k
        per_line = max(8, int(max_text / (0.52 * text_px)))
        lines, used = 1, 0
        for word in text.split():
            if used and used + 1 + len(word) > per_line:
                lines, used = lines + 1, len(word)
            else:
                used += len(word) + (1 if used else 0)
        top = max(24 * k, round(self.h * 0.045))
        height = 2 * pad_v + lines * text_px * 1.17 * 1.12      # checked against screenshots: 2, 3, 4 lines = 142, 186, 232 px at 1080p
        if CORNER.startswith("bottom"):
            top = self.h - top - height
        over = max(0.0, min(top + height, self.h - self.bar) - max(top, self.bar))
        return over / height


PIC = Picture()


def post(body):
    req = urllib.request.Request("http://%s:%d/notify" % (SHIELD.split(":")[0], TV_PORT), json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=5).read()
    except Exception as e:
        log("post failed, retrying:", e)
        ensure_forward()
        urllib.request.urlopen(req, timeout=5).read()


_rend = [None, 0.0]


def renderer():
    """-> 'own' when our overlay app answers on the port, else 'tvoverlay'. Rechecked once a minute."""
    if time.time() - _rend[1] > 60:
        try:
            d = json.loads(urllib.request.urlopen("http://%s:%d/" % (SHIELD.split(":")[0], TV_PORT), timeout=4).read())
            new = "own" if d.get("app") == "popup-overlay" else "tvoverlay"
        except Exception:
            new = _rend[0] or "tvoverlay"
        if new != _rend[0]:
            log("overlay renderer:", new)
        _rend[0], _rend[1] = new, time.time()
    return _rend[0]


def see_through(text):
    """True when the bubble would sit mostly over the picture: it is then drawn much more see-through."""
    sh = PIC.share(text)
    return sh is not None and sh >= OVER_SHARE


def show(text, film, loud=False, flash=0, tint="", secs=None, aside=False):
    """-> how long the bubble stays up, in seconds. aside: line-up labels are at the top, so go to the bottom left,
    narrow enough to stay clear of a score bar in the middle."""
    if renderer() == "own":               # one bubble, as wide as WIDTH allows, never cut off
        stay = secs or max(8, min(20, 4 + len(text) // 12))
        if not DRY:
            body = {"message": text, "corner": CORNER, "width": WIDTH, "textSize": TEXT_SIZE, "bg": BG,
                    "duration": stay}
            if aside:
                body.update(corner="bottom_start", width=0.24)
            if see_through(text) and not loud:        # a heads-up is there to catch the eye: always the solid look
                body.update(bg=BG_OVER, accent=ACCENT_OVER)
            if flash:                                 # overlay app 1.1.0 and later; older ones ignore the field
                body.update(flash=flash, flashMs=PLAY_FLASH_MS, flashWidth=PLAY_FLASH_DP)   # the last two: overlay app 1.2.0 and later
                if re.fullmatch(r"#[0-9A-Fa-f]{6}", tint or ""):
                    body["flashColor"] = tint
            post(body)
        return stay
    cards = pages(text)
    for n, (title, body) in enumerate(cards):
        card = {"id": "popup-%d-%d" % (int(time.time()), n), "title": title, "source": film,
                "smallIcon": "mdi:lightbulb-on", "smallIconColor": "#FFD54F", "corner": CORNER,
                "duration": max(7, min(DURATION + 3, (len(title) + len(body)) // 13))}
        if body:
            card["message"] = body
        if not DRY:
            post(card)                        # TvOverlay queues them and shows one after the other


def show_lineup(c, film, note_ok=True):
    """Two short labels at the top of the screen, above the players: the offense's and the defense's, each on its own
    side of the ball; they fade out by themselves. While a bubble is up in that corner (note_ok False) they sit lower,
    without the note. -> seconds a note bubble stays up (0 without one)."""
    if renderer() != "own":                   # TvOverlay cannot place a bubble: one normal bubble instead
        return show(c["text"], film, loud=True, secs=6)
    for who in ("offense", "defense"):
        if c[who] and not DRY:
            post({"message": c[who], "x": 0.5 + (-LINEUP_DX if c["left"] == who else LINEUP_DX), "y": LINEUP_Y if note_ok else LINEUP_Y_BUSY,
                  "width": LINEUP_WIDTH, "textSize": TEXT_SIZE, "bg": LINEUP_BG, "duration": c["secs"], "fadeMs": c["fade_ms"]})
    return show(c["note"], film, aside=True) if c["note"] and note_ok else 0


def main():
    ensure_forward()
    table, table_at = load_cues(), time.time()
    log("started; films:", sorted({d["title"] for d in table.values()}), "dry" if DRY else "",
        "| jellyfin source on" if JF_URL and JF_KEY else "| jellyfin source off")
    cur, last_pos, active, shown_at = None, None, False, {}
    since, asked, quiet = 0.0, {}, None        # when the current title started; title -> when we asked for a cue file; (title) we log as drawn elsewhere
    left = None                                # (title, position) at the last pause or stop
    busy_until = 0.0                           # until when the bubbles sent so far stay on the screen
    labels_until = 0.0                         # ...and the line-up labels
    while True:
        time.sleep(POLL if active else IDLE_POLL)
        if time.time() - table_at > 30:           # pick up new or edited cue files without a restart
            table, table_at = load_cues(), time.time()
        try:
            np = playing()
        except Exception as e:
            log("adb error:", e)
            time.sleep(10)
            ensure_forward()
            continue
        if not np:
            if cur:
                log("paused/stopped:", cur)
                left = (cur, last_pos)
            cur, last_pos, active = None, None, False
            continue
        pkg, title, pos, folder, info = np
        doc = (table.get("file:" + folder) if folder else None) or table.get(norm(title))
        active = bool(doc)
        if (pkg, title) != cur:
            cur, last_pos, since = (pkg, title), pos, time.time()
            if not left or left[0] != cur:
                labels_until = busy_until = 0.0
            if doc and left and left[0] == cur and left[1] is not None and left[1] - pos > REWIND:   # rewound while paused
                shown_at = {k: v for k, v in shown_at.items() if k[0] != doc["title"]}
            left = None
            log("playing: %r in %s at %.0fs -> %s" % (title, pkg, pos, "%d cues" % len(doc["cues"]) if doc else "no cue file"))
            continue
        if PIC.key != cur and (doc or pkg.startswith("jellyfin:")):   # a film: find out where its picture sits on the screen
            PIC.start(cur, info, folder or norm(title))
        if PIC.key == cur:
            PIC.measure()
        for text in runner_says(title):            # e.g. "No trivia for this film yet. Making some now."
            log("[runner] " + text)
            try:
                show(text, title)
            except Exception as e:
                log("show failed:", e)
        if not doc:
            if title and time.time() - since >= ASK_AFTER and time.time() - asked.get(norm(title), 0) > 6 * 3600:
                asked[norm(title)] = time.time()
                try:
                    if ask_for_film(pkg, title, info):
                        log("asked the automatic runner for a cue file: %r" % title)
                except OSError as e:
                    log("could not leave a request:", e)
            continue
        theirs = drawn_elsewhere(info)             # kinds the player app draws itself; we post only the others
        if theirs:
            if quiet != (cur, theirs):
                quiet = (cur, theirs)
                rest = [k for k in KINDS if k not in theirs]
                log("bubbles for %r are drawn by the app itself (%s); posting %s" % (title, ", ".join(sorted(theirs)), ", ".join(rest) if rest else "none"))
        elif quiet and quiet[0] == cur:
            quiet = None
            log("the app stopped drawing bubbles for %r; posting again" % title)
        if abs(pos - last_pos) > SEEK_JUMP + POLL or pos < last_pos:
            log("seek %.0fs -> %.0fs" % (last_pos, pos))
            if last_pos - pos > REWIND and time.time() - since > 6:   # the viewer rewound; not the first report after a start settling
                shown_at = {k: v for k, v in shown_at.items() if k[0] != doc["title"]}
            last_pos = pos
            continue
        off = doc.get("offset", 0)                 # seconds to add to every cue of this film (version differences)
        for c in doc["cues"]:
            t = c["t"] + (0 if c.get("fixed") else off)   # "fixed" = measured from the file itself, never shifted
            if theirs and (c.get("kind", "trivia") in theirs or ("effect" in theirs and c.get("effect"))):
                continue
            if last_pos + LEAD < t <= pos + LEAD:
                if time.time() - shown_at.get((doc["title"], c["t"]), 0) < 60:
                    continue                       # the position stepped back a little (a report, not a rewind); not twice
                shown_at[(doc["title"], c["t"])] = time.time()
                kind = c.get("kind")
                if kind == "formation" and time.time() < busy_until:
                    continue                       # a bubble is up: a formation label shown after it would come after the snap
                if kind == "lineup":               # floating labels: up at once whatever else is showing
                    free = time.time() >= busy_until
                    log("[%s] %s%s" % (c["at"], c["text"], "  + " + c["note"] if c["note"] and free else ""))
                    try:
                        stay = show_lineup(c, doc["title"], note_ok=free)
                        labels_until = time.time() + c["secs"] + c["fade_ms"] / 1000
                        if stay:
                            busy_until = max(busy_until, time.time()) + stay
                    except Exception as e:
                        log("show failed:", e)
                    continue
                log("[%s] %s%s" % (c.get("at", "%.1fs" % t), c["text"].replace("\n", " / "), "  {see-through: mostly over the picture}" if see_through(c["text"]) and kind not in ("play", "take", "formation") else ""))
                try:
                    stay = show(c["text"], doc["title"], loud=kind in ("play", "take", "formation"),
                                flash=PLAY_FLASH if kind == "play" else 0, tint=c.get("tint", ""), secs=c.get("secs"),
                                aside=time.time() < labels_until)
                    busy_until = max(busy_until, time.time()) + (stay or 8)
                except Exception as e:
                    log("show failed:", e)
        last_pos = pos


if __name__ == "__main__":
    main()
