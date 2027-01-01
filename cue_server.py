#!/usr/bin/env python3
"""Cue service: hands a film's bubbles to a player app that draws them itself, over plain HTTP on the LAN.

    GET /v1/cues?jellyfinId=<item id>[&title=<name>&year=<yyyy>][&draws=1][&kinds=trivia,take,play,formation,lineup,effect][&scenes=1]
        200 {"title": "...", "version": "<hash>", "cues": [{"t": 521.0, "text": "...", "kind": "trivia", "dur": 9}],
             "picture": {"bar": 140, "screenHeight": 1080}}     picture: only once measured (black bar top and bottom, px)
        kinds (optional): which cue kinds the client can draw. Without it only "trivia" and "take" are sent, because a
        client may reject a whole answer that holds a kind it does not know. The kinds:
          trivia     a fact about the film or the teams
          effect     replaces one trivia fact with a question during the shot. "id" stays stable on reload,
                     "text" is the prompt. Offer "hint" then "answer" on separate explicit actions only, after
                     the prompt has appeared and while position >= "safeAt" (seconds). Never reveal on resume.
                     Clients without this kind receive the ordinary fact at its reviewed time.
          take       heads-up before a long take
          play       heads-up before a big play of a recorded game; also carries "flash": <n> (blink a frame around the
                     screen n times), "flashMs" (how long one blink takes), "flashWidth" (frame thickness, dp) and
                     sometimes "tint": "#RRGGBB" (the colour to blink in; else the accent colour)
          formation  how the offense lines up before a snap (experimental); short, and better dropped than shown late
          lineup     the same as two short labels (experimental): "offense" and "defense" (text, may hold one line
                     break), "left" ("offense" or "defense": which of the two is on the left of the screen), "dur"
                     and "fadeMs" (stand that long, then fade out that slowly; meant to sit at the top of the
                     screen, above the players, each on its team's side of the ball) and sometimes "note" (a line that explains a term,
                     for a normal bubble). "xLeft", "xRight", "y" (0-1 of the screen: where the centres of the left
                     and the right label go) and "width" (the widest a label may get, 0-1 of the screen width) say
                     where the overlay would draw them, so a client can follow the same settings.
                     "text" holds both labels on one line for a client that shows one bubble.
        Optional "target": {"x":0.25,"y":0.5} marks a detail in full screen coordinates (0..1, from top left).
        "shade" and "shade2" are optional dark #RRGGBB colours. Use both in fixed order for a play warning.
        For a lineup they correspond to offense and defense respectively. Apply transparency in the renderer.
        scenes=1 adds "sceneBreaks", sorted seconds of likely scene transitions. Empty means no data.
        404 {"status": "none"}            no bubbles for this film
    GET /v1/health
        200 {"ok": true, "films": <n>}

"t" is seconds of film time for the file in the library, long-take heads-ups merged in and any per-film offset already
applied, sorted. "version" changes whenever the bubbles change. Read-only, no auth, stdlib only. The film is found by the
Jellyfin item id (the server tells us the file's folder, whose slug is the cue file name); title and year are fallbacks.
draws=1 says "I draw this film's bubbles myself": the service notes the kinds asked for in <state>/drawn-<item id>, and
for 180 s after the last such request the overlay player (popup.py) posts only the kinds the app did NOT ask for, so
nothing shows twice and a kind the app does not know yet is still shown.
Runs as container `popup-cues` (same compose project as the player); see README.md.
"""
import hashlib, http.server, json, math, os, re, socket, sys, time, urllib.parse, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))    # python -I leaves the script's folder out
import popup                                   # load_cues (long takes merged), norm, slug, log, JF_URL, JF_KEY

PORT = int(os.environ.get("CUE_PORT", "8765"))
_ids = {}                                      # jellyfin item id -> (folder slug, title, year)
_table = [None, 0.0]


def table():
    if _table[0] is None or time.time() - _table[1] > 30:      # new or edited cue files show up without a restart
        _table[0], _table[1] = popup.load_cues(), time.time()
    return _table[0]


