#!/usr/bin/env bash
# Deploy a RELEASED image to production (PROD_PROJECT): the live-data copy of an app.
# Fails CLOSED: only an image that `smokectl release` promoted reaches production, by digest.
#
#   In:  REPO, COMMIT (full or short SHA), GITHUB_ACTOR
#   1. resolve the commit and the release image <smoke-release>/<slug>:<sha12>; verify its signature
#      and a release attestation for this digest and commit (which in turn required gate + staging passes)
#   2. read .smoke.yml at that commit; production uses ONLY its `production:` block for env vars,
#      so staging-only settings (demo data, test domains) never reach live data
#   3. wire production secrets (prod-<app>-<KEY> in PROD_PROJECT) to the app's production identity
#   4. deploy to Cloud Run <slug> in PROD_PROJECT (+ the Cloud SQL socket when `production.cloudsql: true`)
#   5. smoke check; commit status smoke-landing/production
#
# There is no DAST here: the same digest passed it in staging. Rollback = deploy an earlier released commit.
source "$(dirname "$0")/lib.sh"
require REPO COMMIT OWNER RELEASE_REPO ATTEST_RELEASE_TYPE
validate_repo "$REPO"
fail() { echo "- ⛔ **Production deploy refused:** $*" | summary; die "production deploy refused: $*"; }
[[ -n "${PROD_PROJECT:-}" ]] || fail "PROD_PROJECT is empty in smoke.config.env: set production up first (gcp/bootstrap-prod.sh)"
require PROD_REGION
[[ "$COMMIT" =~ ^[0-9a-f]{7,40}$ ]] || fail "commit must be a hex SHA (7-40 chars), got '$COMMIT'"

# 1. resolve + verify -------------------------------------------------------------------------------------
sha="$(gh_apps api "repos/$OWNER/$REPO/commits/$COMMIT" --jq .sha)" || fail "commit $COMMIT not found in $OWNER/$REPO"
[[ "$sha" =~ ^[0-9a-f]{40}$ ]] || fail "could not resolve $COMMIT"
release="$(release_remote "$REPO")"
[[ -z "${AR_HOST:-}" ]] && gcloud auth configure-docker "$(ar_host)" --quiet >/dev/null 2>&1
digest="$(signed_digest "$release:${sha:0:12}")"
[[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]] || fail "no signed RELEASED image $release:${sha:0:12}: release it first (smokectl release $REPO ${sha:0:12} \"why\")"
ref="$release@$digest"
rel="$(read_attestations "$ref" "$ATTEST_RELEASE_TYPE" | jq -c --arg d "$digest" --arg c "$sha" \
       '[.[] | select(.digest == $d and .commit == $c)] | sort_by(.approvedAt) | last // empty')"
[[ -n "$rel" ]] || fail "no verified release attestation for commit ${sha:0:12} on $ref"
log "verified release of ${sha:0:12} by $(jq -r .approvedBy <<< "$rel") at $(jq -r .approvedAt <<< "$rel")"

# 2. production config from .smoke.yml at that commit -------------------------------------------------------
raw="$(gh_apps api "repos/$OWNER/$REPO/contents/.smoke.yml?ref=$sha" --jq .content 2>/dev/null | base64 -d 2>/dev/null || true)"
full='{}'
if [[ -n "$raw" ]]; then
  full="$(yq -o=json '.' <<< "$raw" | jq -c 'if type == "object" then . else {} end')" || fail ".smoke.yml is not valid YAML"
