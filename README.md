# smoke-landing

The control plane that decides what code written **outside** the corporate boundary (in `github.com/TestingRino`)
may enter it. Every app follows the same path. App repos need **no changes**, and opting one in takes one command.

```
 TestingRino/<repo>        DevSecOps VM (runner "devsecops-gate")           Google Cloud (testingrino-smoke)                BOUNDARY (GitLab + VM)
 ──────────────────        ─────────────────────────────────────            ────────────────────────────────                ──────────────────────
 push ──poll 30 min──▶ 1 GATE    gitleaks · semgrep · trivy fs                                                              
 or smokectl deploy              build · trivy image · syft SBOM
                                 policy: ALL critical/high block
                                 GitHub issues per blocking finding ◀─▶ app repo (deduplicated, auto-closed)
                                 DefectDojo (tracker, not the gate)
                                 cosign sign + attest (Cloud KMS key) ─▶ smoke-apps registry  @digest
                       2 STAGING (automatic on pass)                      Cloud Run smoke-<app> (public URL)
                                 secrets from Secret Manager at runtime    never in the image
                                 smoke check · ZAP baseline · attest
                       3 RELEASE (a human runs it: smokectl release)
                                 verify sig + gate + staging (fail closed) ─▶ smoke-release registry ──pull (read-only)──▶ verify · re-scan
                                 release attestation: who, why                                                           approve (2nd person)
                                                                                                                         import by digest
                                                                                                                         podman: signed only
```

Handoff notes: [`docs/handoff/defectdojo.md`](docs/handoff/defectdojo.md) · [`docs/handoff/pipeline-release.md`](docs/handoff/pipeline-release.md) ·
boundary team: [`boundary/README.md`](boundary/README.md)

## How each requirement is met

| Requirement | How |
|---|---|
| **Gate on a VM** | All builds and scans run on the VM's self-hosted runner. `policy/gate.env`: **every CRITICAL/HIGH blocks** (vulns fixed or not, SAST ERROR, misconfig, any secret). A scanner that crashes blocks. Exceptions live only in `policy/exceptions/<repo>/`, reviewed by PR, and are time-boxed (`exp:`). App-side ignore files are deleted and `nosemgrep` is off. |
| **AI agent checks (agents only)** | Repos that contain an agent card (`kind: AgentCard`) also get the agent factory's checks: card validation, inventory, evaluation suites and a red team against each agent's scripted model, content-based admission of every model file, and pack, verify and an AIBOM for each model whose files are in the repo. The checker is the factory at a commit pinned in `smoke.config.env`, never the app's own copy, and runs with no network. Other apps are unaffected. See [AI agent checks](#ai-agent-checks-agents-only). |
| **Developers see what to fix** | One GitHub issue per blocking finding in the app repo, deduplicated by fingerprint and closed automatically when fixed. Secrets in **public** repos get one generic issue with no details. |
| **Findings tracked over time** | DefectDojo on the VM: every run's findings per app, with history and triage. It never influences the gate. |
| **Secrets outside the apps** | Google Secret Manager is the single source of truth (`smoke-<app>-<KEY>`, `smoke-shared-<KEY>`). Cloud Run injects them at runtime. Each app has its own runtime identity that can read only its own secrets. The pipeline never reads values. |
| **What was scanned is what runs** | The image is built once and then pushed, signed, attested, deployed and released **by digest**. |
| **Provenance for the boundary** | cosign signatures + attestations (SBOM, SLSA provenance, gate result, staging result, release) with a **Cloud KMS** key. No public transparency log, so repo names stay private. |
| **Human approval** | `release` records who approved and why, in a signed attestation. The **binding** approval is inside the boundary, by someone other than the author. GitHub Free has no required reviewers, so nothing here depends on them. |
| **No long-lived cloud keys** | GitHub OIDC → Workload Identity Federation, limited to `TestingRino/smoke-landing` on `main`. |
| **No new subscriptions** | Pay-per-use only: KMS ≈ $0.06/month, Secret Manager ≈ $0.06/secret/month, DefectDojo backups < $1/month, IAP free. |

