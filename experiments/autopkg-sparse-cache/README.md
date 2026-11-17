# Experiment: AutoPkg cache rebuilt from `.info.json` + sparse files

Checks whether an empty AutoPkg cache can be made "warm" from AutoPkg 3.0's
`.info.json` sidecars alone, without the downloads. Results and context:
[docs/ci-design.md](../../docs/ci-design.md#experiment-sparse-placeholders).

```bash
experiments/setup.sh                               # shared prefs + recipe repos
experiments/autopkg-sparse-cache/setup.sh          # AutoPkg 3.0 from source in ./work
python3 -I experiments/autopkg-sparse-cache/run_cases.py dockutil.munki local.munki.dockutil full
python3 -I experiments/autopkg-sparse-cache/run_cases.py Shottr.munki local.munki.Shottr check
```

`restore_cases.py` checks how little a restored cache entry needs. It
records the wrapper's own state entry, wipes the cache, and restores it as a
sparse file plus `.info.json`, minimal `.info.json`, xattrs only, or
nothing. It runs on AutoPkg 3.0 and on 2.9 (`AP29`, default
`/usr/local/bin/autopkg`):

```bash
WORKDIR=… python3 -I experiments/autopkg-sparse-cache/restore_cases.py dockutil.munki local.munki.dockutil
```

`full` adds case F (full run on a placeholder). Only use it for recipes with a
signature check or unpack step right after the download, and only with the
scratch `MUNKI_REPO` that `setup.sh` configures.

Everything lands in `work/` (gitignored): AutoPkg source, venv, cache,
scratch Munki repo, `curl.log`, per-case report plists and `*-results.json`.
Nothing touches the system AutoPkg install or `~/Library/AutoPkg/Cache`.
