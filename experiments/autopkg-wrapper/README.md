# Experiment: two-pass AutoPkg wrapper

Runs `munki-repo-workflow autopkg run` ([`autopkg.py`](../../src/munki_repo_workflow/autopkg.py)) through eight
scenarios in a throwaway git repo, against two real vendors on the
internet. Results and context:
[docs/design.md](../../docs/design.md#experiment-two-pass-wrapper).

The same scenarios, with assertions and a local vendor server instead of
the internet, are regression tests: [tests/test_autopkg.py](../../tests/test_autopkg.py).

The setup:

- two small real downloads: `dockutil.munki` (about 1 MB, GitHub release)
  and `Shottr.munki` (about 2.6 MB, vendor web server)
- the fixture overrides in `experiments/fixtures/RecipeOverrides`
- the `S3Uploader` post-processor, with a local folder as the bucket
- a curl wrapper that logs every transfer

```bash
uv sync                 # the CLI in .venv
AUTOPKG=/usr/local/bin/autopkg python3 -I experiments/autopkg-wrapper/run_scenarios.py
```

The harness builds a customer repo (config, overrides, `repos.txt`) and runs
`autopkg setup` itself, which adds or updates the parent recipe repos.

`AUTOPKG` is the installed AutoPkg 2.9 above; for 3.0 from source, use
`"<venv>/bin/python -E -s <autopkg-3.0.0>/Code/autopkg"`. Results from both
are in the design doc. Everything lands in `work/`, or in `$WORKDIR`
(gitignored): the test repo with its branches, the cache, the bucket folder,
`curl.log` and `scenarios.json`. A full run downloads about 10 MB.

`dockutil.munki` calls the GitHub API. Without a token, a few runs in a row
hit the 60 requests/hour limit (`Unexpected GitHub API status code 403`).
Set `GITHUB_TOKEN` in the prefs, or wait an hour.
