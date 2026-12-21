# Experiment: full AutoPkg runs in parallel on one Munki repo

Can several `autopkg run --post S3Uploader` share one Munki repo, with each
recipe's files found from AutoPkg's `--report-plist` instead of from
`git status` before and after it? If so, the full passes can run
concurrently in one working tree, with no git worktrees, and the PRs can be
opened one after the other once they're done.

The harness, [`run_cases.py`](run_cases.py), uses the tests' pieces: the
vendor server and installers of [`tests/macos.py`](../../tests/macos.py), the
fixture recipes of [`tests/fixtures/recipes`](../../tests/fixtures/recipes),
the S3Uploader shim with a folder as the bucket, and the installed AutoPkg.
It makes 8 overrides: 6 flat packages (`Tool1`–`Tool6`), an app in a disk
image (`App1`), and the same with MunkiImporter's `extract_icon` (`AppIcon`).
Each case starts from a clean tree, an empty cache and bucket, and
`catalogs/all` built, as `Runner.run` does.

```bash
uv sync
.venv/bin/python -I experiments/parallel-runs/run_cases.py [sequential] [concurrent] [failures]
```

`ROUNDS` (default 3) sets how many concurrent rounds run. Everything lands in
`work/`, with the details in `work/results.json`. No network.

For each run, the harness compares the files that changed under
`munki_repo/` (catalogs aside) with the paths the run's report names:
MunkiImporter's row gives `pkginfo_path`, `pkg_repo_path` and
`icon_repo_path`. S3Uploader's row names only bucket keys (`name`,
`version`, `location`, `status`).

## Results (AutoPkg 2.9.0, 2026-12-21)

| Case | Runs | Files changed | Named by no report | Named by two reports | pkginfo at its hash key, in the bucket |
|---|---|---|---|---|---|
| sequential | 8 ok | 9 new (8 pkginfo, 1 icon) | none | none | 8 of 8 |
| concurrent, 8 at once, uploads slowed by 2 s so they overlap; 8 rounds over two runs | 8 ok each round | 9 new each round | none | none | 8 of 8 each round |
| failures, 8 at once | 5 ok, 3 failed | 10 new | the killed run's 2 files | none | the 5 ok |

No existing file was ever modified or deleted: MunkiImporter only creates
files, and S3Uploader rewrites only the pkginfo MunkiImporter just created
(and deletes the local installer once it's in the bucket).

The three failures:

- **The download isn't a package** (`Tool1`): MunkiImporter fails before
  writing anything. Nothing in the repo, nothing in the report.
- **The bucket is unreachable** (`Tool2`): the run fails in S3Uploader,
  **and its report still has MunkiImporter's row.** It names the pkginfo
  (left with the unhashed location) and the local installer, so the run's
  own files can be deleted precisely.
- **The run is killed** after MunkiImporter (`Tool3`, `SIGKILL` while the
  uploader waits): AutoPkg writes an empty report when it starts and the
  full one only at the end, so the report names nothing. Its pkginfo and
  installer stay in the tree, named by no report.

## What it means for the runner

Reports are enough to attribute every file of a run that finishes, whether
it succeeds or fails. A run that dies leaves files no report names, so the
end of a parallel run needs a sweep: after every recipe is done, discard
whatever `git status` shows under `munki_repo/` that no successful run
claims. That's safe because `Runner.run` refuses to start with local changes
in the tree.

The download-state file isn't AutoPkg's: the runner writes it, so it knows
its path.

The library's own tests then found one race this harness was lucky to
miss: AutoPkg 2.9 creates `CACHE_DIR` without `exist_ok`, so runs that start
together on a fresh runner can fail with `FileExistsError`. The runner
creates it first ([docs/design.md](../../docs/design.md#experiment-parallel-runs)).

Not tested here: two recipes importing the same `name` and version at once.
MunkiImporter picks a free file name (`__1`, `__2`, …) by checking the disk
and then writing (`munkirepolibs/AutoPkgLib.py`), so two concurrent imports
could race for it. One app per recipe, as in a
customer repo, avoids it. Timings above aren't a benchmark: the concurrent
rounds add a 2 s wait to every upload.
