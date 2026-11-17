# Architecture proposal: one Munki pipeline for every Zentral customer

Status: **proposal**, 2026-11-17. It builds on [design.md](design.md)
and on the prototypes in this repo:

- [`S3Uploader`](../autopkg/recipes/SharedProcessors/S3Uploader.py)
- [`run_autopkg.py`](../autopkg/run_autopkg.py)
- the [experiments](../experiments/)

## Goals

- **One implementation**, shared by our own repo and every customer repo.
  Today each repo carries its own copy of `autopkg_tools.py`, `lifecycle.py`
  and the workflows.
- **Thin customer repos:** configuration, overrides and pkgsinfo. No code.
- **Git holds the metadata** (pkgsinfo, overrides, download state), **one
  bucket holds the installers and catalogs**, and Zentral serves them.
- **Community AutoPkg recipes, unchanged.** No fork of AutoPkg or Munki.
- **Names:** everything we define is named `com.zentral.*`: identifiers,
  schemas, markers.

## Overview

```mermaid
flowchart LR
  subgraph repo["Customer repo (git)"]
    cfg["munki-repo-workflow.toml"]
    ovr["autopkg/RecipeOverrides"]
    st["autopkg/download-state"]
    pi["munki_repo/pkgsinfo, icons"]
    wf[".github/workflows (callers)"]
  end
  subgraph lib["zentralopensource/munki-repo-workflow (library + CLI)"]
    cli["munki-repo-workflow CLI"]
    proc["AutoPkg shared processor (shim)"]
    rwf["reusable workflows"]
  end
  runner["Mac mini runner<br/>(hosted fallback)"]
  ap["AutoPkg + community recipes"]
  bucket[("Bucket: pkgs/, catalogs/, icons/")]
  zentral["Zentral monolith"]
  macs["Munki clients"]

  wf --> rwf --> runner
  runner --> cli --> ap --> proc --> cli
  cli -- "installers (create-only)" --> bucket
  cli -- "branches / PRs" --> repo
  cli -- "catalogs, icons" --> bucket
  cli -- "sync API" --> zentral
  zentral -- reads --> bucket
  macs -- "signed URLs" --> zentral
```

## The pieces

### 1. Library and CLI: `munki-repo-workflow`

One Python package (`munki_repo_workflow`, CLI `munki-repo-workflow`) in its own
**public** repo, `zentralopensource/munki-repo-workflow`. It's installed in its own venv
on the runners, separate from AutoPkg's bundled Python.

**Public, installed from pinned downloads:**

- **Releases:** a tag `vX.Y.Z` builds a pure-Python wheel and a
  `requirements.lock` with SHA-256 hashes for every dependency (boto3 and
  its dependencies, generated with `uv pip compile --generate-hashes`). Both
  are attached to the GitHub release, with a build-provenance attestation
  (`actions/attest-build-provenance`, checked with `gh attestation verify`).
- **Install:** `pip install --require-hashes -r requirements.lock` into a
  venv. The lock file pins the wheel itself by URL and hash:

  ```
  munki-repo-workflow @ https://github.com/zentralopensource/munki-repo-workflow/releases/download/v1.2.0/munki_repo_workflow-1.2.0-py3-none-any.whl \
      --hash=sha256:<wheel sha256>
  ```

  No PyPI account and no private-repo token on the runners. It's the same
  pattern as the current workflows' pinned AWS CLI and Munki downloads.
- **Admins** install the same wheel locally with `uv tool install <wheel
  URL>`.
- **Public means generic:** no customer names, URLs, bucket names or
  credentials in the library, its tests or its examples. Everything
  customer-specific lives in the customer repo's `munki-repo-workflow.toml` and
  secrets.

