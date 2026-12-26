#!/usr/bin/env python3
"""Download an English subtitle file (timed dialogue) for a film by IMDb id, for films that have no text subtitle
track of their own (image-only subtitles, or a title watched on a streaming service).

    get_subs.py --imdb tt0092925 --out work/dragnet-1987/subs.srt [--ref pgs_times.txt] [--lang eng]

Source: the OpenSubtitles.org search API (no account). Which file is picked:
  --ref given (one timestamp in seconds per line, e.g. the packet times of the film's own image-subtitle track):
        the candidates are compared with those times; the one that lines up best wins and is shifted by the
        measured offset. This VERIFIES the sync against the actual file.
  no --ref: the candidates are grouped by where their last line falls (different cuts and releases differ); the most
        downloaded file of the largest group wins. Sync is then a good guess, not verified.
Writes <out> and <out>.source.json (what was picked and why). Exit 2 = nothing usable found. Stdlib only.
"""
import argparse, bisect, collections, gzip, json, re, sys, time, urllib.request

API = "https://rest.opensubtitles.org/search/imdbid-%s/sublanguageid-%s"
UA = "TemporaryUserAgent"          # the user agent this API documents for unregistered clients
TIME = re.compile(r"(\d+):(\d\d):(\d\d)[,.](\d{1,3})\s*-->\s*(\d+):(\d\d):(\d\d)[,.](\d{1,3})")
ADS = re.compile(r"opensubtitles|osdb\.link|advertise your product|become vip member|subtitles? (by|downloaded)|"
                 r"synced? (and|&) corrected|www\.[a-z0-9-]+\.(com|org|net)|^\s*subs? by", re.I | re.M)


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def get(url, timeout=40):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    for wait in (0, 5, 15):
        time.sleep(wait)
        try:
            return urllib.request.urlopen(req, timeout=timeout).read()
        except Exception as e:
            err = e
    raise err


def secs(h, m, s, ms):
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms.ljust(3, "0")) / 1000.0


