#!/usr/bin/env bash
# AI agent checks. Apply ONLY to repos that contain agents (an agent card: a YAML file whose top-level
# `kind:` is AgentCard). Every other app gets reports/ai.json {"applies": false} and nothing else runs.
#
# Fail closed, and the app cannot weaken the checker:
#   - The checker is the agent factory at a commit pinned in smoke.config.env (AI_FACTORY_*), not the
#     app's own copy. Its code, policy, schemas and red-team attack templates come from the pin; only
#     agent content (cards, tools, skills, connectors, models, inventory) comes from the app.
#   - Checks run in a container with no network, against the scripted (fake) model each agent ships.
#     No model endpoint, no keys, synthetic data only.
#   - A card the gate cannot check, a missing suite or a crashed check is a HIGH finding (blocks).
#   - Model files anywhere in the repo are admitted by the PINNED factory's content-based scanner
#     (safetensors/JSON/tokenizers only; pickle, PyTorch, joblib, HDF5, numpy, GGUF refused). Each
#     models/<name>/ whose files are in the repo is packed, verified and given a CycloneDX AIBOM
#     (reports/aibom/), all with the pinned factory and no network. Signing happens later (sign-attest).
#   - Opting out is not possible: `.smoke.yml` `agents: true` only makes "no cards found" an error.
# Findings are classified by scripts/ai_findings.py; policy/gate.env decides what blocks.
source "$(dirname "$0")/lib.sh"
require WORK REPO GH_APPS_TOKEN AI_PYTHON_IMAGE AI_FACTORY_REPO AI_FACTORY_COMMIT AI_FACTORY_DIR
SRC="$WORK/src"; REP="$WORK/reports"; AI="$WORK/ai"
DU="$(docker_user)"
rm -rf "$AI"; mkdir -p "$AI/out" "$REP"
cp "$(dirname "$0")/ai_findings.py" "$AI/ai_findings.py"

if [[ "${AI_CHECKS_ENABLED:-true}" != true ]]; then
  warn "AI_CHECKS_ENABLED is not true: AI agent checks are OFF for every repo"
  jq -n '{applies:false, disabled:true, findings:[]}' > "$REP/ai.json"; exit 0
fi
[[ "$AI_FACTORY_COMMIT" =~ ^[0-9a-f]{40}$ ]] || die "AI_FACTORY_COMMIT must be a full commit id"

py() {   # run the stdlib helper in the pinned image, no network
  docker run --rm --network none --user "$DU" -v "$SRC:/src:ro" -v "$AI:/ai" "$AI_PYTHON_IMAGE" \
    python3 /ai/ai_findings.py "$@"
}

log "AI checks: looking for agent cards"
py plan --src /src --out /ai/plan.json
applies="$(jq -r .applies "$AI/plan.json")"
if [[ "$applies" != true ]]; then
  [[ "$(cfg agents false)" == true ]] && die ".smoke.yml says agents: true, but no agent card was found"
  log "No agent cards: AI checks do not apply to $REPO"
  jq '{applies:false, testCards, findings:[]}' "$AI/plan.json" > "$REP/ai.json"; exit 0
fi
log "Agent cards: $(jq -r '.cards | join(", ")' "$AI/plan.json")"
n_test="$(jq '.testCards | length' "$AI/plan.json")"
(( n_test == 0 )) || log "Not checked (test data paths): $(jq -r '.testCards | join(", ")' "$AI/plan.json")"

# Pinned checker -------------------------------------------------------------------------------------
log "AI checks: fetching the pinned agent factory $AI_FACTORY_REPO@${AI_FACTORY_COMMIT:0:12}"
auth="$(printf 'x-access-token:%s' "$GH_APPS_TOKEN" | base64 -w0)"; mask "$auth"
git init --quiet "$AI/factory"
git -C "$AI/factory" -c http.extraHeader="Authorization: Basic $auth" fetch --quiet --depth 1 \
  "https://github.com/$AI_FACTORY_REPO.git" "$AI_FACTORY_COMMIT"
git -C "$AI/factory" checkout --quiet --detach FETCH_HEAD
[[ "$(git -C "$AI/factory" rev-parse HEAD)" == "$AI_FACTORY_COMMIT" ]] || die "pinned factory commit mismatch"
ENGINE="$AI/factory/$AI_FACTORY_DIR"
[[ -d "$ENGINE/src/agent_factory" && -f "$ENGINE/requirements.txt" ]] || die "pinned factory has no $AI_FACTORY_DIR/src"

log "AI checks: admitting model files with the pinned scanner (no network)"
cp "$ENGINE/src/agent_factory/release/modelscan.py" "$AI/modelscan.py" || die "pinned factory has no model scanner"
py modelscan --src /src --scanner /ai/modelscan.py --out /ai/models.json \
  || warn "model scan failed (recorded as a HIGH finding)"
log "Model-like files: $(jq -r '.files | length' "$AI/models.json" 2>/dev/null || echo '?')"

