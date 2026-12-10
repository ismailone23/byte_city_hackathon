#!/usr/bin/env bash
# Pull-based CD, run every minute by nightwatch-deploy.timer on the VPS.
# Ships origin/main only after its CI "test" job succeeded; rolls back if /health fails.
# `touch /srv/nightwatch/FREEZE` stops all deploys: a restart wipes the nights in progress.
set -euo pipefail

# Wrapped in a function: bash reads scripts lazily and this one checks out a new copy of itself.
main() {
  ROOT=/srv/nightwatch
  SLUG=ismailone23/byte_city_hackathon
  ADDR=127.0.0.1:8010
  cd "$ROOT/repo"
  exec 9>"$ROOT/deploy.lock"; flock -n 9 || exit 0
  [ -e "$ROOT/FREEZE" ] && exit 0

  git fetch -q origin main
  new=$(git rev-parse origin/main)
  for f in deployed failed; do [ "$new" = "$(cat "$ROOT/$f" 2>/dev/null || true)" ] && exit 0; done

  ci=$(gh api "repos/$SLUG/commits/$new/check-runs" \
    --jq '[.check_runs[] | select(.name == "test") | .conclusion] | first // "pending"')
  [ "$ci" = success ] || { echo "CI is '$ci' for ${new:0:7}, not deploying"; exit 0; }

  git checkout -q --detach "$new"
  docker build -q --label sha="$new" -t "nightwatch:${new:0:7}" . >/dev/null
  prev=$(docker inspect -f '{{.Config.Image}}' nightwatch 2>/dev/null || true)
  run() {
    docker rm -f nightwatch >/dev/null 2>&1 || true
    docker run -d --name nightwatch --restart unless-stopped --env-file "$ROOT/nightwatch.env" \
      -e GIT_SHA="$(docker inspect -f '{{index .Config.Labels "sha"}}' "$1")" \
      -p "$ADDR:8000" "$1" >/dev/null
  }
  run "nightwatch:${new:0:7}"
  for _ in $(seq 20); do
    if curl -fs "http://$ADDR/health" >/dev/null; then
      echo "$new" > "$ROOT/deployed"; echo "deployed ${new:0:7}"; exit 0
    fi
    sleep 1
  done
  echo "${new:0:7} failed /health, rolling back to ${prev:-nothing}"
  echo "$new" > "$ROOT/failed"
  [ -n "$prev" ] && run "$prev"
  exit 1
}
main "$@"
exit
