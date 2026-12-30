# Architecture: one Munki pipeline for every Zentral customer

Status: **implemented**, and released since v0.1.0; proposed 2026-11-17. It
builds on [design.md](design.md) and its experiments. The prototypes it
started from, the
`S3Uploader` processor and the two-pass wrapper, are now the library's
[`S3Uploader` shim](../src/munki_repo_workflow/autopkg_recipes/SharedProcessors/S3Uploader.py)
and [`autopkg run`](../src/munki_repo_workflow/autopkg.py).

## Goals

- **One implementation**, shared by every customer repo, instead of a copy
  of the scripts and workflows in each.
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

**Python: we run the newest, through uv.**

- Everything runs on the newest Python release, the one in the library's
  `.python-version` (3.15 today). uv creates the venvs with it on the
  runners, the Mac mini and admins' Macs, so nothing depends on the Python
  the OS or the runner image ships.
- `requires-python` stays at 3.11, the oldest the code works on; ruff
  targets 3.11 so newer syntax gets flagged. It goes up when 3.11 reaches
  end of life (October 2027), or sooner if a newer feature is worth it.
- CI tests only the version we run, from `.python-version`; its `Tests`
  check is required on `main`. Each October one PR moves `.python-version`
  and the install to the new release.
- The exception is the `S3Uploader` shim (section 2): AutoPkg imports it into
  its own bundled Python (3.10 in AutoPkg 2.9). It stays a few lines long,
  ruff targets 3.10 for it, and CI compiles it on 3.10.

**Public, installed from pinned downloads:**

- **Releases:** a tag `vX.Y.Z` builds a pure-Python wheel and a
  `requirements.lock` with SHA-256 hashes for every dependency (boto3 and
  its dependencies, generated with `uv pip compile --generate-hashes`). Both
  are attached to the GitHub release, with a build-provenance attestation
  (`actions/attest-build-provenance`, checked with `gh attestation verify`).
- **Install:** `uv venv --python 3.15`, then
  `uv pip install --require-hashes -r requirements.lock` into it. The lock
  file pins the wheel itself by URL and hash:

  ```
  munki-repo-workflow @ https://github.com/zentralopensource/munki-repo-workflow/releases/download/v1.2.0/munki_repo_workflow-1.2.0-py3-none-any.whl \
      --hash=sha256:<wheel sha256>
  ```

  No PyPI account and no private-repo token on the runners. It's the same
  pattern as the current workflows' pinned AWS CLI and Munki downloads.
- **Admins** install the same wheel locally with
  `uv tool install --python 3.15 <wheel URL>`.
- **Public means generic:** no customer names, URLs, bucket names or
  credentials in the library, its tests or its examples. Everything
  customer-specific lives in the customer repo's `munki-repo-workflow.toml` and
  secrets.