## Setting up the DevSecOps VM from scratch

Already done once per project: `./gcp/bootstrap.sh testingrino-smoke us-central1 TestingRino smoke-landing` in
Cloud Shell (Workload Identity, registries, KMS signing key, roles). Re-running it is safe.

You run the steps below one at a time. Each block is a single command; the text after it says what to expect.
Steps A-C run in **Cloud Shell**, D-I **on the VM** (over SSH), J back in Cloud Shell.

**A. Cloud Shell: get the branch**
```bash
cd ~/smoke-landing && git fetch origin devsecops-pipeline && git checkout devsecops-pipeline && git pull
```

**B. Cloud Shell: check the VM exists**
```bash
gcloud compute instances describe smoke-devsecops --zone us-central1-a --project testingrino-smoke --format='value(status,machineType.basename(),disks[0].diskSizeGb)'
```
Expect `RUNNING  e2-standard-4  100`. If it says the VM was not found, create it (Ubuntu 24.04, no service account yet):
```bash
gcloud compute instances create smoke-devsecops --zone us-central1-a --project testingrino-smoke --machine-type e2-standard-4 --image-family ubuntu-2404-lts-amd64 --image-project ubuntu-os-cloud --boot-disk-size 100GB --boot-disk-type pd-balanced --no-service-account --no-scopes
```

**C. Cloud Shell: IAP firewall rule, tunnel role, backup bucket, backup service account.**
Done first, while nothing runs on the VM yet, because `backup-sa` stops and restarts it.
```bash
./gcp/defectdojo.sh firewall
```
Expect a rule `allow-iap-defectdojo` (35.235.240.0/20 → tcp:8088). The final table must not show `tcp:8088` or `all`.
```bash
./gcp/defectdojo.sh role
```
```bash
./gcp/defectdojo.sh bucket
```
Expect uniform access, `public_access_prevention: enforced`, 30-day retention, delete at 90 days.
```bash
./gcp/defectdojo.sh backup-sa
```
Answer `y` when it asks to stop the VM. Expect it to stop, attach `smoke-dojo-backup`, and start again.

**D. Get a GitHub token** (once, in the browser): GitHub → Settings → Developer settings → Fine-grained tokens →
Generate. Resource owner `TestingRino`, **All repositories**, permissions **Contents: read, Metadata: read,
Commit statuses: read & write, Issues: read & write**. Keep it open; you'll paste it twice.

**E. VM: connect, then clone this repo** (the password prompt wants the token from D, not your GitHub password):
```bash
gcloud compute ssh smoke-devsecops --zone us-central1-a --project testingrino-smoke
```
```bash
git clone --branch devsecops-pipeline https://github.com/TestingRino/smoke-landing.git ~/smoke-landing && cd ~/smoke-landing
```
Expect `Cloning into …` and no errors. The username is `TestingRino`; the password is the token.

**F. VM: install Docker, gcloud, cosign and the GitHub runner.** First get a runner registration token
(valid 1 hour): GitHub → TestingRino/smoke-landing → Settings → Actions → Runners → **New self-hosted runner**,
copy the value after `--token` in the "Configure" box. Then:
```bash
sudo RUNNER_TOKEN=<paste-runner-token> CONTROL_REPO=TestingRino/smoke-landing ./vm/bootstrap.sh
```
Takes 5-10 minutes. Expect `Registering runner 'devsecops-gate-1'`, then `VM bootstrap complete`.
On GitHub, the runner shows as **Idle** with the label `devsecops-gate`.

**G. VM: put the GitHub token from D into the runner's credentials file:**
```bash
sudo nano /etc/smoke-landing/runner.env
```
Paste the token after `GH_APPS_TOKEN=`, save (Ctrl+O, Enter) and exit (Ctrl+X). Leave the DefectDojo lines empty:
the next step fills them in.

**H. VM: install DefectDojo** (~10 minutes):
```bash
sudo vm/defectdojo/setup.sh
```
Expect `runner.env: DEFECTDOJO_TOKEN updated`, then 9 lines starting with `PASS` (the metadata-server check is
included because the VM now has a service account) and `All isolation checks passed.` If any line says `FAIL`, stop:
don't give anyone access until it passes. Then store the secrets file in your password manager:
```bash
sudo cat /opt/defectdojo/.env
```

