#!/bin/bash
# Make the pop-up trivia cue file for one film. Run on the server, as a user that may use docker.
#   bash add_film.sh "/srv/media/movies/Sully (2016)"                            a film in the library
#   bash add_film.sh --title "Heat" [1995] [tt0113277]                           a film watched on a streaming service
#   bash add_film.sh --focus "how the magic tricks are really done" "<folder>"   optional, first: what to dig into most
# Settings come from .env beside this script (see .env.example); MEDIA_LIB is needed for films in the library.
# Steps: 1) timed dialogue: a TEXT subtitle track from the video (Jellyfin container's ffmpeg); if the film has none,
#           or is not in the library, get_subs.py downloads one (checked against the film's own image-subtitle
#           timings when it has an image track; unverified for streaming titles),
#        2) gather.py: the LLM researches sources (Wikipedia + SearXNG web search) -> work/<slug>/facts.txt,
#        3) gen_cues.py: the LLM writes timed bubbles, checks them against the sources and for spoilers -> cues/<slug>.json.
#        4) library films only: add_takes.sh scans the picture for long takes -> cues/takes/<slug>.json (TAKES=0 skips it).
# STRICT=1 adds the two strict last checks (gen_cues.py --strict) that automatic runs use; without it, read the
# bubbles yourself before trusting them.
# The running popup-video container picks the new cue file up within 30 s. Steps 1-3 take about 3-5 minutes, step 4
# another 15 minutes or more.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
if [ -f "$HERE/.env" ]; then set -a; . "$HERE/.env"; set +a; fi
P=${POPUP_DIR:-$HERE}                            # this folder, as docker should mount it
LIB=${MEDIA_LIB:-}; LIB=${LIB%/}                 # the media library on this host; only needed for films that are in it
JLIB=${MEDIA_IN_JELLYFIN:-/data}                 # the same folder as the Jellyfin container sees it
JF=${JELLYFIN_CONTAINER:-jellyfin}
RUN_AS=${RUN_AS:-$(id -u):$(id -g)}              # owner of the files the steps write
IMG=python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
LLM=(); [ -z "${LLM_URL:-}" ] || LLM+=(-e "LLM_URL=$LLM_URL"); [ -z "${LLM_MODEL:-}" ] || LLM+=(-e "LLM_MODEL=$LLM_MODEL")
# The steps read web pages, so their container gets the code read-only and can write only work/.
RUN=(docker run --rm -e "TZ=${TZ:-UTC}" "${LLM[@]}" -u "$RUN_AS" --network "${SEARX_NETWORK:-searxng_default}"
     -v "$P:/app:ro" -v "$P/work:/app/work" ${LIB:+-v "$LIB:/media:ro"} "$IMG" python3 -u -I)
FF=${JELLYFIN_FFMPEG:-/usr/lib/jellyfin-ffmpeg}
mkdir -p "$P/work" "$P/cues"; chown "$RUN_AS" "$P/work"
slug() { tr '[:upper:]' '[:lower:]' | sed -E 's/[^a-z0-9]+/-/g; s/^-|-$//g'; }
field() { python3 -I -c 'import json,sys; print(json.load(sys.stdin).get(sys.argv[1]) or "")' "$1"; }
cd /
FOCUS=()
if [ "${1:-}" = "--focus" ]; then FOCUS=(--focus "${2:?--focus needs a text}"); shift 2; fi

if [ "${1:-}" = "--title" ]; then                # ---- not in the library: identify by title, download subtitles
  [ -n "${2:-}" ] || { echo 'usage: add_film.sh --title "<title>" [year] [imdb id]'; exit 1; }
  META=$("${RUN[@]}" /app/gather.py --title "$2" ${3:+--year "$3"} ${4:+--imdb "$4"} --print-meta)
  TITLE=$(field title <<<"$META"); YEAR=$(field year <<<"$META"); IMDB=$(field imdb <<<"$META")
  SLUG=$(echo "$TITLE $YEAR" | slug); W=$P/work/$SLUG; mkdir -p "$W"; chown "$RUN_AS" "$W"
  echo "== $SLUG: $TITLE ($YEAR) $IMDB, subtitles by download"
  "${RUN[@]}" /app/get_subs.py --imdb "$IMDB" --out "/app/work/$SLUG/subs.srt"
  GATHER=(--title "$TITLE" --year "$YEAR" --imdb "$IMDB")
