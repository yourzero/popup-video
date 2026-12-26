#!/bin/bash
# Find the long takes of one library film, so the player can announce each one just before it starts
# ("Long take coming up: the next shot runs about 1 min 40 s without a cut."). Run on the server, as a user that may
# use docker. Settings come from .env beside this script (MEDIA_LIB is required).
#   bash add_takes.sh "<film folder under MEDIA_LIB>" [cue file name without .json]
# The second argument is only needed when the film's cue file is not named after its folder (cues/sully.json).
# Steps: 1) the Jellyfin container's ffmpeg decodes the whole film once at low priority and writes how much every
#           frame differs from the one before -> work/<slug>/frames.txt (about 15 min for a 1080p film, well over
#           half an hour for 4K; reused on later runs),
#        2) find_takes.py turns that into shots and keeps the long ones -> cues/takes/<name>.json.
# Only works for files in the library (it measures the actual video), and the times are right for that file only.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
if [ -f "$HERE/.env" ]; then set -a; . "$HERE/.env"; set +a; fi
P=${POPUP_DIR:-$HERE}                            # this folder, as docker should mount it
LIB=${MEDIA_LIB:?set MEDIA_LIB in .env: the media library folder on this host}; LIB=${LIB%/}
JLIB=${MEDIA_IN_JELLYFIN:-/data}                 # the same folder as the Jellyfin container sees it
JF=${JELLYFIN_CONTAINER:-jellyfin}
RUN_AS=${RUN_AS:-$(id -u):$(id -g)}              # owner of the files the steps write
IMG=python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
FF=${JELLYFIN_FFMPEG:-/usr/lib/jellyfin-ffmpeg}
slug() { tr '[:upper:]' '[:lower:]' | sed -E 's/[^a-z0-9]+/-/g; s/^-|-$//g'; }
cd /
DIR=${1:?usage: add_takes.sh "<film folder under $LIB>" [cue file name]}; DIR=${DIR%/}
case "$DIR" in "$LIB"/*) ;; *) echo "folder must be under $LIB"; exit 1;; esac
REL=${DIR#"$LIB"/}
VID=$(find "$DIR" -maxdepth 1 -type f \( -name '*.mkv' -o -name '*.mp4' -o -name '*.m4v' \) -printf '%s\t%p\n' | sort -nr | head -1 | cut -f2)
[ -n "$VID" ] || { echo "no video file in $DIR"; exit 1; }
IN="$JLIB/$REL/$(basename "$VID")"
SLUG=$(basename "$DIR" | slug); NAME=${2:-$SLUG}; W=$P/work/$SLUG; mkdir -p "$W" "$P/cues/takes"; chown "$RUN_AS" "$W" "$P/cues/takes"
if [ -s "$W/frames.txt" ] && [ "$W/frames.txt" -nt "$VID" ]; then
  echo "== $SLUG: using the frame data from an earlier scan"
else
  echo "== $SLUG: scanning the picture for cuts ($(date +%H:%M); about 15 min for 1080p, longer for 4K)"
  docker exec "$JF" nice -n 19 $FF/ffmpeg -v error -threads 6 -i "$IN" -an -sn \
    -vf "scale=320:-2:flags=fast_bilinear,format=gray,scdet=threshold=0,metadata=print:file=-" -f null - > "$W/frames.txt.part"
  mv "$W/frames.txt.part" "$W/frames.txt"; chown "$RUN_AS" "$W/frames.txt"
fi
if [ ! -s "$W/subs.srt" ]; then                  # only used to know where the dialogue ends (credits are not announced)
  IDX=$(docker exec "$JF" $FF/ffprobe -v error -select_streams s -show_entries stream=index,codec_name:stream_tags=language \
        -of csv=p=0 "$IN" | grep -E ',(subrip|ass|ssa|mov_text|webvtt)' | { grep -E ',(eng|en)$' || cat; } | head -1 | cut -d, -f1) || true
  if [ -n "$IDX" ]; then
    docker exec "$JF" $FF/ffmpeg -v error -i "$IN" -map "0:$IDX" -f srt - > "$W/subs.srt" </dev/null || rm -f "$W/subs.srt"
    chown "$RUN_AS" "$W/subs.srt" 2>/dev/null || true
  fi
fi
SRT=(); [ -s "$W/subs.srt" ] && SRT=(--srt "/app/work/$SLUG/subs.srt")
TITLE=$(basename "$DIR")
docker run --rm -e "TZ=${TZ:-UTC}" -u "$RUN_AS" --network none -v "$P:/app:ro" -v "$P/work:/app/work:ro" -v "$P/cues/takes:/app/cues/takes" "$IMG" python3 -u -I /app/find_takes.py \
  --frames "/app/work/$SLUG/frames.txt" "${SRT[@]}" --title "$TITLE" --out "/app/cues/takes/$NAME.json"
if [ ! -e "$P/cues/$NAME.json" ]; then           # no trivia yet: a cue file without bubbles, so the player knows the film
  python3 -I -c 'import json,re,sys; t=re.sub(r"\s*\(\d{4}\)\s*$","",sys.argv[1]); json.dump({"title":t,"match":[t],"cues":[],"stub":"no trivia yet; made by add_takes.sh so the long takes are announced. add_film.sh replaces it."},open(sys.argv[2],"w"),indent=1)' \
    "$TITLE" "$P/cues/$NAME.json"
  chown "$RUN_AS" "$P/cues/$NAME.json"; echo "made cues/$NAME.json without bubbles (title \"${TITLE% (*}\")"
fi
echo "== done: cues/takes/$NAME.json (the player reads it within 30 s)"
