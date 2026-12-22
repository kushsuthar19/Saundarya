#!/bin/bash
# Saundarya watchdog: called once a minute by saundarya-watchdog.timer.
# Calls /api/health; after 3 failures in a row, restarts the app.
#
# Counts as a failure: no answer within 10 s, connection refused, or any 5xx
# (the health check returns 503 when the database does not answer).
# Anything else (200, and also 429 "too many requests") means the app is alive.

HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:8000/api/health}"
SERVICE="${SERVICE:-saundarya}"
MAX_FAILS="${MAX_FAILS:-3}"
STATE_DIR="${RUNTIME_DIRECTORY:-/run/saundarya-watchdog}"
COUNT_FILE="$STATE_DIR/failcount"

mkdir -p "$STATE_DIR"
fails=$(cat "$COUNT_FILE" 2>/dev/null || echo 0)

code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "$HEALTH_URL")
# curl prints 000 when there was no HTTP answer at all

if [ "$code" = "000" ] || [ "$code" -ge 500 ]; then
    fails=$((fails + 1))
    echo "health check failed (HTTP $code), $fails/$MAX_FAILS in a row"
    if [ "$fails" -ge "$MAX_FAILS" ]; then
        echo "restarting $SERVICE after $fails failed health checks"
        systemctl restart "$SERVICE"
        fails=0
    fi
else
    if [ "$fails" -gt 0 ]; then
        echo "health check OK again (HTTP $code) after $fails failure(s)"
    fi
    fails=0
fi

echo "$fails" > "$COUNT_FILE"
exit 0