def jf_item(item_id):
    """-> (folder slug, title, year) for a Jellyfin item id, or None (not a valid id, no key, not found, server down)."""
    if not re.fullmatch(r"[0-9a-fA-F-]{32,36}", item_id or "") or not (popup.JF_URL and popup.JF_KEY):
        return None
    if item_id not in _ids:
        req = urllib.request.Request(popup.JF_URL + "/Items?ids=%s&fields=Path" % item_id,
                                     headers={"Authorization": 'MediaBrowser Token="%s"' % popup.JF_KEY})
        try:
            items = json.load(urllib.request.urlopen(req, timeout=5)).get("Items") or []
        except Exception as e:
            popup.log("jellyfin item lookup failed:", e)
            return None
        if not items:
            return None
        it = items[0]
        if len(_ids) > 5000:
            _ids.clear()
        _ids[item_id] = (popup.slug(os.path.basename(os.path.dirname(it.get("Path") or ""))),
                         it.get("Name") or "", it.get("ProductionYear"))
    return _ids[item_id]


def picture(info):
    """-> {"bar": px, "screenHeight": px} for a film whose letterbox bars the overlay player has measured on the screen
    (popup.py, class Picture), else None. bar = height of the black bar at the top (and at the bottom)."""
    if not (info and popup.STATE):
        return None
    try:
        p = json.load(open(os.path.join(popup.STATE, "picture.json"))).get(info[0])
    except (OSError, ValueError):
        return None
    if isinstance(p, dict) and isinstance(p.get("bar"), int) and isinstance(p.get("h"), int):
        return {"bar": p["bar"], "screenHeight": p["h"]}
    return None


def find(q):
    """-> the cue document for a query (dict of first values), or None."""
    t = table()
    doc, title, year = None, (q.get("title") or "")[:200], (q.get("year") or "")[:4]
    info = jf_item(q.get("jellyfinId"))
    if info:
        doc = t.get("file:" + info[0]) or t.get(popup.norm(info[1]))
        if not doc and info[2]:
            doc = t.get("file:" + popup.slug("%s %s" % (info[1], info[2])))
    if not doc and title:
        doc = t.get(popup.norm(title)) or (t.get("file:" + popup.slug(title + " " + year)) if year.isdigit() else None)
    return doc if doc and doc.get("cues") else None


OLD_KINDS = ("trivia", "take")     # what every client knows; a newer kind ("play") goes only to a client that asks for it


def valid_time(value):
    return type(value) in (int, float) and 0 <= value < 1e7


def scene_breaks(doc):
    # Explicit markers override inference. The video scan is always in file time.
    def seconds(values, shift):
        if not isinstance(values, list):
            return set()
        return {round(t + shift, 2) for t in values if valid_time(t) and t + shift > 0}

    off = doc.get("offset", 0)
    if "sceneBreaks" in doc:
        return sorted(seconds(doc["sceneBreaks"], off))
    measured = seconds(doc.get("_measured_breaks"), 0)
    dialogue = seconds(doc.get("_dialogue_breaks"), off)
    # A new scene's first spoken line can be a few seconds after the picture changes.
    inferred = sorted(measured | {t for t in dialogue if not any(abs(t - m) < 8 for m in measured)})
    result = []
    for t in inferred:
        if not result or t - result[-1] >= 12:
            result.append(t)
    return result


def target_fields(c):
    point = c.get("target")
    if "moved_from" in c or not isinstance(point, dict):
        return {}
    if not all(type(point.get(k)) in (int, float) and 0 <= point[k] <= 1 for k in ("x", "y")):
        return {}
    return {"target": {k: point[k] for k in ("x", "y")}}


def effect_cue(c, shift, answer):
    """Reuse the checked fact. Never send a second automatic copy of the answer."""
    effect = c.get("effect")
    if not isinstance(effect, dict) or "moved_from" in c:
        return None
    start = effect.get("t")
    hint = effect.get("hint")
    if not valid_time(start) or not 0 <= c["t"] - start <= 12 or start + shift < 0:
        return None
    if not isinstance(hint, str) or not 1 <= len(hint.strip()) <= 140 or hint.strip() == answer:
        return None
    key = "%s\n%s" % (start, answer)
    return {"kind": "effect", "id": "fx-" + hashlib.sha256(key.encode()).hexdigest()[:16],
            "t": round(start + shift, 2), "dur": 6, "text": "Watch closely. How did they pull off this effect?",
            "hint": hint.strip(), "answer": answer, "safeAt": math.ceil((c["t"] + shift) * 100) / 100,
            **target_fields(effect)}


