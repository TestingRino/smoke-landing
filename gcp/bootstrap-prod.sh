#!/usr/bin/env bash
# One-time setup of the PRODUCTION project: a separate project for apps that hold live data.
# Run in Cloud Shell as someone who owns both projects:
#   ./gcp/bootstrap-prod.sh <prod-project-id> [region] [smoke-project-id]
#
# What it does (safe to re-run):
#   - enables Cloud Run, Secret Manager, Cloud SQL Admin and Cloud Scheduler in the production project;
#   - lets the existing smoke-deployer (Workload Identity, smoke-landing main branch only) deploy there;
#   - lets production's Cloud Run pull ONLY released images (read on smoke-release, nothing else);
#   - creates one small Cloud SQL PostgreSQL instance with daily backups, point-in-time recovery and
#     deletion protection. Each app gets its own database on it: gcp/prod-database.sh <app>.
# Cost: Cloud SQL db-f1-micro + 10 GB ≈ $10-12/month; Cloud Run, Secret Manager and Scheduler pennies.
set -euo pipefail
PROD="${1:?production project id}"; REGION="${2:-us-central1}"
cd "$(dirname "$0")/.."
# shellcheck source=../smoke.config.env
source smoke.config.env
SMOKE="${3:-$GCP_PROJECT}"; INSTANCE="${PROD_SQL_INSTANCE:-smoke-prod-pg}"
[[ "$PROD" != "$SMOKE" ]] || { echo "The production project must not be the smoke project ($SMOKE): that is the point of it." >&2; exit 1; }
# shellcheck source=lib.sh
source gcp/lib.sh
G=(--project "$PROD" --quiet)
DEPLOYER="$GCP_DEPLOYER_SA"
PROD_NUM="$(gcloud projects describe "$PROD" --format='value(projectNumber)')"

say "APIs"
gcloud services enable "${G[@]}" run.googleapis.com secretmanager.googleapis.com sqladmin.googleapis.com \
  cloudscheduler.googleapis.com iam.googleapis.com cloudresourcemanager.googleapis.com

say "Deployer: $DEPLOYER may deploy to $PROD"
for role in roles/run.admin roles/secretmanager.admin roles/iam.serviceAccountAdmin roles/iam.serviceAccountUser roles/cloudsql.viewer; do
  bind gcloud projects add-iam-policy-binding "$PROD" --member "serviceAccount:$DEPLOYER" --role "$role" --condition=None --quiet
done

say "Production Cloud Run may pull released images only ($SMOKE/$RELEASE_REPO)"
gcloud beta services identity create --service run.googleapis.com --project "$PROD" >/dev/null 2>&1 || true
bind gcloud artifacts repositories add-iam-policy-binding "$RELEASE_REPO" --project "$SMOKE" --location "$GCP_REGION" --quiet \
  --member "serviceAccount:service-$PROD_NUM@serverless-robot-prod.iam.gserviceaccount.com" --role roles/artifactregistry.reader

say "Cloud SQL instance $INSTANCE (PostgreSQL 16) — takes several minutes the first time"
if gcloud sql instances describe "$INSTANCE" "${G[@]}" >/dev/null 2>&1; then
  echo "exists"
else
  gcloud sql instances create "$INSTANCE" "${G[@]}" --region "$REGION" \
    --database-version POSTGRES_16 --edition ENTERPRISE --tier db-f1-micro \
    --storage-size 10 --storage-auto-increase \
    --backup-start-time 07:00 --retained-backups-count 14 --enable-point-in-time-recovery \
    --ssl-mode ENCRYPTED_ONLY --deletion-protection
fi

cat <<EOF

Done. In smoke.config.env set (and commit):
PROD_PROJECT="$PROD"
PROD_REGION="$REGION"
PROD_SQL_INSTANCE="$INSTANCE"

Then, per app:  ./gcp/prod-database.sh <app>   (creates its database and the DATABASE_URL secret)
EOF