| Module | Does |
| --- | --- |
| `config` | reads `munki-repo-workflow.toml` (schema `com.zentral.munki.config/v1`): bucket, Zentral, catalogs, shards, delays, grace periods, notifications |
| `store` | the bucket: create-only put (single PUT / multipart), HEAD checks, listing, overwrite (catalogs, icons), delete (prune); S3 and R2 through boto3; a folder store for tests |
| `installer` | puts an installer under `pkgs/<dir>/<sha256>/<file>` and rewrites `installer_item_location` / `uninstaller_item_location` in the pkginfo |
| `downloadstate` | schema `com.zentral.autopkg.download/v1`: read/write entries, restore (sparse file + `.info.json` + xattrs), save, clean-up (keep the newest entry per recipe and file) |
| `autopkg` | writes AutoPkg prefs, adds recipe repos, runs the two-pass loop (pending marker, guards; `[autopkg] jobs` recipes at a time; each pass's output in the job log; stopped on SIGINT/SIGTERM), parses reports, seed-state, verifies and updates trust info |
| `git`, `github` | one branch per app and version, commit, push, open/update PRs found by a marker in their body, close a superseded PR |
| `catalogs` | what `makecatalogs -s` does, in Python (compared with Munki's own in the tests), inventory check against one bucket listing, publishes `catalogs/`, `icons/`, `client_resources/`, calls Zentral's sync API and waits for its task |
| `check` | PR checks: pkginfo, catalogs, shards, installer locations in the bucket, download state |
| `lifecycle` | catalog promotion (`testing` → `production`), shard rollout, pruning of old pkgsinfo, download-state clean-up. **Never deletes installers** (the prune does) |
| `prune` | referenced set from `main` + open PR heads (a PR's whole tree: one branched before a lifecycle merge keeps the versions it deleted until it closes), grace period, max deletes per run, dry-run report |
| `importer` | manual and internal imports: `makepkginfo` + `installer` + PR, the same path as AutoPkg |
| `bucket` | `bucket init`: abort-unfinished-uploads rule, public access block (S3), versioning report |
| `notify` | Slack, GitHub job summary |
| `pkginfo` | reading pkgsinfo, Munki's version comparison, installer locations |

CLI, one command per job:

```
munki-repo-workflow config check                # validate munki-repo-workflow.toml
munki-repo-workflow installer put --pkginfo P   # what the S3Uploader shim runs
munki-repo-workflow autopkg setup               # prefs + recipe repos (replaces setup.sh)
munki-repo-workflow autopkg run [RECIPE…]       # two-pass run, branches, PRs
munki-repo-workflow autopkg seed-state          # one-off: record state for downloads already imported
munki-repo-workflow autopkg trust-info update R # trust-info PR
munki-repo-workflow autopkg trust-info verify   # every override's trust info
munki-repo-workflow import FILE --name …        # manual / internal installer → PR
munki-repo-workflow catalogs build              # catalogs/ from pkgsinfo, like makecatalogs -s
munki-repo-workflow catalogs publish            # build + inventory check + upload + Zentral sync
munki-repo-workflow lifecycle [--pr]            # promotion / pruning PR
munki-repo-workflow prune [--dry-run]           # bucket clean-up
munki-repo-workflow check                       # PR checks: pkginfo, schema, locations exist
munki-repo-workflow bucket init [--dry-run]     # the bucket's own settings (admins)
```

Each command group registers its own subparser (`register_<group>` in
`cli.py`); the options several commands share (`--config`, `--json`,
`--no-pr`, the AutoPkg prefs and command) are defined once as argparse
parent parsers.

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

[autopkg]
jobs = 4                                  # recipes run at the same time (default 1)
timeout_minutes = 60                      # per AutoPkg pass of one recipe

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
moved), with the tag as a comment, as our workflows already do for actions.
Each reusable workflow checks out the library at its own commit
(`job.workflow_repository`, `job.workflow_sha`) and installs it with
`uv sync --locked --no-dev`: the code of that commit, and dependencies
pinned with their hashes in `uv.lock`. One pin in the customer repo thus
fixes both the workflow and the library, and a branch of the library can be
tried from a customer repo before it's released. The release's wheel and
`requirements.lock` are for installs outside the workflows (admins, the Mac
mini).

```yaml
# .github/workflows/autopkg.yml in the customer repo
on:
  schedule: [{cron: "0 6 * * 1-5"}]
  workflow_dispatch:
    inputs: {recipes: {required: false}}
jobs:
  autopkg:
    uses: zentralopensource/munki-repo-workflow/.github/workflows/autopkg.yml@<commit sha> # v1.2.0
    with:
      recipes: ${{ inputs.recipes || '' }}
      runner: zentral-mac-mini
      app_client_id: ${{ vars.MUNKI_APP_CLIENT_ID }}
    secrets:
      APP_PRIVATE_KEY: ${{ secrets.MUNKI_APP_PRIVATE_KEY }}
      BUCKET_ACCESS_KEY_ID: ${{ secrets.BUCKET_PKGS_ACCESS_KEY_ID }}
      BUCKET_SECRET_ACCESS_KEY: ${{ secrets.BUCKET_PKGS_SECRET_ACCESS_KEY }}
      SLACK_WEBHOOK_URL: ${{ secrets.SLACK_WEBHOOK_URL }}
```

Secrets are passed by name, one set of bucket keys per job (no
`secrets: inherit`): each job gets only the access its row below allows.
All the callers are in [examples/customer-repo](../examples/customer-repo/).

| Workflow | Trigger | Runner | Credentials |
| --- | --- | --- | --- |
| `autopkg` | schedule, dispatch | Mac mini (hosted fallback) | bucket write `pkgs/` only, GitHub App |
| `publish` | push to `main` (pkgsinfo, icons) | any (no Munki needed) | bucket write `catalogs/` `icons/` `client_resources/`, Zentral token |
| `lifecycle` | weekly | any | GitHub App (opens a PR) |
| `prune` | weekly | any | bucket list + delete `pkgs/` |
| `trust-info` | dispatch | Mac mini | GitHub App |
| `import` | dispatch (URL + SHA-256), `repository_dispatch` from internal project CI through a caller | Mac mini | bucket write `pkgs/`, GitHub App |
| `check` | pull request | hosted | bucket **read** only (inventory) |

- **A GitHub App opens the PRs, not `GITHUB_TOKEN`.** GitHub doesn't start
  workflows (such as `check`) for events created with `GITHUB_TOKEN`, so bot
  PRs would go untested.
- **One GitHub App per customer, never shared.** An App's private key can
  make tokens for every repo the App is installed on, and anyone who can
  push a workflow to a repo holding the key can read it. So each customer
  repo has its own App:
  - installed on that repo only ("Only select repositories");
  - with Contents and Pull requests read & write;
  - its key only in that repo's secrets.

  A leaked key then reaches only that customer's repo. Each job's token is
  narrower still: `create-github-app-token` with no `owner` or
  `repositories` scopes it to the current repository.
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
- **Claude skills** to review the update PRs and apply the lifecycle,
  shipped as a plugin, `munki-repo-workflow`. Every customer repo gets
  them, reading the same reports.
- **Notifications:** Slack summary per run and the GitHub job summary.
- **Monitoring:** failed scheduled runs, runner offline, Mac mini disk
  space, and a weekly "days since last successful run" check.

### 7. Other pieces we need

- **Template repo** for new customer repos: config, empty folders, caller
  workflows, README. Its content is in
  [examples/customer-repo](../examples/customer-repo/).
- **Bucket bootstrap** (`munki-repo-workflow bucket init`, done; or a Terraform module):
  - lifecycle rule for abandoned multipart uploads under `pkgs/` (R2 also
    aborts them after 7 days by default)
  - no public access (S3's public access block; R2 has no such API, its
    buckets are private unless a public domain is turned on)
  - on R2, even reading these settings takes an Admin token, and R2 can't
    limit Admin tokens to one bucket (only Object tokens). `bucket init`
    says so when an Object token is refused
  - CloudFront (S3) or Zentral signing key setup: not done, per Zentral setup
- **Credential broker** (only if R2 and OIDC-like credentials are wanted):
  a Cloudflare Worker, deployed once, serving every customer bucket.
- **Library tests** on a hosted macOS runner: the real AutoPkg, Munki,
  pkgutil and xattrs, with a local vendor server and installers built by
  the tests; the services (bucket, GitHub, Zentral, Slack) faked with moto
  and stand-ins.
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

The steps, and above all their order, depend on the repo. The rule that
matters for every repo: **stop any `aws s3 sync --delete` from a git
checkout before the first upload by the new pipeline**, or it deletes the
new hash-keyed installers. After that, old and new layouts coexist: new
installers go to hash keys, old pkginfo keep their old locations, and Munki
doesn't care.

Migration scripts that download installers back from R2 must turn off the
AWS CLI's response checksum check (`AWS_RESPONSE_CHECKSUM_VALIDATION=when_required`).
R2 answers a ranged GET with the whole object's SHA-256, where S3 sends
none, and recent AWS CLIs compare it with each part `aws s3 cp` downloads.
So every installer stored with a SHA-256, which `installer put` always sets,
fails above 8 MiB. Hash the downloads yourself instead. The library's own
client already runs with that setting.

## Open questions

1. ~~Public or private?~~ **Public** (`zentralopensource/munki-repo-workflow`), installed
   from pinned release downloads (section 1), under the Apache License 2.0.
2. One Mac mini for several customer repos (separate runner users), or one
   per repo?
3. R2 for every customer (no egress fees, credential broker), or S3 +
   CloudFront where the customer is on AWS anyway?
4. ~~Should `publish` also upload `pkgsinfo/` (Zentral falls back to it when
   `catalogs/all` is missing), or only catalogs?~~ **Only catalogs**, with
   the icons and client resources.
5. ~~GitHub App: shared, or one per customer?~~ **One per customer, never
   shared** (section 4).
