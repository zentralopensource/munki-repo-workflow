"""Scenarios for `munki-repo-workflow autopkg run` in a throwaway customer repo.

Uses two small real downloads (dockutil.munki ~1 MB, Shottr.munki ~2.6 MB),
the fixture overrides, the S3Uploader post-processor with a local folder as
the bucket, and a curl wrapper that logs every transfer. Branches stay
local (--no-pr).

    AUTOPKG=/usr/local/bin/autopkg python3 -I experiments/autopkg-wrapper/run_scenarios.py

AUTOPKG can also be AutoPkg 3.0 from source:
"<venv>/bin/python -E -s <autopkg-3.0.0>/Code/autopkg".

Recipe repos: `autopkg setup` adds or updates the fixtures' parent repos
(network).
"""
import glob
import json
import os
import plistlib
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
W = os.environ.get("WORKDIR") or os.path.join(HERE, "work")
REPO = os.path.join(W, "repo")
CACHE = os.path.join(W, "cache")
BUCKET = os.path.join(W, "bucket")
CURL_LOG = os.path.join(W, "curl.log")
PREFS = os.path.join(W, "prefs.plist")
FIXTURES = os.path.join(ROOT, "experiments", "fixtures", "RecipeOverrides")
PARENT_REPOS = ["jessepeterson-recipes", "jleggat-recipes", "haircut-recipes"]
RECIPES = ["dockutil.munki", "Shottr.munki"]
CLI = os.environ.get("MUNKI_REPO_WORKFLOW_CLI") or os.path.join(ROOT, ".venv", "bin", "munki-repo-workflow")
# GIT_CONFIG_*: nothing from the developer's own git setup (commit signing, hooks)
ENV = dict(os.environ, AUTOPKG_RECIPE_MAP_PATH=os.path.join(W, "recipe_map.json"), GIT_CONFIG_GLOBAL=os.devnull,
           GIT_CONFIG_NOSYSTEM="1")


def sh(cmd, cwd=None, check=True):
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, env=ENV)
    if check and p.returncode != 0:
        raise RuntimeError(f"{cmd}: {p.stderr or p.stdout}")
    return p


def git(*args, check=True):
    return sh(["git", "-C", REPO, *args], check=check)


def setup():
    shutil.rmtree(W, ignore_errors=True)
    for d in ("munki_repo/pkgs", "munki_repo/pkgsinfo", "munki_repo/icons", "autopkg/download-state",
              "autopkg/RecipeOverrides"):
        os.makedirs(os.path.join(REPO, d))
        open(os.path.join(REPO, d, ".keep"), "w").close()
    for name in RECIPES:
        shutil.copy(os.path.join(FIXTURES, name + ".recipe"), os.path.join(REPO, "autopkg/RecipeOverrides"))
    with open(os.path.join(REPO, "autopkg/repos.txt"), "w") as f:
        f.write("\n".join(PARENT_REPOS) + "\n")
    os.makedirs(BUCKET)
    write_config(os.path.join(REPO, "munki-repo-workflow.toml"), f"file://{BUCKET}")
    with open(os.path.join(REPO, ".gitignore"), "w") as f:  # as in a customer repo
        f.write("munki_repo/catalogs/\nmunki_repo/pkgs/*\n!munki_repo/pkgs/.keep\n"
                "munki_repo/icons/_icon_hashes.plist\n")
    git("init", "-q", "-b", "main")
    git("add", "-A")
    git("-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-q", "-m", "init")
    git("config", "user.name", "test")
    git("config", "user.email", "test@example.com")
    with open(os.path.join(W, "curl-logged"), "w") as f:
        f.write(f'#!/bin/zsh\nexec /usr/bin/curl -w "%output{{>>{CURL_LOG}}}%{{http_code}}\\t%{{size_download}}\\t%{{url_effective}}\\n" "$@"\n')
    os.chmod(os.path.join(W, "curl-logged"), 0o755)
    sh([CLI, "autopkg", "setup", "--prefs", PREFS, "--cache-dir", CACHE, "--autopkg", autopkg_cmd()], cwd=REPO)
    with open(PREFS, "rb") as f:
        prefs = plistlib.load(f)
    prefs["CURL_PATH"] = os.path.join(W, "curl-logged")
    with open(PREFS, "wb") as f:
        plistlib.dump(prefs, f)


def autopkg_cmd():
    return os.environ.get("AUTOPKG") or "/usr/local/bin/autopkg"


def write_config(path, url):
    if not os.path.isabs(path):
        path = os.path.join(W, path)
    with open(path, "w") as f:
        f.write(f'schema = "com.zentral.munki.config/v1"\n[bucket]\nurl = "{url}"\n')
    return path


def wrapper(*recipes, extra=()):
    open(CURL_LOG, "w").close()
    report = os.path.join(W, "report.json")
    if os.path.exists(report):
        os.unlink(report)
    cmd = [CLI, "autopkg", "run", "--prefs", PREFS, "--autopkg", autopkg_cmd(), "--no-pr", "--no-notify",
           "--report", report, *extra, *recipes]
    p = sh(cmd, cwd=REPO, check=False)
    results = (json.load(open(report))["results"] if os.path.exists(report)
               else [{"status": "no report", "error": p.stderr[-500:]}])
    transfers = [l.rstrip("\n").split("\t") for l in open(CURL_LOG) if "api.github.com" not in l]
    installer_bytes = sum(int(t[1]) for t in transfers if t[0] == "200" and int(t[1]) > 100_000)
    return dict(rc=p.returncode, results=results, transfers=[(t[0], int(t[1]), t[2][:70]) for t in transfers],
                installer_bytes=installer_bytes)