# Each factory root = the app's tree with the checker's engine swapped in from the pin.
cp -a "$SRC" "$AI/src"; rm -rf "$AI/src/.git"
ENGINE_ITEMS=(src policy schemas redteam templates requirements.txt requirements.in pyproject.toml)
while IFS= read -r root; do
  [[ "$root" != /* && "$root" != *..* ]] || die "bad factory root: $root"
  for e in "${ENGINE_ITEMS[@]}"; do
    rm -rf "${AI:?}/src/$root/$e"
    [[ -e "$ENGINE/$e" ]] && cp -a "$ENGINE/$e" "$AI/src/$root/$e"
  done
done < <(jq -r '.roots[].root' "$AI/plan.json")

log "AI checks: installing the pinned factory's dependencies (hash-checked)"
docker run --rm --user "$DU" -e HOME=/tmp -v "$AI:/ai" "$AI_PYTHON_IMAGE" sh -c \
  'python3 -m venv /ai/venv && /ai/venv/bin/pip install --quiet --disable-pip-version-check --no-cache-dir \
     --require-hashes --no-deps -r /ai/factory/'"$AI_FACTORY_DIR"'/requirements.txt' \
  || die "could not install the pinned factory's dependencies"

cat > "$AI/run.sh" <<'RUN'
#!/bin/sh
# In the container, no network. $1 = factory root (relative), $2 = output dir.
set -u
R="$1"; O="$2"; PY=/ai/venv/bin/python
mkdir -p "$O/agents"; cd "/ai/src/$R" || exit 3
export PYTHONPATH=src HOME=/tmp
$PY -m agent_factory card validate > "$O/card.txt" 2>&1; echo $? > "$O/card.rc"
# inventory exists only in newer factories: skip (recorded) when the PINNED checker lacks it
if $PY -m agent_factory inventory --help > /dev/null 2>&1; then
  $PY -m agent_factory inventory check > "$O/inv.txt" 2>&1; echo $? > "$O/inv.rc"
else : > "$O/inv.skipped"; fi
for card in agents/*/card.yaml; do
  [ -f "$card" ] || continue
  id="$(basename "$(dirname "$card")")"; a="$O/agents/$id"; mkdir -p "$a/rt"
  if [ -f "agents/$id/evals/fake-model.yaml" ]; then
    $PY -m agent_factory eval run "agents/$id" --model-fake "agents/$id/evals/fake-model.yaml" > "$a/eval.txt" 2>&1
    echo $? > "$a/eval.rc"
  else : > "$a/eval.missing"; fi
  if [ -f "agents/$id/redteam/fake-model.yaml" ]; then
    $PY -m agent_factory redteam generate "agents/$id" --out "$a/rt/cases.jsonl" > "$a/rtgen.txt" 2>&1
    echo $? > "$a/rtgen.rc"
    $PY -m agent_factory redteam run "agents/$id" --target fake \
      --model-fake "agents/$id/redteam/fake-model.yaml" --out-dir "$a/rt" > "$a/rtrun.txt" 2>&1
    echo $? > "$a/rtrun.rc"
  else : > "$a/rt.missing"; fi
done
# Models: pack -> verify -> AIBOM, only when the listed files are in the repo (definitions without
# weights are recorded as skipped; the training pipeline packs those where the weights are).
for def in models/*/model.yaml; do
  [ -f "$def" ] || continue
  n="$(basename "$(dirname "$def")")"; m="$O/models/$n"; mkdir -p "$m"
  $PY - "$def" <<'PYEOF'
import pathlib, sys, yaml
p = pathlib.Path(sys.argv[1])
try:
    doc = yaml.safe_load(p.read_text()) or {}
    files = [f.get('path') for f in (doc.get('files') or []) if isinstance(f, dict)]
except Exception:
    sys.exit(0)        # malformed: let `model pack` report it
sys.exit(0 if not files or any((p.parent / f).exists() for f in files if isinstance(f, str)) else 10)
PYEOF
  if [ $? -eq 10 ]; then : > "$m/unbuilt"; continue; fi
  L="/tmp/layout-$n"; rm -rf "$L"
  $PY -m agent_factory model pack "models/$n" --out "$L" > "$m/pack.txt" 2>&1; echo $? > "$m/pack.rc"
  [ "$(cat "$m/pack.rc")" = 0 ] || continue
  tail -n 1 "$m/pack.txt" > "$m/ref"
  $PY -m agent_factory model verify "$L" --ref "$(cat "$m/ref")" > "$m/verify.txt" 2>&1; echo $? > "$m/verify.rc"
  [ "$(cat "$m/verify.rc")" = 0 ] || continue
  $PY -m agent_factory model aibom "$L" --ref "$(cat "$m/ref")" --out "$m/aibom.cdx.json" > "$m/aibom.txt" 2>&1
  echo $? > "$m/aibom.rc"
done
RUN

i=0
while IFS= read -r root; do
  log "AI checks: card, inventory, evaluation and red team for $root (no network)"
  timeout "${AI_CHECKS_TIMEOUT_S:-1200}" docker run --rm --network none --user "$DU" -v "$AI:/ai" \
    "$AI_PYTHON_IMAGE" sh /ai/run.sh "$root" "/ai/out/$i" || warn "AI checks for $root exited non-zero"
  i=$((i + 1))
done < <(jq -r '.roots[].root' "$AI/plan.json")

py report --plan /ai/plan.json --out-dir /ai/out --factory-repo "$AI_FACTORY_REPO" \
  --factory-commit "$AI_FACTORY_COMMIT" --models /ai/models.json --out /ai/ai.json
cp "$AI/ai.json" "$REP/ai.json"
py dojo --ai /ai/ai.json --out /ai/ai-dojo.json && cp "$AI/ai-dojo.json" "$REP/ai-dojo.json" \
  || warn "could not write the DefectDojo copy of the AI findings (tracker only)"
# AIBOMs of the models packed above travel with the gate reports (and are attested later)
for b in "$AI"/out/*/models/*/aibom.cdx.json; do
  [[ -f "$b" ]] || continue
  mkdir -p "$REP/aibom"; cp "$b" "$REP/aibom/$(basename "$(dirname "$b")").cdx.json"
done
log "AI checks: $(jq -r '.agents | length' "$REP/ai.json") agent(s), $(jq '.findings | length' "$REP/ai.json") finding(s)"
