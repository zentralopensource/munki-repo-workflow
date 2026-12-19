# Experiment: `S3Uploader` post-processor

Runs the [`S3Uploader`](../../src/munki_repo_workflow/autopkg_recipes/SharedProcessors/S3Uploader.py)
post-processor end to end without downloading anything. Results and context:
[docs/design.md](../../docs/design.md#experiment-s3uploader).

What the harness does:

- builds small packages with `pkgbuild` (plus one of about 20 MB, to force a
  multipart upload)
- imports them with a local test recipe
  ([recipes/S3UploaderTest.munki.recipe](recipes/S3UploaderTest.munki.recipe)),
  using `autopkg run --pkg … --post com.zentral.autopkg.SharedProcessors/S3Uploader`
- after each case, checks the store, the pkginfo and the local `pkgs/` folder
- finishes with the build job's inventory check: every location in the
  catalogs must exist in the store

```bash
# a local folder as the "bucket", system AutoPkg
AUTOPKG=/usr/local/bin/autopkg python3 -I experiments/s3-uploader/run_cases.py file

# a local S3 server (moto), any AutoPkg
moto_server -H 127.0.0.1 -p 5055 &
AUTOPKG="<venv>/bin/python -E -s <autopkg-src>/Code/autopkg" \
  python3 -I experiments/s3-uploader/run_cases.py s3
```

`LABEL=…` names the work subfolder. Everything lands in `work/`
(gitignored): the scratch Munki repo, the AutoPkg cache, the folder store,
prefs, report plists and `results.json`. The `s3` mode uses dummy
credentials and the `munki-test` bucket on `$S3_ENDPOINT` (default
`http://127.0.0.1:5055`).

moto does not check upload checksums: it accepts a wrong
`--checksum-sha256`. Checksum enforcement has to be tested against real S3
or R2.
