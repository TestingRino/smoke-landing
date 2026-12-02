#!/usr/bin/env bash
# Give one app its own database on the production Cloud SQL instance, and store how to reach it
# as the app's production secret DATABASE_URL (prod-<app>-DATABASE_URL). Run in Cloud Shell:
#   ./gcp/prod-database.sh <app-repo> [--rotate]
#
# - creates the app's production identity (if the first deploy hasn't yet) and lets it connect to Cloud SQL;
# - creates database + user <app_slug>; the password is random and is only ever written to Secret Manager
#   (never printed). --rotate sets a new password and a new secret version (redeploy to pick it up).
# The URL uses the Cloud SQL socket Cloud Run mounts when .smoke.yml has `production: {cloudsql: true}`.
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=../scripts/lib.sh
source scripts/lib.sh
source gcp/lib.sh
REPO="${1:?app repo}"; ROTATE="${2:-}"
validate_repo "$REPO"
[[ -n "${PROD_PROJECT:-}" ]] || die "PROD_PROJECT is empty in smoke.config.env: run gcp/bootstrap-prod.sh first"
G=(--project "$PROD_PROJECT" --quiet)
INSTANCE="$PROD_SQL_INSTANCE"; CONN="$PROD_PROJECT:$PROD_REGION:$INSTANCE"
name="$(slug "$REPO" | tr '-' '_')"; secret="$(prod_secret_name "$REPO" DATABASE_URL)"
sa="$(prod_sa_email "$REPO")"

say "Production identity $sa"
gcloud iam service-accounts describe "$sa" "${G[@]}" >/dev/null 2>&1 || \
  gcloud iam service-accounts create "$(prod_sa_id "$REPO")" "${G[@]}" \
    --display-name "prod runtime: ${REPO:0:60}" --description "Cloud Run identity (production) for smoke-landing app $OWNER/$REPO"
bind gcloud projects add-iam-policy-binding "$PROD_PROJECT" --member "serviceAccount:$sa" --role roles/cloudsql.client --condition=None --quiet

say "Database $name on $INSTANCE"
gcloud sql databases describe "$name" --instance "$INSTANCE" "${G[@]}" >/dev/null 2>&1 || \
  gcloud sql databases create "$name" --instance "$INSTANCE" "${G[@]}"

have_secret=false
gcloud secrets versions list "$secret" "${G[@]}" --filter=state=enabled --limit=1 --format='value(name)' 2>/dev/null | grep -q . && have_secret=true
user_exists=false
gcloud sql users list --instance "$INSTANCE" "${G[@]}" --format='value(name)' | grep -qx "$name" && user_exists=true
if $have_secret && $user_exists && [[ "$ROTATE" != --rotate ]]; then
  echo "User $name and secret $secret already exist; nothing to change (use --rotate for a new password)."
  exit 0
fi

pw="$(openssl rand -hex 24)"   # hex: no characters that need escaping in a URL
if $user_exists; then
  gcloud sql users set-password "$name" --instance "$INSTANCE" "${G[@]}" --password "$pw" >/dev/null
else
  gcloud sql users create "$name" --instance "$INSTANCE" "${G[@]}" --password "$pw" >/dev/null
fi
gcloud secrets describe "$secret" "${G[@]}" >/dev/null 2>&1 || \
  gcloud secrets create "$secret" "${G[@]}" --replication-policy automatic \
    --labels "managed-by=smoke-landing,prod-app=$(label_val "$REPO")" >/dev/null
printf 'postgresql+psycopg://%s:%s@/%s?host=/cloudsql/%s' "$name" "$pw" "$name" "$CONN" \
  | gcloud secrets versions add "$secret" "${G[@]}" --data-file=- >/dev/null
unset pw
echo "Saved $secret (value not shown). It reaches the app on its next production deploy."
