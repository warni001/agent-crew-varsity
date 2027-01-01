# GitHub App setup — owner steps

The varsity crew's GitHub identity is a GitHub App, not a static
token. Receiver and task mint short-lived installation tokens in
code from three things: the App ID, the installation ID, and the
App private key (PEM). This doc is the exact owner path from
"no App" to "ready to run `infra/deploy.sh`". Creating and
installing the App requires the account owner in a browser;
everything after that is `deploy.sh`.

Do not paste the PEM into chat, a commit, an issue, or an env
var. It goes from GitHub's download straight into Key Vault via
`deploy.sh`, which uploads it with `--file` and `-o none` and
never prints it.

Multi-repo: the App must be installed on every allowlisted repo (`VARSITY_REPO_CONFIGS`), each repo needs its own issues webhook to the receiver (`deploy.sh` registers all allowlisted repos), branch protection in the same shape, and an approver who is not the PR author (branch protection requires one approving review; crew PRs are App-authored, so the repo owner can approve directly — muse-code-agent as collaborator is our arrangement, optional). Onboarded Dec 24, 2026: `warni001/agent-crew-varsity`, `warni001/crowsglass`.

## 1. Create the App

Go to <https://github.com/settings/apps/new> while signed in as
**warni001** and fill in exactly:

| Field | Value |
|---|---|
| GitHub App name | `agent-crew-varsity` |
| Homepage URL | `https://github.com/warni001/agent-crew-varsity` |
| Description | optional; e.g. `Autonomous coding crew (varsity)` |
| Callback URL | leave blank |
| Setup URL | leave blank |
| Webhook → Active | **uncheck it** |
| Webhook URL / Secret | leave blank |

The App's own webhook stays off on purpose: `deploy.sh`
registers a separate **repo** webhook (issues events only)
pointing at the receiver. Two webhook paths would double-deliver.

Repository permissions — set exactly these, everything else
**No access**:

| Permission | Access | Why |
|---|---|---|
| Contents | Read and write | branches, commits, pushes |
| Pull requests | Read and write | draft/ready PRs, reviews, auto-merge, direct merge |
| Issues | Read and write | admission labels, comments, settlement |
| Actions | Read and write | `repository_dispatch` wake-up for Container Apps image reconciliation |
| Metadata | Read-only | mandatory for every App; collaborator-permission reads (approval verification, issue #10) |

No organization permissions. No account permissions. If this App is
already installed, approve the pending Actions: write permission update
on the installation before relying on dispatch.

The `container-app-reconcile` `repository_dispatch` carries only its
event type: it is a reconciliation wake-up, not trusted image-SHA or
liveness state. Its workflow must derive pending image identity and
active work from Table/Azure state. Dispatch uses the existing
short-lived installation token; no PAT or static token is used.

**Workflows stays No access** — deliberate, same as the
agent-crew App. Actions write is only for dispatch and does not let
the crew push changes to `.github/workflows/*` through the App token;
workflow edits are owner hand work. Do not grant it to make a failing
push pass.

"Where can this GitHub App be installed?" →
**Only on this account**. Then **Create GitHub App**.

App names are globally unique. If `agent-crew-varsity` is
taken, stop and say so — do not invent a variant name, because
the name is the crew's public attribution on every PR it opens.

## 2. Record the App ID

On the App's settings page (Settings → Developer settings →
GitHub Apps → `agent-crew-varsity`), the **App ID** is shown
near the top. It is a number, not a secret. You will export it
as `VARSITY_GITHUB_APP_ID` in step 5 (for this repo's existing
App, `infra/main.bicepparam` already defaults it, so the export
is only needed for a different App).

## 3. Generate and download the private key

Same settings page, **Private keys** section →
**Generate a private key**. GitHub downloads a `.pem` file
(named like `agent-crew-varsity.<date>.private-key.pem`). This
is the only copy GitHub will ever give you.

Move it somewhere private and lock it down:

