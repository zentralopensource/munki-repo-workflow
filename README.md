# munki-repo-workflow

Tooling to run a Munki repository for Zentral without keeping installers
in git. Status: **v0.1, not released yet**. Every command of the
architecture doc is in the library, with reusable workflows for each job.

- **Git** holds the metadata: pkgsinfo, AutoPkg overrides, download state.
- **One bucket** (S3 or R2) holds the installers and the built catalogs.
  Zentral reads it and serves signed URLs to Munki clients.
- **AutoPkg** runs the community recipes unchanged. A post-processor uploads
  each new installer to the bucket during the run, under a SHA-256 key.
- **A two-pass wrapper** rebuilds AutoPkg's download cache from git on fresh
  runners, so only changed downloads are fetched.

## Contents

- [docs/design.md](docs/design.md) — the design: bucket layout, access,
  S3 vs R2, the post-processor, the run and PR flow, catalogs and prune,
  runners and the AutoPkg cache, with experiment results.
- [docs/architecture.md](docs/architecture.md) — proposal: one library and
  CLI, a processor shim, reusable workflows, thin customer repos, pinned
  installs.
- [src/munki_repo_workflow/](src/munki_repo_workflow/) — the library and its CLI,
  `munki-repo-workflow` (`munki-repo-workflow --help`):
  - `config`: the repo's `munki-repo-workflow.toml` (schema
    `com.zentral.munki.config/v1`)
  - `store`: the bucket (S3 or R2 through boto3, a folder for tests),
    create-only writes checked by the server (SHA-256 on single uploads,
    `Content-MD5` on parts), listing, overwrite (catalogs), delete (prune)
  - `installer`: `installer put`, an imported installer to its SHA-256
    key, and the pkginfo rewritten
  - `autopkg`: `autopkg setup`, `run` (the two-pass run, several recipes at a
    time, one PR per app and version), `seed-state`, `trust-info update` / `verify`
  - `downloadstate`: the `com.zentral.autopkg.download/v1` entries: restore
    as sparse placeholders, save, clean up
  - `catalogs`: `catalogs build` (what `makecatalogs -s` does, in Python,
    checked against Munki's own) and `catalogs publish` (inventory check,
    upload, Zentral sync)
  - `check`: the PR checks, read-only
  - `lifecycle`: promotion, shard rollout and pruning of pkgsinfo, as a PR
  - `prune`: deletes installers no pkginfo on `main` or an open PR
    references, after a grace period
  - `importer`: `import`, a file through makepkginfo and `installer put`
  - `bucket`: `bucket init`, the bucket's own settings
  - `git`, `github`, `notify`, `pkginfo`: the shared pieces
  - `autopkg_recipes/SharedProcessors/S3Uploader.py`: the AutoPkg
    post-processor, a shim over `installer put`, used as
    `--post com.zentral.autopkg.SharedProcessors/S3Uploader`
- [.github/workflows/](.github/workflows/) — the reusable workflows a
  customer repo calls (`autopkg`, `publish`, `check`, `lifecycle`, `prune`,
  `trust-info`, `import`), this repo's CI, and the release.
- [examples/customer-repo/](examples/customer-repo/) — a customer repo:
  config, folders, caller workflows, and how to set one up.
- [experiments/](experiments/) — reproducible checks, using small public
  downloads and the fixture overrides in `experiments/fixtures`:
  - `autopkg-sparse-cache`: rebuilding the AutoPkg cache from metadata
  - `s3-uploader`: the post-processor against a folder or a local S3 server
  - `autopkg-wrapper`: `autopkg run` end to end, with real AutoPkg

```bash
experiments/setup.sh    # shared AutoPkg prefs + recipe repos for the fixtures
```

## Development

```bash
uv sync                 # .venv on Python 3.15 (.python-version): the library, boto3, pytest, moto, ruff
uv run pytest           # the tests; on macOS with AutoPkg and Munki installed, the real tools too
uv run ruff check src tests experiments/real-bucket
```

The tests run the real macOS tools wherever they touch one
([tests/macos.py](tests/macos.py)):

- **AutoPkg**: `autopkg run`, `seed-state` and trust info run the installed
  AutoPkg on fixture recipes ([tests/fixtures/recipes](tests/fixtures/recipes)),
  with overrides made by `autopkg make-override`. A vendor server on
  127.0.0.1 (ETag, Last-Modified, 304s) serves real installers, built with
  `pkgbuild` and `hdiutil`; its request log shows what each pass downloaded.
- **Munki**: MunkiImporter and `import` run `makepkginfo`; the catalogs are
  compared with Munki's own `makecatalogs`.
- **The S3Uploader shim** runs in AutoPkg's own Python with the real
  `autopkglib`, and as `--post` in every AutoPkg run.
- **pkgutil** checks a real signed package (the pinned munkitools, 21 MB,
  downloaded once into `.pytest_cache`) and an unsigned one; the download
  state uses real xattrs.

Those tests are marked `@pytest.mark.requires("autopkg", "munki", "macos")`:
skipped where a tool is missing (Linux, a Mac without Munki), failed instead
when `MUNKI_REPO_WORKFLOW_REQUIRE_TOOLS` is set, as in CI. The services stay
faked here: the bucket (moto, and an R2-like mock), GitHub's API, Zentral and
Slack, along with failures that can't be triggered on demand (a lost upload
race, a failed part). They're tested for real end to end in a customer repo.

[CI](.github/workflows/ci.yml) runs on `macos-26`: it installs the pinned
AutoPkg and Munki with `workflow-scripts/install-macos-tools.sh` (as the
reusable workflows do), then the lint, every test (including a check of the
workflows: actions pinned to a commit, inputs never pasted into scripts) and a
wheel check, on every pull request, on Python 3.15 (`.python-version`). Its
`Tests` check must pass before anything merges into `main`.

The experiments call the CLI from `.venv/bin/munki-repo-workflow` (or
`$MUNKI_REPO_WORKFLOW_CLI`).

## Releases

A tag `vX.Y.Z` (equal to `__version__`) runs [release.yml](.github/workflows/release.yml):
the tests, a wheel, a `requirements.lock` with the hash of every dependency
(from `uv.lock`) and of the wheel, a build-provenance attestation, and the
GitHub release. Admins and the Mac mini install from those:

```bash
gh attestation verify requirements.lock --repo zentralopensource/munki-repo-workflow
uv venv --python 3.15 && uv pip install --require-hashes -r requirements.lock
```

The reusable workflows don't need the release files: each one installs the
library from its own commit with `uv sync --locked`.

## Names

Everything defined here is named `com.zentral.*`:

- `com.zentral.munki.config/v1`: the config schema (`munki-repo-workflow.toml`)
- `com.zentral.autopkg.SharedProcessors`: the shared processor recipe
- `com.zentral.autopkg.download/v1`: the download-state schema
- `.com.zentral.autopkg.full-pass-pending`: the wrapper's marker file
- `com.zentral.munki.pr`: the marker in the body of every PR a job opens
- `com.zentral.munki.abort-incomplete-multipart`: the bucket's lifecycle rule

This repo is public: no customer names, URLs, bucket names or credentials
belong in it.

## License

Apache License 2.0, see [LICENSE](LICENSE).
