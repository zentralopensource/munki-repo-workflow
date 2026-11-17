# munki-repo-workflow

Tooling to run a Munki repository for Zentral without keeping installers
in git. Status: **design and prototypes**.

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
- [autopkg/recipes/SharedProcessors/S3Uploader.py](autopkg/recipes/SharedProcessors/S3Uploader.py)
  — AutoPkg post-processor (prototype), used as
  `--post com.zentral.autopkg.SharedProcessors/S3Uploader`.
- [autopkg/run_autopkg.py](autopkg/run_autopkg.py) — two-pass AutoPkg wrapper
  (prototype).
- [experiments/](experiments/) — reproducible checks, using small public
  downloads and the fixture overrides in `experiments/fixtures`:
  - `autopkg-sparse-cache`: rebuilding the AutoPkg cache from metadata
  - `s3-uploader`: the post-processor against a folder or a local S3 server
  - `autopkg-wrapper`: the two-pass wrapper end to end

```bash
experiments/setup.sh    # shared AutoPkg prefs + recipe repos for the fixtures
```

## Names

Everything defined here is named `com.zentral.*`:

- `com.zentral.autopkg.SharedProcessors`: the shared processor recipe
- `com.zentral.autopkg.download/v1`: the download-state schema
- `.com.zentral.autopkg.full-pass-pending`: the wrapper's marker file

This repo is public: no customer names, URLs, bucket names or credentials
belong in it.