```bash
mkdir -p "$HOME/.config/agent-crew-varsity"
mv "$HOME/Downloads/"agent-crew-varsity.*.private-key.pem \
  "$HOME/.config/agent-crew-varsity/github-app-private-key.pem"
chmod 600 "$HOME/.config/agent-crew-varsity/github-app-private-key.pem"
```

Adjust the source name if the download landed elsewhere. Never
commit this file; `.gitignore`/`.dockerignore` exclude `*.pem`
and `*.key`, but the rule is yours, not the tooling's.

## 4. Install the App on the repo

App settings page → **Install App** (left sidebar) →
**Install** next to `warni001`. Choose
**Only select repositories**, select
**`warni001/agent-crew-varsity`** and nothing else, then
**Install**.

After installing, the browser lands on the installation
settings page. The **installation ID** is the number in that
URL:

```text
https://github.com/settings/installations/<installation-id>
```

It is a number, not a secret. You will export it as
`VARSITY_GITHUB_INSTALLATION_ID` in step 5 (likewise already
defaulted in `infra/main.bicepparam` for this repo's existing
installation). (If you lose it:
Settings → Applications → Installed GitHub Apps →
`agent-crew-varsity` → Configure; the ID is in that URL too.)

## 5. Export the values and run deploy.sh

Prerequisites before this step: the code is merged to `main`,
the images workflow has published GHCR images for that main
SHA, and both GHCR packages (`agent-crew-varsity`,
`agent-crew-varsity-sandbox`) are set to **public** (package →
Package settings → Change visibility). No registry credentials
are wired in bicep, by design, so a private package means the
apps cannot pull their image. Values may be exported in the
shell or put in a repo-root `.env` (allowlisted non-secret keys
only; `deploy.sh` parses it, never sources it, shell env wins,
and a secret-looking key fails loud).

From your checkout of `warni001/agent-crew-varsity`, with
`az login` done and the intended subscription selected:

```bash
export VARSITY_GITHUB_APP_ID='<app-id-from-step-2>'
export VARSITY_GITHUB_INSTALLATION_ID='<installation-id-from-step-4>'
export VARSITY_GITHUB_APP_PEM_FILE="$HOME/.config/agent-crew-varsity/github-app-private-key.pem"
./infra/deploy.sh
```

Images need no exports: `deploy.sh` auto-populates both
`VARSITY_IMAGE` and `VARSITY_SANDBOX_IMAGE` digest-pinned
(`<image>:<head-sha>@sha256:<digest>`), failing loud if it
cannot. It selects the latest main images.yml run whose
publish job succeeded (not the latest successful run: a
bootstrap run whose deploy job fails at azure/login concludes
failure but its images are published and current, Dec 15), then
resolves each digest **from the GHCR registry manifest by the
run's head-SHA tag** (anonymous pull token + manifest HEAD,
`Docker-Content-Digest`) — never by scraping run logs, which
are unavailable until the whole run completes and echo stale
rollback refs beside the new ones. Pin the images explicitly
digest-pinned to override; explicit pins are respected,
tag-form values are replaced. Never deploy `:latest` — an
unchanged image string mints no new Container Apps revision.
If the script's self-pull moves HEAD it re-execs itself once,
so a mid-run replacement cannot skip blocks. This same run
also bootstraps auto-deploy: it creates the
`github-varsity-deploy` SP, sets `AZURE_DEPLOY_CREDENTIALS`,
and creates the `ca-varsity-smoke` job; until then the
images.yml deploy job fails loud at `azure/login`.

What `deploy.sh` does with these:

- `VARSITY_GITHUB_APP_PEM_FILE` → stored in Key Vault as the
  secret **`github-app-private-key`** (uploaded with `--file`,
  `-o none`, value never printed and never in argv/env). If the
  vault already exists — it does, from the Dec 14 bootstrap —
  this happens **before** the deployment, so the receiver/task
  secret references resolve and infra lands in one run.
