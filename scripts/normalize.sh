#!/usr/bin/env bash
# Merge all scanner reports into one list: reports/findings.json
#   [{fp, kind, severity, rule, title, location, detail}]
# fp is stable across runs (no commit SHAs or line-shift-sensitive data where avoidable), so issues
# and DefectDojo can deduplicate. A missing report BLOCKS: a scanner that crashed is not a pass.
source "$(dirname "$0")/lib.sh"
require WORK
REP="$WORK/reports"
for f in gitleaks.json semgrep.json trivy-fs.json trivy-image.json ai.json; do
  [[ -s "$REP/$f" ]] || die "missing scanner report $f: blocking"
done

jq -n \
  --slurpfile gl "$REP/gitleaks.json" \
  --slurpfile sg "$REP/semgrep.json" \
  --slurpfile tf "$REP/trivy-fs.json" \
  --slurpfile ti "$REP/trivy-image.json" \
  --slurpfile ai "$REP/ai.json" '
  def sev_sg: if . == "ERROR" then "HIGH" elif . == "WARNING" then "MEDIUM" else "LOW" end;
  # Key anchor for a semgrep result: the matched code (stable when lines shift) when semgrep reports it;
  # newer semgrep versions redact it to "requires login" (or omit it): fall back to the line number.
  def sg_anchor: (.extra.lines // "" | gsub("\\s+";" ") | .[0:200]) as $l
    | if ($l == "" or ($l | test("^ *requires login *$"))) then "line:\(.start.line)" else $l end;
  [
    ($gl[0][]? | {kind:"secret", severity:"CRITICAL", rule:.RuleID,
        title:"Secret in git history: \(.RuleID)", location:"\(.File):\(.StartLine)",
        detail:"Commit \(.Commit[0:12]). Rotate the credential, then remove it from history. gitleaks fingerprint: \(.Fingerprint)",
        key:"secret|\(.RuleID)|\(.File)|\(.StartLine)"}),
    ($tf[0].Results[]? | .Target as $t | .Secrets[]? | {kind:"secret", severity:"CRITICAL", rule:.RuleID,
        title:"Secret in source tree: \(.RuleID)", location:"\($t):\(.StartLine)",
        detail:"Rotate the credential and move it to Secret Manager.", key:"secret|\(.RuleID)|\($t)|\(.StartLine)"}),
    ($ti[0].Results[]? | .Target as $t | .Secrets[]? | {kind:"secret", severity:"CRITICAL", rule:.RuleID,
        title:"Secret baked into container image: \(.RuleID)", location:$t,
        detail:"The image must never contain credentials: they are injected at runtime from Secret Manager.",
        key:"image-secret|\(.RuleID)|\($t)"}),
    ($sg[0].results[]? | {kind:"sast", severity:(.extra.severity|sev_sg), rule:.check_id,
        title:"\(.check_id | split(".") | last)", location:"\(.path | sub("^/src/";"")):\(.start.line)",
        detail:(.extra.message // "" | .[0:600]), key:"sast|\(.check_id)|\(.path)|\(sg_anchor)"}),
    ($ti[0].Results[]? | .Target as $t | .Vulnerabilities[]? | {kind:"vuln", severity:.Severity, rule:.VulnerabilityID,
        title:"\(.VulnerabilityID) in \(.PkgName) \(.InstalledVersion)", location:$t,
        fixed:(.FixedVersion // ""),
        detail:"\(.Title // "")\nInstalled: \(.InstalledVersion)  Fixed in: \(.FixedVersion // "no fix yet")\n\(.PrimaryURL // "")",
        key:"vuln|\(.VulnerabilityID)|\(.PkgName)"}),
    ($tf[0].Results[]? | .Target as $t | .Misconfigurations[]? | {kind:"misconfig", severity:.Severity, rule:.ID,
        title:"\(.ID): \(.Title)", location:$t, detail:"\(.Message // "")\n\(.Resolution // "")",
        key:"misconfig|\(.ID)|\($t)"}),
    ($ai[0].findings[]? | {kind:"ai", severity, rule, title:"AI agent: \(.title)", location, detail,
        key:"ai|\(.rule)|\(.location)|\(.anchor)"})
  ] | unique_by(.key)' > "$REP/findings.raw.json"

# Replace the readable key with a short hash (keys may contain paths; hash keeps issue markers tidy)
jq -c '.[]' "$REP/findings.raw.json" | while IFS= read -r f; do
  h="$(jq -r .key <<< "$f" | sha256sum | cut -c1-16)"
  jq -c --arg h "$h" '. + {fp:$h} | del(.key)' <<< "$f"
done | jq -s '.' > "$REP/findings.json"
rm -f "$REP/findings.raw.json"

# AI exceptions: policy/exceptions/<repo>/ai-ignore, one "<fp> exp:YYYY-MM-DD  # why" per line (the fp is in
# the gate issue). Time-boxed only: a line without exp:, or past it, waives nothing.
AI_EXC="$SMOKE_ROOT/policy/exceptions/${REPO:-}/ai-ignore"
if [[ -n "${REPO:-}" && -f "$AI_EXC" ]]; then
  today="$(date -u +%F)"; waive=()
  while IFS= read -r line; do
    line="${line%%#*}"; read -r fp exp _ <<< "$line" || true
    [[ -z "${fp:-}" ]] && continue
    if [[ ! "$fp" =~ ^[0-9a-f]{16}$ || ! "${exp:-}" =~ ^exp:([0-9]{4}-[0-9]{2}-[0-9]{2})$ ]]; then
      warn "ai-ignore: ignoring malformed line (need '<fp> exp:YYYY-MM-DD'): $fp ${exp:-}"; continue
    fi
    if [[ "${BASH_REMATCH[1]}" < "$today" ]]; then warn "ai-ignore: exception for $fp expired ${BASH_REMATCH[1]}"; continue; fi
    waive+=("$fp")
  done < "$AI_EXC"
  if (( ${#waive[@]} )); then
    jq --argjson w "$(printf '%s\n' "${waive[@]}" | jq -R . | jq -s .)" \
      'map(select(.kind != "ai" or ((.fp as $f | $w | index($f)) | not)))' "$REP/findings.json" > "$REP/findings.tmp" \
      && mv "$REP/findings.tmp" "$REP/findings.json"
    log "ai-ignore: ${#waive[@]} AI finding exception(s) in effect"
  fi
fi
log "$(jq length "$REP/findings.json") normalized findings"