**I. VM: test a backup, add logins, final check:**
```bash
sudo /opt/defectdojo/backup.sh
```
Expect `uploaded to gs://testingrino-smoke-dojo-backups/defectdojo/<timestamp>/`.
```bash
sudo /opt/defectdojo/add-user.sh ltruax@stephensonstellar.org
```
```bash
sudo /opt/defectdojo/add-user.sh smacewan@stephensonstellar.org
```
Each prints a one-time password to give that person privately.
```bash
sudo /opt/defectdojo/status.sh
```
Expect `web UP`, all services `running`, `firewall active`, a `last-backup` timestamp.

**J. Cloud Shell: tunnel access for the team:**
```bash
bin/smokectl grant-dojo ltruax@stephensonstellar.org
```
```bash
bin/smokectl grant-dojo smacewan@stephensonstellar.org
```
Then open the tunnel yourself (`bin/smokectl dojo-tunnel`), browse http://localhost:8088, log in as `admin` with
`DD_ADMIN_PASSWORD` from `/opt/defectdojo/.env`, and change that password (user menu → Change password).

**Afterwards:** add staging secrets (`bin/smokectl secret set <repo> KEY`), and merge `devsecops-pipeline` → `main`
when you're ready. Until the merge, workflows started from the branch **can't** log in to GCP, because the
Workload Identity condition only allows `refs/heads/main`. To test from the branch first, ask for a temporary second
provider limited to `refs/heads/devsecops-pipeline` and remove it afterwards.

## Daily use (`bin/smokectl`)

```bash
smokectl enable my-app                       # opt in: every new default-branch commit is gated + staged
smokectl deploy my-app [ref]                 # run now
smokectl runs my-app                         # history
smokectl status                              # live staging apps + URLs
smokectl secret set my-app STRIPE_KEY        # add/rotate (hidden input). --shared KEY for shared ones
smokectl secret list my-app                  # names only, never values
smokectl release my-app <sha> "why"          # promote a commit that passed staging
smokectl prod-deploy my-app <sha>           # deploy a released commit to production (live data)
smokectl releases [my-app]                   # what's released + the exact boundary reference
smokectl grant-secrets <email>               # can add/rotate secrets, can't read them
smokectl grant-dojo <email>                  # DefectDojo access via IAP (port 8088 only, no SSH)
smokectl teardown my-app
```

**Per-app settings** (optional `.smoke.yml` in the app repo, see `examples/.smoke.yml`): port, health path, memory,
buildpack entrypoint, non-secret env vars, `shared_secrets: [KEY]`, `zap: false`.

**Where results show up**
- The app commit gets the status `smoke-landing/gate`: "Staging live: <url>; ready for release" or
  "Blocked at gate: N blocking findings (see issues)". After a release it also gets `smoke-landing/release`.
- **GitHub issues** (label `smoke-gate`) in the app repo for each blocking finding.
- The run summary has the gate table, findings (secrets redacted), smoke check, ZAP and DefectDojo link.
- Artifacts: `gate-reports` (raw JSON, `findings.json`, `summary.json`, SPDX SBOM), `dast-report`, `release-manifest`.

## Release and the boundary

`smokectl release <repo> <sha> "<justification>"` runs `release.yml`. It fails closed unless this exact digest:
- is signed by the KMS key;
- has a gate attestation for that commit with verdict pass;
- has passed staging within `RELEASE_MAX_STAGING_AGE_DAYS` (14).

It then copies the image with all signatures to `smoke-release` and adds a release attestation recording who,
why and the commit author. The run summary prints the **boundary reference**, e.g.
`us-central1-docker.pkg.dev/testingrino-smoke/smoke-release/my-app@sha256:…`. Send that, plus `TestingRino/my-app`,
to the boundary team. They verify, re-scan, approve (a second person) and import with `boundary/`.

