#!/bin/sh
# Rebuilds share.jar. Needs a JDK and the Android SDK: ANDROID_HOME with a platform and build-tools.
set -e
cd "$(dirname "$0")"
jar=$(ls -d "$ANDROID_HOME"/platforms/*/android.jar | sort -V | tail -1)
d8=$(ls -d "$ANDROID_HOME"/build-tools/*/d8 | sort -V | tail -1)
out=$(mktemp -d)
trap 'rm -rf "$out"' EXIT
javac -nowarn -source 8 -target 8 -bootclasspath "$jar" -d "$out" Share.java
"$d8" --release --min-api 21 --lib "$jar" --output "$out/share.zip" "$out/Share.class"
mv "$out/share.zip" share.jar