- `VARSITY_GITHUB_APP_ID` / `VARSITY_GITHUB_INSTALLATION_ID` →
  passed through `infra/main.bicepparam` into plain env on the
  receiver, task app/job, reconcile, and smoke workloads.
  `main.bicepparam` defaults both to this repo's existing
  App/installation (not secrets), so a run without the exports
  no longer wipes them to empty (the Dec 15 cutover did exactly
  that); export them only for a different App. Non-numeric or
  zero values are refused before any side effect.
- The PEM reaches the receiver, task app/job, reconcile, and
  smoke workloads only, as the Key Vault secretRef env
  `VARSITY_GITHUB_APP_PRIVATE_KEY`. The sandbox app/job gets no
  identity and no secrets (spike #3); the sandbox app's only
  config beyond mode/port/PATH/HOME is the Ed25519 session
  **public** key, whose private half is the Key Vault
  `session-signing-key` secret held task-side.
- The repo webhook (issues events only) is registered/updated
  against the receiver FQDN, reusing the vault webhook secret.

If the PEM file is absent and the secret is not yet in the
vault, the deployment still runs but the receiver/task apps
fail to provision on the unresolvable secret reference;
`deploy.sh` warns, ensures what it can, and exits non-zero.
Supply the file and re-run — that two-run shape is the designed
bootstrap, not an error in the template.

## 6. Verify

- `deploy.sh` exits 0 and prints outputs including
  `keyVaultName`, `receiverUrl`, and
  `githubAppPemSecretName: github-app-private-key`.
- The repo webhook exists and is active:
  repo → Settings → Webhooks → the `azurecontainerapps.io`
  hook, issues events only.
- Nothing in the output contains the PEM or the webhook secret.
  If it ever does, treat the key as compromised (step 7).

## Merge vs deploy.sh (what moves what)

Merging to `main` does not apply bicep. The images workflow
publishes all three images (runtime, sandbox, sandbox-rust;
head-SHA tag, digest-pinned values) and its deploy job updates
the Job templates immediately — the pending-release record —
then `scripts/reconcile_apps.py` rolls the Container Apps only
when no admission is live, deferring to the settlement
`repository_dispatch` (`reconcile-apps.yml`) otherwise, gated
on the same commit's CI concluding success and a smoke job
that restores the previous release on failure.
`infra/deploy.sh` (owner-run) is required for any bicep or env
change — new resources, scale rules, env values, secrets — and
for first bootstrap. CI itself is two workflows: `ci.yml`
(`test`: mypy + pytest; `bicep`: compile-only
`az bicep build`/`build-params`, no deploy) and `images.yml`
(PR `build` matrix for the runtime, sandbox, and sandbox-rust images, each
run and smoke-tested inside the image; publish + deploy only
on push to `main`). Which of those checks branch protection
marks required is a GitHub setting, not something in the repo.

Azure shape this lands (per `infra/main.bicep`, westus3):
Foundry account with `gpt-6.2-sol`, `gpt-6.3-astra`, and
`gpt-6-luna` deployments (GlobalStandard, capacity Sol/Astra 500, Luna 2000 declared in bicep, PR #187);
scale-to-zero receiver / task / sandbox / rust-sandbox Container Apps
(min 0 / max 1; task and sandbox internal ingress);
reconcile (30-minute schedule) and smoke jobs, plus the
rollback task/sandbox jobs; storage with the `VarsitySpend`
table, `varsity-admissions` queue, and `sandbox-mailbox` blob
container; the Log Analytics 0.1 GB/day cap was removed Dec 31
(#287/#288), and ingestion beyond the 5 GB/month free tier is
billed at $2.30/GB and is unmonitored; Key Vault (App PEM,
webhook secret, session-signing key). The App
Insights connection string is wired into workload env but
nothing in code consumes it.

## 7. Rotate or revoke the key

Rotation: generate a new private key (step 3), re-run
`deploy.sh` with `VARSITY_GITHUB_APP_PEM_FILE` pointing at the
new file — an explicitly supplied file always updates the vault
secret — then delete the old key on the App settings page.

Compromise: delete the key on the App settings page **first**
(that immediately stops it minting tokens), then generate a
replacement and re-run `deploy.sh` as above.
