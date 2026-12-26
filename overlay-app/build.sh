#!/bin/bash
# Builds popup-overlay.apk without Gradle: aapt2 -> javac -> d8 -> zipalign -> apksigner.
#   bash build.sh        (work files go to /tmp, the signed apk lands beside this script)
# Needs ANDROID_BUILD (in ../.env or the environment): a folder with sdk/build-tools/35.0.0, sdk/platforms/android-36,
# jdk-21 and a debug.keystore (password "android"). Needs senders.txt beside this script: the addresses that may post
# bubbles, one per line (see senders.example.txt). Anything else gets a 403 from the app.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
if [ -f "$HERE/../.env" ]; then set -a; . "$HERE/../.env"; set +a; fi
A=${ANDROID_BUILD:?set ANDROID_BUILD in .env (folder with the Android SDK, a JDK and debug.keystore)}
BT=$A/sdk/build-tools/35.0.0
JAR=$A/sdk/platforms/android-36/android.jar
export JAVA_HOME=$A/jdk-21 PATH=$A/jdk-21/bin:$PATH
OUT=${OUT:-/tmp/popup-overlay-build}
VER=$(cat "$HERE/VERSION")
IFS=. read -r MA MI PA <<<"$VER"
CODE=$((MA * 10000 + MI * 100 + PA))
rm -rf "$OUT"; mkdir -p "$OUT/gen/home/popup/overlay" "$OUT/cls" "$OUT/dex"
[ -f "$HERE/senders.txt" ] || { echo "no senders.txt: copy senders.example.txt and put your server's address in it"; exit 1; }
LIST=$(grep -Eo '^[0-9a-fA-F:.]+' "$HERE/senders.txt" | sed 's/.*/"&"/' | paste -sd, -)
printf 'package home.popup.overlay;\nfinal class Senders { static final String[] ALLOWED = {%s}; }\n' "$LIST" > "$OUT/gen/home/popup/overlay/Senders.java"
echo "senders allowed to post: ${LIST:-none (loopback only)}"
cd /
"$BT/aapt2" compile --dir "$HERE/res" -o "$OUT/res.zip"
"$BT/aapt2" link -o "$OUT/base.apk" -I "$JAR" --manifest "$HERE/AndroidManifest.xml" --min-sdk-version 26 \
    --target-sdk-version 30 --version-code "$CODE" --version-name "$VER" --java "$OUT/gen" "$OUT/res.zip"
find "$HERE/src" "$OUT/gen" -name '*.java' > "$OUT/sources.txt"
javac -source 11 -target 11 -Xlint:-options -cp "$JAR" -d "$OUT/cls" @"$OUT/sources.txt"
find "$OUT/cls" -name '*.class' > "$OUT/classes.txt"
"$BT/d8" --release --min-api 26 --lib "$JAR" --output "$OUT/dex" @"$OUT/classes.txt"
(cd "$OUT/dex" && zip -q -j ../base.apk classes.dex)
"$BT/zipalign" -f 4 "$OUT/base.apk" "$OUT/aligned.apk"
"$BT/apksigner" sign --ks "$A/debug.keystore" --ks-pass pass:android --out "$HERE/popup-overlay.apk" "$OUT/aligned.apk"
rm -f "$HERE/popup-overlay.apk.idsig"
ls -l "$HERE/popup-overlay.apk"; sha256sum "$HERE/popup-overlay.apk"