Verify a release yourself in Cloud Shell. Install cosign once (the same version as the VM):
```bash
curl -sSfL -o ~/cosign https://github.com/sigstore/cosign/releases/download/v2.4.1/cosign-linux-amd64 && chmod +x ~/cosign
```
```bash
gcloud auth configure-docker us-central1-docker.pkg.dev --quiet
```
```bash
~/cosign verify --key keys/smoke-landing-signing.pub --insecure-ignore-tlog=true <boundary-reference>
```
Expect `The following checks were performed…` and a JSON line containing the same `sha256:` digest.

## Production (live data)

Staging is public, seeded with test data and torn down after `TTL_DAYS` idle, so it must never hold real data.
An app that people use for real gets a **production** copy in a **separate project** (`PROD_PROJECT`):

```
 commit ─▶ gate ─▶ staging (testingrino-smoke, test data) ─▶ smokectl release ─▶ smokectl prod-deploy ─▶ production (PROD_PROJECT, live data)
```

- **Only released images.** `production.yml` deploys `smoke-release/<app>@sha256:…` by digest and refuses any commit
  without a verified release attestation, so production always runs exactly what passed the gate and staging.
- **Own data, secrets and identity.** Each app has its own database on one Cloud SQL PostgreSQL instance (daily
  backups, 7-day point-in-time recovery, deletion protection), its own secrets `prod-<app>-<KEY>` in `PROD_PROJECT`,
  and its own runtime identity (`pr-…`). Nothing is shared with staging.
- **Production settings only.** Env vars come solely from the `production:` block of the app's `.smoke.yml`, so
  staging settings (demo data, test mail domains) never reach live data:
  ```yaml
  production:
    cloudsql: true          # mount the Cloud SQL socket (DATABASE_URL from gcp/prod-database.sh)
    min_instances: 0
    env:
      DIGEST_TIMEZONE: America/Chicago
  ```
- **Never torn down** by the janitor (it only looks at the smoke project). Rollback = `prod-deploy` an earlier released commit.
- **No DAST** against production: the same digest passed it in staging.

**Set up once** (Cloud Shell, as an owner of both projects). Create the project first (`gcloud projects create <id>`
and link billing), then:
```bash
./gcp/bootstrap-prod.sh <prod-project-id> us-central1
```
Put the three `PROD_*` lines it prints into `smoke.config.env` and commit them.

**Per app:**
```bash
./gcp/prod-database.sh <app>                                    # its database + the DATABASE_URL secret
bin/smokectl prod-secret set <app> KEY                          # any other production secrets
bin/smokectl release <app> <sha> "why"                          # if that commit isn't released yet
bin/smokectl prod-deploy <app> <sha>                            # deploy; the run summary shows the URL
./gcp/cron.sh <prod-project-id> us-central1 <app>-cron https://<prod-url>/<cron-path> prod-<app>-CRON_TOKEN
```
`cron.sh` creates a Cloud Scheduler job for apps that need background work while scaled to zero (it works for
staging too, and does not depend on GitHub Actions minutes). `bin/smokectl prod-status` lists what is live.

Cost: Cloud SQL `db-f1-micro` with 10 GB ≈ $10-12/month for all prod apps together; Cloud Run, Secret Manager and
Scheduler cost pennies at this scale.

## DefectDojo (findings tracker)

**What it's for:** seeing and following up every finding across all repos over time: what's new, what got fixed,
and triage notes. **It is not the gate.** Marking something *false positive* or *risk accepted* there does **not**
unblock anything; that still needs an exception file via PR. `scripts/defectdojo-acceptances.sh` lists DefectDojo
triage that has no matching exception file. If DefectDojo is down, gate runs only show a warning.

Each repo is a product under product type `smoke-landing`, with engagement `smoke-gate` and one test per tool:
`gitleaks`, `semgrep`, `trivy-fs`, `trivy-image`, `zap-staging`. Each run re-imports into those tests, so fixed findings close.

**Team access from Windows** (after `smokectl grant-dojo you@…` and a login from `add-user.sh`):
1. Install the Google Cloud SDK and open **Google Cloud SDK Shell**. Run `gcloud auth login` once.
2. Each time:
   ```bash
   gcloud compute start-iap-tunnel smoke-devsecops 8088 --local-host-port=localhost:8088 --zone us-central1-a --project testingrino-smoke
   ```
