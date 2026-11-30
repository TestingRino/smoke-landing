#!/usr/bin/env bash
# Basic liveness check against the public URL.
source "$(dirname "$0")/lib.sh"
require APP_URL
hp="$(cfg health_path /)"; [[ "$hp" == /* ]] || die "health_path must start with /"
# Cloud Run's front end reserves paths ending in "z" (/healthz, /readyz, ...) and returns
# Google's own 404 without ever reaching the container.
[[ "${hp%%\?*}" != *z ]] || die "health_path $hp ends in 'z': Cloud Run reserves such paths and always returns 404. Use e.g. /health in .smoke.yml"
code=000
for i in $(seq 1 12); do
  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 "$APP_URL$hp" || true)"
  [[ "$code" =~ ^[23] ]] && break
  log "attempt $i: HTTP $code"; sleep 5
done
if [[ "$code" =~ ^[23] ]]; then
  echo "- ✅ Smoke check \`GET $hp\` → HTTP $code" | summary
else
  echo "- ❌ Smoke check \`GET $hp\` → HTTP $code (service left running for debugging: check Cloud Run logs)" | summary
  die "smoke check failed: HTTP $code"
fi
