#!/bin/sh
# Maven Central의 jar을 받아 해시를 확인하고 시험 환경을 띄움
set -eu
cd "$(dirname "$0")"
mkdir -p .work/jars .work/sql .work/state
chmod 777 .work/state
while read -r sum path; do
  jar=.work/jars/${path##*/}
  [ -f "$jar" ] || curl -fsSL --retry 3 -o "$jar" "https://repo1.maven.org/maven2/$path"
  echo "$sum  $jar" | shasum -a 1 -c - >/dev/null
done < jars.sha1
docker compose up -d --quiet-pull --wait --wait-timeout 180
