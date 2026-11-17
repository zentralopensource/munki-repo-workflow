# Experiment: two-pass AutoPkg wrapper

Runs [`autopkg/run_autopkg.py`](../../autopkg/run_autopkg.py) through eight
scenarios in a throwaway git repo. Results and context:
[docs/ci-design.md](../../docs/ci-design.md#experiment-two-pass-wrapper).

The setup:

- two small real downloads: `dockutil.munki` (about 1 MB, GitHub release)
  and `Shottr.munki` (about 2.6 MB, vendor web server)
- the fixture overrides in `experiments/fixtures/RecipeOverrides`
- the `S3Uploader` post-processor, with a local folder as the bucket
- a curl wrapper that logs every transfer

```bash
experiments/setup.sh    # shared prefs + recipe repos
AUTOPKG="<venv>/bin/python -E -s <autopkg-3.0.0>/Code/autopkg" \
  python3 -I experiments/autopkg-wrapper/run_scenarios.py
```

`AUTOPKG` can also be the system AutoPkg 2.9. Everything lands in `work/`
(gitignored): the test repo with its branches, the cache, the bucket folder,
`curl.log` and `scenarios.json`. A full run downloads about 10 MB.

`dockutil.munki` calls the GitHub API. Without a token, a few runs in a row
hit the 60 requests/hour limit (`Unexpected GitHub API status code 403`).
Set `GITHUB_TOKEN` in the prefs, or wait an hour.
