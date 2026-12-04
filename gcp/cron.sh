#!/usr/bin/env bash
# Call an app's cron endpoint on a schedule with Cloud Scheduler, so background work (digests,
# reminders, feed refreshes) happens even though Cloud Run scales to zero. Run in Cloud Shell:
#   ./gcp/cron.sh <project> <region> <job-name> <url> <token-secret> [schedule] [header]
# e.g. production Scribe:
#   ./gcp/cron.sh <prod-project> us-central1 scribe-cron https://<prod-url>/api/digest/cron prod-scribe-CRON_TOKEN
# and staging Scribe (instead of a GitHub Actions schedule):
#   ./gcp/cron.sh testingrino-smoke us-central1 smoke-scribe-cron https://<staging-url>/api/digest/cron smoke-scribe-CRON_TOKEN
#
# The token is read from Secret Manager in YOUR shell and stored in the job's request header. Anyone who can
# view Cloud Scheduler jobs in that project can see it, so keep that role to project owners. Rotating the
# secret means running this again. Cost: 3 jobs per billing account are free, then $0.10/job/month.
set -euo pipefail
PROJECT="${1:?project}"; REGION="${2:?region}"; JOB="${3:?job name}"; URL="${4:?url}"; SECRET="${5:?token secret name}"
SCHEDULE="${6:-*/15 * * * *}"; HEADER="${7:-X-Cron-Token}"
[[ "$URL" == https://* ]] || { echo "url must be https" >&2; exit 1; }
G=(--project "$PROJECT" --location "$REGION" --quiet)
gcloud services enable cloudscheduler.googleapis.com --project "$PROJECT" --quiet
tok="$(gcloud secrets versions access latest --secret "$SECRET" --project "$PROJECT")"
[[ -n "$tok" ]] || { echo "secret $SECRET is empty" >&2; exit 1; }
common=(--schedule "$SCHEDULE" --time-zone UTC --uri "$URL" --http-method POST --attempt-deadline 300s)
if gcloud scheduler jobs describe "$JOB" "${G[@]}" >/dev/null 2>&1; then
  gcloud scheduler jobs update http "$JOB" "${G[@]}" "${common[@]}" --update-headers "$HEADER=$tok" >/dev/null
  echo "Updated $JOB ($SCHEDULE UTC) -> $URL"
else
  gcloud scheduler jobs create http "$JOB" "${G[@]}" "${common[@]}" --headers "$HEADER=$tok" >/dev/null
  echo "Created $JOB ($SCHEDULE UTC) -> $URL"
fi
unset tok
echo "Run it now:  gcloud scheduler jobs run $JOB --project $PROJECT --location $REGION"
echo "Last result: gcloud scheduler jobs describe $JOB --project $PROJECT --location $REGION --format='value(status,lastAttemptTime)'"