def snapshot():
    branches = git("branch", "--format=%(refname:short)").stdout.split()
    status = git("status", "--porcelain", "-uall").stdout.strip()
    local_pkgs = [p for p in glob.glob(os.path.join(REPO, "munki_repo", "pkgs", "**", "*"), recursive=True)
                  if os.path.isfile(p) and not p.endswith(".keep")]
    bucket = sorted(os.path.relpath(p, BUCKET) for p in glob.glob(os.path.join(BUCKET, "**", "*"), recursive=True)
                    if os.path.isfile(p))
    state = sorted(os.path.relpath(p, os.path.join(REPO, "autopkg", "download-state"))
                   for p in glob.glob(os.path.join(REPO, "autopkg", "download-state", "*", "*.json")))
    return dict(head=git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), branches=branches,
                worktree_clean=not status, status=status, local_pkgs=local_pkgs, bucket=bucket, state_on_main=state)


def report(title, run):
    snap = snapshot()
    print(f"\n=== {title}: wrapper rc={run['rc']}, installer bytes downloaded={run['installer_bytes']}")
    for r in run["results"]:
        keep = {k: r[k] for k in ("recipe", "status", "restored", "changed_downloads", "uploaded", "branch", "error",
                                 "notes") if r.get(k)}
        state = [os.path.basename(p) for p in r.get("paths", []) if "download-state" in p]
        if state:
            keep["state_saved"] = state
        print("   ", json.dumps(keep))
    for t in run["transfers"]:
        print("    curl:", *t)
    print(f"    git: on {snap['head']}, branches={snap['branches']}, worktree clean={snap['worktree_clean']}"
          + (f" ({snap['status']})" if snap["status"] else ""))
    print(f"    local pkgs/={snap['local_pkgs'] or 'empty'}; bucket objects={len(snap['bucket'])}; state files on main={len(snap['state_on_main'])}")
    return dict(title=title, run=run, snapshot=snap)


def main():
    setup()
    out = []
    out.append(report("S1 cold runner, no state", wrapper(*RECIPES)))

    branches = [b for b in snapshot()["branches"] if b.startswith("autopkg/")]
    for b in reversed(branches):  # merge order doesn't matter
        git("merge", "-q", "--no-ff", "-m", f"Merge {b}", b)
        git("branch", "-q", "-d", b)
    out.append(report("S2 PRs merged (reverse order)", {"rc": 0, "results": [], "transfers": [], "installer_bytes": 0}))

    out.append(report("S3 Mac mini: real cache kept", wrapper(*RECIPES)))

    shutil.rmtree(CACHE)
    out.append(report("S4 ephemeral runner: cache rebuilt from git", wrapper(*RECIPES)))

    # The vendor's ETag changed but the bytes didn't (or we lost track):
    # a newer state entry with a stale ETag on main.
    [d] = glob.glob(os.path.join(REPO, "autopkg", "download-state", "local.munki.dockutil"))
    [entry_path] = glob.glob(os.path.join(d, "*.json"))
    entry = json.load(open(entry_path))
    entry.update(recorded_at="2099-01-01T00:00:00Z", etag='"stale"', last_modified="Mon, 01 Jan 2001 00:00:00 GMT")
    json.dump(entry, open(os.path.join(d, "20990101T000000Z-stale.json"), "w"))
    git("add", "-A")
    git("commit", "-q", "-m", "stale dockutil state")
    shutil.rmtree(CACHE)
    out.append(report("S5 stale state: download changes, same installer", wrapper("dockutil.munki")))

    # Shottr as if its PR had been rejected: no pkginfo, no state on main.
    for p in glob.glob(os.path.join(REPO, "munki_repo", "pkgsinfo", "**", "Shottr*.plist"), recursive=True):
        os.unlink(p)
    shutil.rmtree(os.path.join(REPO, "autopkg", "download-state", "local.munki.Shottr"))
    git("add", "-A")
    git("commit", "-q", "-m", "drop Shottr")
    shutil.rmtree(CACHE)
    out.append(report("S6 upload fails: changes discarded",
                      wrapper("Shottr.munki", extra=["-k", "MUNKI_REPO_WORKFLOW_CONFIG="
                                                     + write_config("bad.toml", "file:///nonexistent-bucket")])))

    out.append(report("S7 re-run after the failure", wrapper("Shottr.munki")))

    out.append(s8())

    json.dump(out, open(os.path.join(W, "scenarios.json"), "w"), indent=1)


def s8():
    # A run killed during Shottr's full pass leaves the marker behind, with the
    # new download already in the cache. (Shottr rather than dockutil: no
    # GitHub API calls, so no rate limit.)
    wrapper("Shottr.munki")  # make sure the cache holds a real download
    git("branch", "-q", "-D", "autopkg/Shottr-1.10.0", check=False)
    os.makedirs(os.path.join(CACHE, "local.munki.Shottr"), exist_ok=True)
    open(os.path.join(CACHE, "local.munki.Shottr", ".com.zentral.autopkg.full-pass-pending"), "w").close()
    return report("S8 after an interrupted run", wrapper("Shottr.munki"))


if __name__ == "__main__":
    main()