fi
APP_CONFIG="$(jq -c '(.production // {}) as $p
  | {port: .port, health_path: ($p.health_path // .health_path), memory: ($p.memory // .memory), cpu: ($p.cpu // .cpu),
     max_instances: ($p.max_instances // .max_instances), min_instances: ($p.min_instances // 0),
     env: ($p.env // {}), shared_secrets: ($p.shared_secrets // []), cloudsql: ($p.cloudsql // false)}
  | with_entries(select(.value != null))' <<< "$full")"
export APP_CONFIG
log "production config: $APP_CONFIG"

port="$(cfg port 8080)";       [[ "$port" =~ ^[0-9]{2,5}$ ]]          || fail "bad port: $port"
memory="$(cfg memory 512Mi)";  [[ "$memory" =~ ^[0-9]+(Mi|Gi)$ ]]     || fail "bad memory: $memory"
cpu="$(cfg cpu 1)";            [[ "$cpu" =~ ^([0-9]+(\.[0-9]+)?|[0-9]+m)$ ]] || fail "bad cpu: $cpu"
maxi="$(cfg max_instances 1)"; [[ "$maxi" =~ ^[0-9]+$ ]]              || fail "bad max_instances: $maxi"
mini="$(cfg min_instances 0)"; [[ "$mini" =~ ^[0-9]+$ ]]              || fail "bad min_instances: $mini"
(( maxi <= MAX_INSTANCES_CAP )) || { warn "max_instances capped at $MAX_INSTANCES_CAP"; maxi=$MAX_INSTANCES_CAP; }
(( mini <= maxi )) || fail "min_instances ($mini) is above max_instances ($maxi)"

# 3. secrets (values are never read) -------------------------------------------------------------------------
SECRETS_SPEC="${RUNNER_TEMP:-/tmp}/prod-secrets.spec"
SECRET_SCOPE=prod SECRETS_SPEC="$SECRETS_SPEC" "$(dirname "$0")/sync-secrets.sh"

# 4. deploy --------------------------------------------------------------------------------------------------
svc="$(prod_svc_name "$REPO")"; sa="$(prod_sa_email "$REPO")"
envfile="$(mktemp)"; trap 'rm -f "$envfile"' EXIT
jq --arg sha "$sha" '(.env // {}) | to_entries
    | map(select(.key|test("^[A-Za-z_][A-Za-z0-9_]*$")) | select(.key != "PORT") | .value |= tostring)
    | from_entries + {SMOKE_COMMIT: $sha, SMOKE_ENVIRONMENT: "production"}' <<< "$APP_CONFIG" > "$envfile"
args=(run deploy "$svc" --project "$PROD_PROJECT" --region "$PROD_REGION" --quiet
  --image "$ref" --service-account "$sa" --port "$port" --memory "$memory" --cpu "$cpu"
  --min-instances "$mini" --max-instances "$maxi"
  --allow-unauthenticated --ingress all
  --env-vars-file "$envfile"
  --labels "managed-by=smoke-landing-prod,smoke-app=$(label_val "$REPO"),commit=${sha:0:12},deployed-at=$(date +%s)")
if [[ "$(cfg cloudsql false)" == true ]]; then
  require PROD_SQL_INSTANCE
  args+=(--add-cloudsql-instances "$PROD_PROJECT:$PROD_REGION:$PROD_SQL_INSTANCE")
fi
if [[ -s "$SECRETS_SPEC" && -n "$(cat "$SECRETS_SPEC")" ]]; then args+=(--set-secrets "$(cat "$SECRETS_SPEC")"); else args+=(--clear-secrets); fi
log "deploying $svc to $PROD_PROJECT"
gcloud "${args[@]}"
url="$(gcloud run services describe "$svc" --project "$PROD_PROJECT" --region "$PROD_REGION" --format='value(status.url)')"
export APP_URL="$url"

# 5. smoke check + report ------------------------------------------------------------------------------------
"$(dirname "$0")/smoke-check.sh"
SHA="$sha" STATUS_CONTEXT="smoke-landing/production" set_status "$sha" success "Production live: $url" "$url"
{
  echo "## 🚀 Production: \`$OWNER/$REPO\` @ \`${sha:0:12}\`"
  echo
  echo "| | |"; echo "|---|---|"
  echo "| URL | $url |"
  echo "| Image | \`$ref\` |"
  why="$(jq -r .justification <<< "$rel")"
  echo "| Released by | \`$(jq -r .approvedBy <<< "$rel")\`: ${why//|/\\|} |"
  echo "| Deployed by | \`${GITHUB_ACTOR:-$(id -un)}\` |"
  echo
  echo "Rollback: \`smokectl prod-deploy $REPO <earlier released sha>\` (\`smokectl releases $REPO\` lists them)."
} | summary
out url "$url"
log "production live at $url"