| Module | Does | Comes from |
| --- | --- | --- |
| `config` | reads `munki-repo-workflow.toml` (schema `com.zentral.munki.config/v1`): bucket, catalogs, shards, delays, grace periods, notifications | new |
| `store` | the bucket: create-only put (single PUT / multipart), HEAD checks, listing, delete; S3 and R2 through boto3; a folder store for tests | `S3Uploader` prototype |
| `installer` | puts an installer under `pkgs/<dir>/<sha256>/<file>` and rewrites `installer_item_location` / `uninstaller_item_location` in the pkginfo | `S3Uploader` prototype |
| `downloadstate` | schema `com.zentral.autopkg.download/v1`: read/write entries, restore (sparse file + `.info.json` + xattrs), save, clean-up (keep the newest entry per recipe and file) | `run_autopkg.py` |
| `autopkg` | writes AutoPkg prefs, adds recipe repos, runs the two-pass loop (pending marker, guards), parses reports, verifies and updates trust info | `run_autopkg.py`, `setup.sh` |
| `vcs` | one branch per app and version, commit, push, open/update PRs, close a superseded PR, PR body from the run report | existing `autopkg_tools.py` |
| `catalogs` | `makecatalogs -s`, inventory check against one bucket listing, publishes `catalogs/`, `icons/`, `client_resources/`, calls Zentral's sync API | existing `sync-repo.yml` |
| `lifecycle` | catalog promotion (`testing` → `production`), shard rollout, pruning of old pkgsinfo. **Never deletes installers** (the prune does) | existing `lifecycle.py` |
| `prune` | referenced set from `main` + open PR heads, grace period, max deletes per run, dry-run report | new |
| `importer` | manual and internal imports: `makepkginfo` + `installer` + PR, the same path as AutoPkg | new |
| `notify` | Slack, GitHub job summary | existing `autopkg_tools.py` |

CLI, one command per job:

```
munki-repo-workflow autopkg setup               # prefs + recipe repos (replaces setup.sh)
munki-repo-workflow autopkg run [RECIPE…]       # two-pass run, branches, PRs
munki-repo-workflow autopkg seed-state          # one-off: record state for downloads already imported
munki-repo-workflow autopkg trust-info update   # trust-info PR
munki-repo-workflow import FILE --name …        # manual / internal installer → PR
munki-repo-workflow catalogs publish            # build + inventory check + upload + Zentral sync
munki-repo-workflow lifecycle                   # promotion / pruning PR
munki-repo-workflow prune [--dry-run]           # bucket clean-up
munki-repo-workflow check                       # PR checks: pkginfo, schema, locations exist
```

### 2. AutoPkg processor: a shim

AutoPkg loads processors into its own bundled Python. Rather than install
boto3 or the library there, the processor stays a ~30-line shim:

- name: `com.zentral.autopkg.SharedProcessors/S3Uploader`
- it reads `munki_repo_changed` / `pkginfo_repo_path` and calls
  `munki-repo-workflow installer put --pkginfo …`, the CLI from the library's venv
  (`MUNKI_REPO_WORKFLOW_CLI` in the prefs)
- it turns a non-zero exit into a `ProcessorError`

The library ships the shim and its stub recipe, and `autopkg setup` adds that
folder to `RECIPE_SEARCH_DIRS`. Customer repos carry no copy. Manual imports,
internal builds and AutoPkg all go through the same `installer` code.

### 3. Customer repo: configuration only

```
munki-repo-workflow.toml           # schema com.zentral.munki.config/v1
autopkg/RecipeOverrides/*.recipe   # local.munki.<Name>
autopkg/repos.txt                  # recipe repos
autopkg/recipes/                   # customer-only recipes (internal apps, manual downloads)
autopkg/download-state/            # com.zentral.autopkg.download/v1, add-only
munki_repo/pkgsinfo/  icons/  client_resources/
.github/workflows/*.yml            # ~10-line callers of the reusable workflows
```

`munki_repo/pkgs/` and `catalogs/` are never in git. Manifests are managed in
Zentral, so `munki_repo/manifests/` isn't needed.

Example `munki-repo-workflow.toml`:

```toml
schema = "com.zentral.munki.config/v1"

[bucket]
url = "s3://acme-munki/repo"            # Munki repo root in the bucket
endpoint_url = "https://<account>.r2.cloudflarestorage.com"
multipart_threshold_mb = 256

[zentral]
fqdn = "acme.zentral.cloud"
repository_id = 1

[lifecycle]
catalogs = ["production", "testing"]    # oldest first
rollout_delay_days = 7
shards = { modulo = 10, default = 0, tags = { Canary = 10 } }

[prune]
grace_days = 7
max_deletes = 50

[notify]
slack_webhook_secret = "SLACK_WEBHOOK_URL"
```

### 4. GitHub workflows: reusable, pinned

The library repo hosts reusable workflows (`workflow_call`). Public
reusable workflows can be called from private customer repos without extra
access. A customer workflow pins the **commit SHA** of a release (tags can be
moved), with the tag as a comment, as our workflows already do for actions. The
workflow at that release installs the wheel of the same release from its
pinned lock file. One pin in the customer repo thus fixes both the workflow
and the library.

```yaml
# .github/workflows/autopkg.yml in the customer repo
on:
  schedule: [{cron: "0 6 * * 1-5"}]
  workflow_dispatch:
    inputs: {recipes: {required: false}}
jobs:
  autopkg:
    uses: zentralopensource/munki-repo-workflow/.github/workflows/autopkg.yml@<commit sha> # v1.2.0
    with: {recipes: "${{ inputs.recipes }}", runner: "zentral-mac-mini"}
    secrets: inherit
```