def stamp(t):
    t = max(0.0, t)
    ms = int(round(t * 1000))
    return "%02d:%02d:%02d,%03d" % (ms // 3600000, ms // 60000 % 60, ms // 1000 % 60, ms % 1000)


def parse(text):
    """-> [(start, end, body)] with ad blocks removed."""
    out = []
    for block in re.split(r"\n\s*\n", text.replace("\r", "")):
        m = TIME.search(block)
        if not m:
            continue
        body = block[m.end():].strip("\n")
        if not body.strip() or ADS.search(body):
            continue
        g = m.groups()
        out.append((secs(*g[:4]), secs(*g[4:]), body))
    return out


def write(rows, offset, path):
    with open(path, "w", encoding="utf-8") as f:
        n = 0
        for a, b, body in rows:
            if a + offset < 0:
                continue
            n += 1
            f.write("%d\n%s --> %s\n%s\n\n" % (n, stamp(a + offset), stamp(b + offset), body))


def decode(raw, enc):
    for e in (enc or "utf-8", "utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw.decode(e)
        except (UnicodeDecodeError, LookupError):
            pass
    return raw.decode("latin-1")


def best_offset(starts, ref, span=240.0, step=0.1):
    """Shift (seconds) that makes the most subtitle start times coincide with a reference time, and the share that do."""
    hist = collections.Counter()
    for s in starts:
        for p in ref[bisect.bisect_left(ref, s - span):bisect.bisect_right(ref, s + span)]:
            hist[round((p - s) / step)] += 1
    if not hist:
        return 0.0, 0.0
    b = max(hist, key=lambda k: hist[k - 1] + hist[k] + hist[k + 1])
    near = [k for k in (b - 1, b, b + 1) if hist[k]]
    off = sum(k * hist[k] for k in near) / sum(hist[k] for k in near) * step
    hit = 0
    for s in starts:
        i = bisect.bisect_left(ref, s + off - 0.25)
        hit += i < len(ref) and ref[i] <= s + off + 0.25
    return off, hit / max(1, len(starts))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--imdb", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--lang", default="eng")
    ap.add_argument("--ref", help="file with reference timestamps (seconds, one per line) from the film's own subtitle track")
    ap.add_argument("--tries", type=int, default=8, help="how many candidates to download and compare at most")
    a = ap.parse_args()
    digits = re.sub(r"\D", "", a.imdb)
    if not digits:
        sys.exit("no IMDb id")
    found = json.loads(get(API % (digits, a.lang)))
    cands = [x for x in found if x.get("SubFormat") == "srt" and x.get("SubSumCD") == "1" and x.get("SubBad") != "1"
             and x.get("SubAutoTranslation") != "1" and x.get("SubForeignPartsOnly") != "1"
             and x.get("IDMovieImdb", "").lstrip("0") == digits.lstrip("0") and x.get("MovieKind") == "movie"]
    for x in cands:
        x["_dl"] = int(x.get("SubDownloadsCnt") or 0)
        try:
            h, m, s = x.get("SubLastTS", "").split(":")
            x["_last"] = int(h) * 3600 + int(m) * 60 + int(s)
        except ValueError:
            x["_last"] = 0
    cands = [x for x in cands if x["_last"] > 600]
    log("opensubtitles: %d results, %d usable" % (len(found), len(cands)))
    if not cands:
        sys.exit(2)
    ref = sorted(float(l) for l in open(a.ref) if l.strip()) if a.ref else None

    groups = collections.defaultdict(list)          # same cut and release family end at about the same time
    for x in cands:
        groups[x["_last"] // 20].append(x)
    size = lambda k: sum(len(groups.get(k + d, [])) for d in (-1, 0, 1))
    if ref:   # one or two from every sizeable group, most downloaded first, so different cuts all get compared
        order, seen = [], set()
        for k in sorted(groups, key=lambda k: (-size(k), k)):
            for x in sorted(groups[k], key=lambda x: -x["_dl"])[:2]:
                if x["IDSubtitleFile"] not in seen:
                    seen.add(x["IDSubtitleFile"])
                    order.append(x)
    else:
        top = max(groups, key=lambda k: (size(k), sum(x["_dl"] for x in groups[k])))
        order = sorted((x for d in (-1, 0, 1) for x in groups.get(top + d, [])), key=lambda x: -x["_dl"])

    best = None
    for x in order[:a.tries]:
        try:
            rows = parse(decode(gzip.decompress(get(x["SubDownloadLink"])), x.get("SubEncoding")))
        except Exception as e:
            log("  download failed:", x.get("SubFileName"), e)
            continue
        if len(rows) < 50:
            continue
        off, score = best_offset([r[0] for r in rows], ref) if ref else (0.0, None)
        log("  %-60s last %s  %7d downloads  %s" % (x.get("SubFileName", "")[:60], x.get("SubLastTS"), x["_dl"],
            "offset %+.1fs, %d%% of lines on a reference time" % (off, score * 100) if ref else "%d lines" % len(rows)))
        if best is None or (score or 0) > (best[3] or 0):
            best = (x, rows, off, score)
        if not ref or score >= 0.85:
            break
        time.sleep(1)
    if best is None:
        sys.exit(2)
    x, rows, off, score = best
    verified = bool(ref) and score >= 0.5
    if ref and not verified:
        log("no candidate lines up with the film's own subtitle times (best %d%%); using it unshifted, sync NOT verified" % (score * 100))
        off = 0.0
    write(rows, off if abs(off) >= 0.15 else 0.0, a.out)
    info = {"source": "opensubtitles.org", "file": x.get("SubFileName"), "release": x.get("MovieReleaseName"),
            "id": x.get("IDSubtitleFile"), "downloads": x["_dl"], "last_line": x.get("SubLastTS"), "lines": len(rows),
            "hearing_impaired": x.get("SubHearingImpaired") == "1", "sync_verified": verified,
            "offset_applied": round(off, 2) if abs(off) >= 0.15 else 0.0, "match": round(score, 2) if score is not None else None,
            "candidates": len(cands)}
    json.dump(info, open(a.out + ".source.json", "w"), indent=1)
    log("picked %s (%s)" % (info["file"], "sync verified, shifted %+.1fs" % info["offset_applied"] if verified else "sync not verified"))


if __name__ == "__main__":
    main()