3. Leave it open and browse **http://localhost:8088**. Don't use Cloud Shell Web Preview: it breaks web apps.

IAP access is limited to port 8088 by an IAM condition. It allows no SSH and no VM admin. DefectDojo 3.x open source has no
read-only role (that moved to the paid Pro plugin): authorized users can view and triage, but can't delete or configure.

**Operations** (on the VM): `sudo /opt/defectdojo/status.sh` (or `smokectl dojo-status`) ·
`sudo /opt/defectdojo/verify-isolation.sh` · upgrade: bump `DEFECTDOJO_VERSION` via PR, `git pull`, then
`sudo vm/defectdojo/upgrade.sh` (backs up first).

**Backups:** nightly at 02:37 UTC (`dojo-backup.timer`): `pg_dump` + media into `/var/backups/defectdojo/<ts>/`
(last 7 kept), uploaded to `gs://testingrino-smoke-dojo-backups/defectdojo/<ts>/`. The VM can only *create* objects
there, never read, overwrite or delete them. The bucket keeps everything 30 days (retention policy) and deletes after 90.

**Restore:** test any backup in a throwaway instance (the live one is untouched), then remove it:
```bash
sudo /opt/defectdojo/restore.sh --scratch /var/backups/defectdojo/<timestamp>
```
```bash
sudo /opt/defectdojo/restore.sh --cleanup
```
For an older backup from the bucket, copy it down in Cloud Shell and then onto the VM:
```bash
gcloud storage cp -r gs://testingrino-smoke-dojo-backups/defectdojo/<timestamp> .
```
```bash
gcloud compute scp --recurse <timestamp> smoke-devsecops:~ --zone us-central1-a
```
Replace live data only deliberately: `sudo /opt/defectdojo/restore.sh --in-place <dir>` (asks for confirmation, backs up first).

## AI agent checks (agents only)

`scripts/scan-ai.sh` runs after the source scans. It applies **only** when the repo contains an agent card
(a YAML file whose top-level `kind:` is `AgentCard`); for every other app it writes `{"applies": false}` and
stops. An app cannot opt out: `.smoke.yml` `agents: true` only makes "no card found" an error.