| Workflow | Trigger | Runner | Credentials |
| --- | --- | --- | --- |
| `autopkg` | schedule, dispatch | Mac mini (hosted fallback) | bucket write `pkgs/` only, GitHub App |
| `publish` | push to `main` (pkgsinfo, icons) | any | bucket write `catalogs/` `icons/` `client_resources/`, Zentral token |
| `lifecycle` | weekly | any | GitHub App (opens a PR) |
| `prune` | weekly | any | bucket list + delete `pkgs/` |
| `trust-info` | dispatch | Mac mini | GitHub App |
| `import` | dispatch, `repository_dispatch` from internal project CI | Mac mini | bucket write `pkgs/`, GitHub App |
| `check` | pull request | hosted | bucket **read** only (inventory) |

- **A GitHub App opens the PRs, not `GITHUB_TOKEN`.** GitHub doesn't start
  workflows (such as `check`) for events created with `GITHUB_TOKEN`, so bot
  PRs would go untested. The App token also scopes the bot to the customer
  repo.
- **One `concurrency` group per customer repo** for every job that writes to
  the bucket or the cache.
- **Bucket credentials:**
  - S3: OIDC roles per job (design.md §1a).
  - R2: per-job temporary credentials from a GitHub secret, or from a small
    Cloudflare Worker that checks GitHub OIDC tokens (design.md §1b).

### 5. Runners

- **Mac mini**, self-hosted, managed by Zentral/Munki. One runner instance
  (its own macOS user) per customer repo, so caches and credentials never
  mix.
- Persistent AutoPkg cache and recipe repos outside the job workspace.
  AutoPkg, Munki and `munki-repo-workflow` installed at pinned versions.
- **Hosted macOS runners** as the fallback. The cache is rebuilt from the
  download state, so only changed downloads are fetched.

### 6. Review and operations

- **PR body** generated from the run report: version, catalog, bucket key,
  SHA-256, signature check, download change.
- **Claude skills** `munki-update-review` and `munki-lifecycle` move from
  the current repo's `.claude/skills/` into an org plugin, `munki-repo-workflow`. Every customer
  repo then gets them, reading the same reports.
- **Notifications:** Slack summary per run (as today) and the GitHub job
  summary.
- **Monitoring:** failed scheduled runs, runner offline, Mac mini disk
  space, and a weekly "days since last successful run" check.

### 7. Other pieces we need

- **Template repo** `zentralopensource/munki-repo-template` for new customers (like
  `santa-lockdown-template`): config, empty folders, caller workflows,
  README.
- **Bucket bootstrap** (`munki-repo-workflow bucket init` or a Terraform module):
  - lifecycle rule for abandoned multipart uploads
  - no public access
  - CloudFront (S3) or Zentral signing key setup
- **Credential broker** (only if R2 and OIDC-like credentials are wanted):
  a Cloudflare Worker, deployed once, serving every customer bucket.
- **Library tests:**
  - unit tests with a folder store and moto
  - the experiments in this repo as end-to-end tests on a macOS runner (two
    small real downloads)
- **Releases:** semver tags, wheel + hashed lock file + attestation per
  release (section 1). Customer repos pin the release commit SHA, and
  Dependabot (`github-actions` ecosystem) proposes the bumps as PRs.
- **Runbooks:**
  - re-run one recipe
  - re-propose a closed PR (clear that recipe's cache)
  - restore a pruned installer (re-run or re-import)
  - rotate credentials
  - add a customer

## Migrating an existing git-LFS repo

The steps, and above all their order, are written up per repo. The rule
that matters for every repo: **stop any `aws s3 sync --delete` from a git
checkout before the first upload by the new pipeline**, or it deletes the
new hash-keyed installers. After that, old and new layouts coexist: new
installers go to hash keys, old pkginfo keep their old locations, and Munki
doesn't care.

## Open questions

1. ~~Public or private?~~ **Public** (`zentralopensource/munki-repo-workflow`), installed
   from pinned release downloads (section 1). Still to decide: the license.
2. One Mac mini for several customers (separate runner users), or one per
   customer when a contract requires it?
3. R2 for every customer (no egress fees, credential broker), or S3 +
   CloudFront where the customer is on AWS anyway?
4. Should `publish` also upload `pkgsinfo/` (Zentral falls back to it when
   `catalogs/all` is missing), or only catalogs?
5. GitHub App: one shared Zentral app installed per customer repo, or one
   app per customer?
