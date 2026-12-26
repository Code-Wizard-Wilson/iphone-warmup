#!/bin/sh
# Rebuilds reader.jar. Needs a JDK and the Android SDK: ANDROID_HOME with a platform and build-tools.
set -e
cd "$(dirname "$0")"
jar=$(ls -d "$ANDROID_HOME"/platforms/*/android.jar | sort -V | tail -1)
d8=$(ls -d "$ANDROID_HOME"/build-tools/*/d8 | sort -V | tail -1)
out=$(mktemp -d)
trap 'rm -rf "$out"' EXIT
javac -nowarn -source 8 -target 8 -bootclasspath "$jar" -d "$out" Reader.java
"$d8" --release --min-api 21 --lib "$jar" --output "$out/reader.zip" "$out/Reader.class"
mv "$out/reader.zip" reader.jar