| Step | What it does |
|---|---|
| Find agents | Every card must sit at `<factory root>/agents/<id>/card.yaml`. A card elsewhere blocks (the gate can't check it). Cards under `tests/` or `fixtures/` paths are test data: listed, not checked. |
| Pinned checker | Fetches `AI_FACTORY_REPO` at `AI_FACTORY_COMMIT`. Its code, policy, schemas and red-team templates replace the app's copies; only agent content (cards, tools, skills, connectors, models, inventory) comes from the app. Dependencies install hash-checked. |
| Run (no network) | Per factory root: `card validate`, `inventory check` (when the pinned factory has it); per agent: `eval run` and `redteam generate` + `run` against the agent's scripted model (`evals/fake-model.yaml`, `redteam/fake-model.yaml`). No endpoint, no keys, synthetic data. |
| Model files | Every file that looks like a model, by name or by **content** (a pickle renamed `.txt` is still a pickle), is admitted by the pinned factory's scanner: safetensors, JSON configs and tokenizer files only. Pickle, PyTorch `.bin`/`.pt`, joblib, Keras `.h5`, numpy, GGUF and configs with `auto_map` (remote code) are refused. Nothing is unpickled or loaded. |
| Models | Each `models/<name>/model.yaml` whose listed files are in the repo: `model pack` → `model verify` → `model aibom` (CycloneDX 1.6 ML-BOM, in the gate reports under `aibom/`). A definition whose weights live elsewhere is recorded as skipped; it is packed where the weights are. Signing stays with sign-attest. |
| Classify | `scripts/ai_findings.py` → `reports/ai.json`, then `normalize.sh` adds them as `kind: ai`. The same findings go to DefectDojo (`ai-agent-checks` test, Generic Findings Import), tracker only. |

| Severity | Findings | Gate (`policy/gate.env`) |
|---|---|---|
| HIGH | invalid card (other than approvals), unregistered agent, missing or broken eval/red-team suite, a red-team case that errors, a check that crashed or did not run, a card outside the layout, a model file the pinned scanner refuses (or a scan that did not complete), a model that does not pack, verify or produce a valid AIBOM | `MAX_AI_HIGH=0`: blocks |
| MEDIUM | evaluation or red-team failures against the **scripted** model | `MAX_AI_MEDIUM=-1`: reported, not blocking (not release evidence; the real evaluation and red team run inside the boundary) |
| LOW | cards waiting for human approvals | informational: people decide approvals, never the gate |

The gate attestation's summary records `ai.applies`, the agents checked and the checker commit.
Exceptions: `policy/exceptions/<repo>/ai-ignore`, one `<fp> exp:YYYY-MM-DD  # why` per line (the `fp` is in the
gate issue). Lines without `exp:`, or past it, waive nothing.

**Bumping the checker.** When agent repos adopt a newer card schema, cards the pinned factory does not
understand fail as invalid (fail closed). Review the factory diff, then bump `AI_FACTORY_COMMIT` by PR.
The weekly `ai-factory-pin` workflow (`scripts/ai-pin-bump.sh`) opens that PR when the factory's default branch
has moved ahead: it changes only `AI_FACTORY_COMMIT`, links the diff and lists the checker files that changed.
It never merges; a person reviews and merges.
Set `AI_CHECKS_ENABLED=false` in `policy/gate.env` only by reviewed PR; it turns the checks off for every repo.

## Tuning the gate

Edit `policy/gate.env` via PR. Defaults: **every CRITICAL and HIGH blocks** (vulns fixed or not, SAST ERROR,
misconfig HIGH+, any secret). Semgrep WARNING (medium) is reported, filed in DefectDojo, and doesn't block.
High-risk ZAP alerts revoke public access and stop the release. An unfixed CVE needs a time-boxed exception in
`policy/exceptions/<repo>/trivyignore`, e.g. `CVE-2024-12345 exp:2027-01-31   # no upstream fix; not reachable`.
See `policy/exceptions/README.md`.

## Security notes and known limits

- **Builds run app code on the VM.** Isolation is Docker only, and the runner user is in the `docker` group (root-equivalent).
  `dojo-firewall.service` stops containers from reaching DefectDojo and the metadata server (the VM's service-account
  token). `verify-isolation.sh` proves it, including `docker build` steps. Keep the VM single-purpose.
- The PAT can read every repo under the account. For an org, swap it for a GitHub App with the same permissions.
- Staging apps are **public**: use test data and test-tier API keys with spend caps.
- gitleaks still honours inline `gitleaks:allow` comments. Reviewers should look for them.
- Pinned scanner and DefectDojo versions need deliberate, periodic bumps.

## Layout

```
.github/workflows/deploy.yml     gate -> staging -> status        release.yml  human promotion -> smoke-release
.github/workflows/poll.yml       every 30 min: new commits         teardown.yml manual teardown + TTL janitor
scripts/                         pipeline steps (lib.sh = shared helpers); defectdojo-*.sh = tracker import/report
policy/gate.env                  thresholds                        policy/exceptions/  per-repo, time-boxed waivers
scripts/scan-ai.sh               AI agent checks (agents only)     scripts/ai_findings.py  their findings; tests/ unit tests
scripts/ai-pin-bump.sh           weekly AI checker pin-bump PR     .github/workflows/ai-factory-pin.yml
smoke.config.env                 non-secret config                 bin/smokectl        operator CLI
keys/                            signing PUBLIC key (pinned by the boundary)
gcp/bootstrap.sh                 project, registries, WIF, KMS key, roles    gcp/defectdojo.sh  IAP rule, backup bucket/SA
vm/bootstrap.sh                  VM tools + runner                  vm/defectdojo/      DefectDojo install/ops
boundary/                        kit for the corporate GitLab team (verify, re-scan, approve, import, podman policy)
```