def payload(doc, kinds=OLD_KINDS, scenes=False):
    off = doc.get("offset", 0)
    cues = []
    for c in doc["cues"]:
        text = " ".join(str(c.get("text", "")).split())
        kind = c.get("kind", "trivia")
        if not text or kind == "effect":  # interactive questions live on the underlying verified trivia
            continue
        shift = 0 if c.get("fixed") else off
        if kind == "trivia" and "effect" in kinds and "effect" in c:
            question = effect_cue(c, shift, text)
            if question:
                cues.append(question)
                continue
        if kind not in kinds:
            continue
        cue = {"t": round(c["t"] + shift, 2), "text": text, "kind": kind,
               "dur": c["secs"] if kind == "formation" and c.get("secs") else max(8, min(20, 4 + len(text) // 12))}
        if kind == "trivia":
            cue.update(target_fields(c))
        if kind in ("play", "lineup", "formation"):
            for key in ("shade", "shade2"):
                if isinstance(c.get(key), str) and re.fullmatch(r"#[0-9A-Fa-f]{6}", c[key]):
                    cue[key] = c[key]
        if kind == "lineup":
            cue.update(offense=c["offense"], defense=c["defense"], left=c["left"], dur=c["secs"], fadeMs=c["fade_ms"],
                       xLeft=round(0.5 - popup.LINEUP_DX, 3), xRight=round(0.5 + popup.LINEUP_DX, 3), y=popup.LINEUP_Y,
                       width=popup.LINEUP_WIDTH)
            if c["note"]:
                cue["note"] = c["note"]
        if kind == "play" and popup.PLAY_FLASH > 0:         # the heads-up blinks a frame around the screen this often...
            cue.update(flash=popup.PLAY_FLASH, flashMs=popup.PLAY_FLASH_MS, flashWidth=popup.PLAY_FLASH_DP)
            if re.fullmatch(r"#[0-9A-Fa-f]{6}", c.get("tint") or ""):
                cue["tint"] = c["tint"]                     # ...in this colour (the team it is good for), else the accent
        cues.append(cue)
    cues.sort(key=lambda c: c["t"])
    body = {"title": doc["title"], "cues": cues}
    if scenes:
        body["sceneBreaks"] = scene_breaks(doc)
    version_data = body if scenes else cues
    body["version"] = hashlib.sha1(json.dumps(version_data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:12]
    return body


def poparr_lookup(jid, kinds, scenes, shield):
    path = os.getenv("POPARR_SOCKET")
    if not path or not re.fullmatch("[0-9a-f]{32}",jid):
        return {}
    try:
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
            client.settimeout(2.4)
            client.connect(path)
            query = dict(id=jid,kinds=kinds,scenes=scenes,shield=shield)
            client.sendall(json.dumps(query).encode()+b"\n")
            with client.makefile("rb") as stream:
                reply = json.loads(stream.readline(2*1024*1024+1024))
            if isinstance(reply,dict):
                return reply
    except (OSError,ValueError):
        pass
    return {}


def combine(manual, sheet, preview):
    """Keep authored kinds. A requested Shield preview replaces only its own layer."""
    if not manual or not sheet:
        return manual or sheet
    old, new = manual["cues"], sheet["cues"]
    replace = set(preview)
    # Questions and their automatic answers are one group.
    if replace.intersection(("trivia","effect")):
        replace.update(("trivia","effect"))
    keep = {c["kind"] for c in old} - replace
    if keep.intersection(("trivia","effect")):
        keep.update(("trivia","effect"))
    cues = [c for c in old if c["kind"] in keep] + [c for c in new if c["kind"] not in keep]
    body = dict(title=manual["title"],cues=sorted(cues,key=lambda x:x["t"]))
    if "sceneBreaks" in sheet or "sceneBreaks" in manual:
        body["sceneBreaks"] = (None if "scene" in replace else manual.get("sceneBreaks")) or sheet.get("sceneBreaks",[])
    raw = json.dumps(body,sort_keys=True,ensure_ascii=False).encode()
    if len(raw)>2*1024*1024-512 or len(cues)>2000:
        return manual
    body["version"] = hashlib.sha256(raw).hexdigest()[:12]
    return body


def answer(path_and_query, *, shield=False):
    """-> (status, body dict) for a GET."""
    u = urllib.parse.urlsplit(path_and_query[:2000])
    q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
    if u.path == "/v1/health":
        return 200, {"ok": True, "films": len({id(d) for d in table().values() if d.get("cues")})}
    if u.path == "/v1/cues":
        if not (q.get("jellyfinId") or q.get("title")):
            return 400, {"error": "give jellyfinId or title"}
        jid = (q.get("jellyfinId") or "").lower()
        if q.get("draws") == "1" and popup.STATE and re.fullmatch(r"[0-9a-f]{32}", jid):
            # the asking app draws this film's bubbles itself: tell the overlay player (popup.py) to stay quiet for it
            # and which kinds it draws: the overlay keeps drawing the others
            mark = os.path.join(popup.STATE, "drawn-" + jid)
            kinds = [k.strip() for k in (q.get("kinds") or "").split(",") if k.strip() in popup.KINDS] or list(OLD_KINDS)
            try:
                with open(mark + ".tmp", "w") as f:
                    f.write(",".join(kinds))
                os.replace(mark + ".tmp", mark)
            except OSError as e:
                popup.log("could not write", mark, e)
        asked = [k.strip() for k in (q.get("kinds") or "").split(",") if k.strip()]
        kinds = tuple(k for k in popup.KINDS if k in asked) if asked else OLD_KINDS
        scenes = q.get("scenes") == "1"
        result = poparr_lookup(jid,kinds,scenes,shield and q.get("draws")=="1")
        if result.get("managed") and popup.STATE and q.get("draws")=="1" and re.fullmatch("[0-9a-f]{32}",jid):
            try:
                with open(os.path.join(popup.STATE,"managed-"+jid),"w"):
                    pass
            except OSError:
                pass
        doc = find(q)
        manual = payload(doc,kinds,scenes=scenes) if doc else None
        body = combine(manual,result.get("sheet"),result.get("preview",[]))
        if not body or (not manual and not body["cues"] and not body.get("sceneBreaks")):
            return 404, {"status":"none"}
        pic = picture(jf_item(q.get("jellyfinId")))
        if pic:
            body["picture"] = pic
        return 200, body
    return 404, {"error": "unknown path"}


LAST = {}


class Handler(http.server.BaseHTTPRequestHandler):
    server_version, sys_version, protocol_version = "popup-cues", "", "HTTP/1.1"

    def do_GET(self):
        try:
            shield = (self.client_address[0] == os.getenv("POPARR_SHIELD_IP") and
                      self.headers.get("X-Popup-Client") == "McTheater")
            status, body = answer(self.path,shield=shield)
        except Exception as e:
            popup.log("error:", repr(e))
            status, body = 500, {"error": "internal"}
        data = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)
        seen = (self.client_address[0], self.path, status, body.get("version"))
        if not self.path.startswith("/v1/health") and (seen != LAST.get("seen") or time.time() - LAST.get("at", 0) > 600):
            LAST.update(seen=seen, at=time.time())      # an app re-asks every minute while a film plays; log changes only
            popup.log("%s %s -> %d %s (client %s)" % (self.client_address[0], self.path[:160], status,
                      "%d cues" % len(body["cues"]) if status == 200 and "cues" in body else "",
                      (self.headers.get("X-Popup-Client") or "-")[:40]))

    def log_message(self, *a):                 # we log ourselves
        pass


if __name__ == "__main__":
    popup.log("cue service on port %d; films with bubbles: %d; jellyfin lookup %s"
              % (PORT, answer("/v1/health")[1]["films"], "on" if popup.JF_URL and popup.JF_KEY else "off"))
    http.server.ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