else                                             # ---- a film folder in the library
  DIR=${1:?usage: add_film.sh "<film folder in the library>"   or   add_film.sh --title "<title>" [year] [imdb id]}; DIR=${DIR%/}
  [ -n "$LIB" ] || { echo "set MEDIA_LIB in .env: the media library folder on this host"; exit 1; }
  case "$DIR" in "$LIB"/*) ;; *) echo "folder must be under $LIB"; exit 1;; esac
  REL=${DIR#"$LIB"/}
  NFO=$(ls "$DIR"/movie.nfo "$DIR"/*.nfo 2>/dev/null | head -1) || true
  [ -n "$NFO" ] || { echo "no .nfo in $DIR"; exit 1; }
  VID=$(find "$DIR" -maxdepth 1 -type f \( -name '*.mkv' -o -name '*.mp4' -o -name '*.m4v' \) -printf '%s\t%p\n' | sort -nr | head -1 | cut -f2)
  [ -n "$VID" ] || { echo "no video file in $DIR"; exit 1; }
  IN="$JLIB/$REL/$(basename "$VID")"
  SLUG=$(basename "$DIR" | slug); W=$P/work/$SLUG; mkdir -p "$W"; chown "$RUN_AS" "$W"
  echo "== $SLUG: subtitles"
  rm -f "$W/subs.srt.source.json"                # left over from an earlier download run for the same film
  EXT=$(ls "$DIR"/*.en*.srt "$DIR"/*.eng*.srt "$DIR"/*.srt 2>/dev/null | head -1 || true)
  if [ -n "$EXT" ]; then
    cp "$EXT" "$W/subs.srt"; echo "using $(basename "$EXT")"
  else
    STREAMS=$(docker exec "$JF" $FF/ffprobe -v error -select_streams s \
              -show_entries stream=index,codec_name:stream_tags=language -of csv=p=0 "$IN")
    pick() {   # $1 = text | image  -> index of the best subtitle stream of that kind, or nothing
      python3 -I -c '
import sys
kinds={"text":("subrip","ass","ssa","mov_text","webvtt","text"),"image":("hdmv_pgs_subtitle","dvd_subtitle","dvb_subtitle")}[sys.argv[1]]
rows=[l.strip().split(",") for l in sys.stdin if l.strip()]
rows=[r for r in rows if len(r)>=2 and r[1] in kinds]
pref=["eng","spa","fre","fra","ger","deu","ita","por","dut","nld"] if sys.argv[1]=="text" else ["eng"]
rows.sort(key=lambda r: pref.index(r[2]) if len(r)>2 and r[2] in pref else 99)
print(rows[0][0] if rows else "")' "$1" <<<"$STREAMS"; }
    IDX=$(pick text)
    if [ -n "$IDX" ]; then
      echo "extracting text stream $IDX"
      docker exec "$JF" $FF/ffmpeg -v error -i "$IN" -map "0:$IDX" -f srt - > "$W/subs.srt"
    else
      IMDB=$(python3 -I -c 'import re,sys; m=re.search(r"<imdbid>\s*(tt\d+)|<uniqueid[^>]*type=\"imdb\"[^>]*>\s*(tt\d+)", open(sys.argv[1],encoding="utf-8",errors="replace").read()); print((m.group(1) or m.group(2)) if m else "")' "$NFO")
      [ -n "$IMDB" ] || { echo "no text subtitle track and no IMDb id in the .nfo; put an .srt beside the film and rerun"; exit 2; }
      PIDX=$(pick image); REF=()
      if [ -n "$PIDX" ]; then      # the image track cannot be read as text, but its timings tell which download fits
        echo "no text track; reading the timings of image subtitle stream $PIDX (reads the whole file once)"
        if timeout 1200 docker exec "$JF" $FF/ffprobe -v error -select_streams "$PIDX" -show_entries packet=pts_time \
             -of csv=p=0 "$IN" | grep -E '^[0-9.]+$' | sort -n -u > "$W/ref_times.txt" && [ "$(wc -l < "$W/ref_times.txt")" -gt 100 ]; then
          chown "$RUN_AS" "$W/ref_times.txt"; REF=(--ref "/app/work/$SLUG/ref_times.txt")
        else
          echo "could not read image subtitle timings; the downloaded file will not be sync-checked"
        fi
      fi
      "${RUN[@]}" /app/get_subs.py --imdb "$IMDB" --out "/app/work/$SLUG/subs.srt" "${REF[@]}"
    fi
  fi
  GATHER=(--nfo "/media/$REL/$(basename "$NFO")")
fi
chown "$RUN_AS" "$W"/subs.srt* 2>/dev/null || true
[ "$(grep -c -- '-->' "$W/subs.srt")" -gt 50 ] || { echo "subtitle file looks empty"; exit 2; }

echo "== $SLUG: research"
"${RUN[@]}" /app/gather.py "${GATHER[@]}" "${FOCUS[@]}" --srt "/app/work/$SLUG/subs.srt" --out "/app/work/$SLUG"
TITLE=$(field title < "$W/meta.json")
echo "== $SLUG: bubbles for \"$TITLE\""
"${RUN[@]}" /app/gen_cues.py --title "$TITLE" --srt "/app/work/$SLUG/subs.srt" --facts "/app/work/$SLUG/facts.txt" \
     --meta "/app/work/$SLUG/meta.json" --out "/app/work/$SLUG/cues.json" ${STRICT:+--strict}
cp "$W/cues.json" "$P/cues/$SLUG.json"; chown "$RUN_AS" "$P/cues/$SLUG.json"
echo "== done: cues/$SLUG.json"
if "${RUN[@]}" /app/film_extras.py "/app/work/$SLUG" "/app/work/$SLUG/cues.json" "/app/work/$SLUG/extras.json" &&
   [ -s "$W/extras.json" ]; then
  mkdir -p "$P/cues/extras"; chown "$RUN_AS" "$P/cues/extras"
  cp "$W/extras.json" "$P/cues/extras/$SLUG.json.part"
  chown "$RUN_AS" "$P/cues/extras/$SLUG.json.part"
  mv "$P/cues/extras/$SLUG.json.part" "$P/cues/extras/$SLUG.json"
fi
if [ -n "${DIR:-}" ] && [ "${TAKES:-1}" = 1 ]; then    # library film: also find its long takes (slow; the bubbles are already live)
  bash "$P/add_takes.sh" "$DIR" || echo "long-take scan failed (the trivia bubbles are not affected)"
fi
if [ -f "$W/subs.srt.source.json" ] && ! grep -q '"sync_verified": true' "$W/subs.srt.source.json"; then
  echo "NOTE: the subtitle timings were downloaded and could not be checked against the film. If bubbles come early"
  echo "      or late, add  \"offset\": <seconds>  (negative = earlier) at the top level of cues/$SLUG.json."
fi
