#!/usr/bin/env bash
# Every minute: log local and public /health; restart the container after 3 straight local failures
# (a hung process). Crashes are already handled by Docker's restart policy.
set -uo pipefail
STATE=/srv/nightwatch/watchdog.failures
ok() { curl -fs --connect-timeout 3 --max-time 5 -o /dev/null "$1"; }
public=$(ok https://nightwatch.gotiq.co/health && echo up || echo DOWN)
if ok http://127.0.0.1:8010/health; then
  echo 0 > "$STATE"; echo "local up, public $public"
  exit 0
fi
n=$(( $(cat "$STATE" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$STATE"
echo "local DOWN ($n in a row), public $public"
if [ "$n" -ge 3 ]; then
  echo 0 > "$STATE"; docker restart nightwatch && echo "restarted nightwatch"
fi
