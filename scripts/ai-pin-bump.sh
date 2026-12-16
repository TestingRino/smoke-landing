#!/usr/bin/env bash
# Propose (never merge) a bump of the pinned AI checker: when AI_FACTORY_REPO's default branch has moved
# past AI_FACTORY_COMMIT, open one PR here that changes only AI_FACTORY_COMMIT in smoke.config.env.
# A person reviews the factory diff (linked in the PR) and merges; until then the old pin keeps running.
#   - Idempotent: an open PR for the same target commit is left alone; older bump PRs stay open for a
#     person to close (this script never closes, merges or approves anything).
#   - Reads the factory with GH_APPS_TOKEN; writes the branch and PR here with GITHUB_TOKEN.
source "$(dirname "$0")/lib.sh"
require GH_APPS_TOKEN GITHUB_TOKEN GITHUB_REPOSITORY AI_FACTORY_REPO AI_FACTORY_COMMIT AI_FACTORY_DIR

cur="$AI_FACTORY_COMMIT"
[[ "$cur" =~ ^[0-9a-f]{40}$ ]] || die "AI_FACTORY_COMMIT must be a full commit id"
branch="$(gh_apps api "repos/$AI_FACTORY_REPO" --jq .default_branch)" || die "cannot read $AI_FACTORY_REPO"
new="$(gh_apps api "repos/$AI_FACTORY_REPO/commits/$branch" --jq .sha)" || die "cannot read $AI_FACTORY_REPO@$branch"
[[ "$new" =~ ^[0-9a-f]{40}$ ]] || die "unexpected commit id from $AI_FACTORY_REPO: '$new'"
if [[ "$new" == "$cur" ]]; then log "AI checker pin is current ($AI_FACTORY_REPO@${cur:0:12})"; exit 0; fi

# Only a fast-forward is proposed: a pin that is not an ancestor of the default branch needs a person.
cmp="$(gh_apps api "repos/$AI_FACTORY_REPO/compare/$cur...$new")" || die "cannot compare $cur...$new"
status="$(jq -r .status <<< "$cmp")"
[[ "$status" == ahead ]] || die "$AI_FACTORY_REPO@$branch is '$status' of the pin (not ahead): bump it by hand"
ahead="$(jq -r .ahead_by <<< "$cmp")"
# What changed in the checker itself (the engine the gate swaps in), versus agent content only
engine_re="^$AI_FACTORY_DIR/(src|policy|schemas|redteam|templates)/|^$AI_FACTORY_DIR/(requirements\\.txt|requirements\\.in|pyproject\\.toml)$"
engine_files="$(jq -r --arg re "$engine_re" '[.files[]?.filename | select(test($re))] | .[]' <<< "$cmp" | head -50)"
n_engine="$(grep -c . <<< "$engine_files" || true)"

head_branch="ai-factory-pin/${new:0:12}"
open="$(GH_TOKEN="$GITHUB_TOKEN" gh api "repos/$GITHUB_REPOSITORY/pulls?state=open&head=${GITHUB_REPOSITORY%%/*}:$head_branch" --jq length)"
if (( open > 0 )); then log "bump PR for ${new:0:12} is already open"; exit 0; fi

base="$(GH_TOKEN="$GITHUB_TOKEN" gh api "repos/$GITHUB_REPOSITORY" --jq .default_branch)" || die "cannot read $GITHUB_REPOSITORY"
git config user.name "smoke-landing bot"; git config user.email "smoke-landing-bot@users.noreply.github.com"
git checkout -q -B "$head_branch" "origin/$base"
sed -i -E "s/^AI_FACTORY_COMMIT=\"[0-9a-f]{40}\"/AI_FACTORY_COMMIT=\"$new\"/" smoke.config.env
git diff --quiet -- smoke.config.env && die "smoke.config.env was not changed (AI_FACTORY_COMMIT line not found)"
[[ "$(git diff --numstat | wc -l)" == 1 ]] || die "unexpected changes besides smoke.config.env"
git commit -q -m "Bump the AI checker pin to $AI_FACTORY_REPO@${new:0:12}" -- smoke.config.env
git push -q origin "HEAD:refs/heads/$head_branch"   # a new branch; never force

body="$(cat <<MD
Proposed bump of the pinned AI agent checker (\`AI_FACTORY_COMMIT\`), opened by the scheduled \`ai-factory-pin\` workflow.

- From: \`$cur\`
- To: \`$new\` ($AI_FACTORY_REPO \`$branch\`, $ahead commit(s) ahead)
- Diff to review: https://github.com/$AI_FACTORY_REPO/compare/$cur...$new
- Checker files changed ($n_engine; code, policy, schemas, red-team templates, dependencies):
$(if [[ -n "$engine_files" ]]; then sed 's/^/  - `/; s/$/`/' <<< "$engine_files"; else echo "  - none (agent content only)"; fi)

Before merging, a person:
1. Reads the checker diff above (the gate trusts this code to judge every agent repo).
2. Runs the gate on an agent repo with the new pin (deploy.yml, workflow_dispatch) and compares the AI findings.
3. Merges. Nothing is merged, approved or closed automatically; older bump PRs are left for a person to close.

Note: PRs opened with the workflow token do not trigger other workflows.
MD
)"
GH_TOKEN="$GITHUB_TOKEN" gh api "repos/$GITHUB_REPOSITORY/pulls" -f title="Bump AI checker pin to ${new:0:12}" \
  -f head="$head_branch" -f base="$base" \
  -f body="$body" --jq .html_url | summary
