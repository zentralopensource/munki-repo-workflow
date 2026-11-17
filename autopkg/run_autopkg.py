#!/usr/bin/env python3
"""Two-pass AutoPkg run with a cache rebuilt from git (prototype).

For each recipe (override name, e.g. Firefox.munki):

1. Restore: for downloads missing from the AutoPkg cache, rebuild them from
   the newest entry in autopkg/download-state/<recipe id>/ as an empty
   sparse file plus the two headers AutoPkg compares (ETag, Last-Modified),
   written both as a minimal .info.json (AutoPkg 3.x) and as xattrs (2.9).
   A real file is never replaced.
2. Check pass: `autopkg run --check -k DOWNLOAD_MISSING_FILE=false`.
   Unchanged downloads get a 304 and stop here.
3. Full pass, only for changed recipes: `autopkg run --post <S3Uploader>`.
   Placeholders still in the recipe's cache (0 allocated blocks) are removed
   first, so AutoPkg downloads them for real instead of reading zeros.
4. On import: add a new download-state entry (add-only, never edited), then
   commit the pkginfo, icon and state changes on a branch
   autopkg/<Name>-<version>, one per app and version.
   On failure: discard every change the recipe made (pkginfo, state, local
   installer copies), and forget the recipe's downloads. Nothing is
   committed.

Invariant: the AutoPkg cache never remembers a download whose full pass
didn't finish. Otherwise the next check pass would call it "unchanged" and
the update would be lost. A marker file written before each full pass covers
a run that is killed mid-way: the next run sees the marker and forgets the
downloads first.

Branches stay local; pushing them and opening the PRs is not part of this
prototype.

    autopkg/run_autopkg.py --prefs autopkg/autopkg-prefs.plist dockutil.munki Shottr.munki
"""
import argparse
import datetime
import glob
import hashlib
import json
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

POST = "com.zentral.autopkg.SharedProcessors/S3Uploader"
XATTRS = (("ETag", "com.github.autopkg.etag"), ("Last-Modified", "com.github.autopkg.last-modified"))
STATE_SCHEMA = "com.zentral.autopkg.download/v1"
PENDING_MARKER = ".com.zentral.autopkg.full-pass-pending"


def log(msg):
    print(msg, flush=True)


def sh(cmd, check=True, **kw):
    p = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if check and p.returncode != 0:
        raise RuntimeError(f"{shlex.join(cmd)} failed: {p.stderr.strip() or p.stdout.strip()}")
    return p


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def is_placeholder(path):
    st = os.stat(path)
    return st.st_size > 0 and st.st_blocks == 0


class Runner:
    def __init__(self, args):
        self.args = args
        self.autopkg = shlex.split(args.autopkg)
        with open(args.prefs, "rb") as f:
            self.prefs = plistlib.load(f)
        self.munki_repo = self.prefs["MUNKI_REPO"]
        self.cache_dir = os.path.expanduser(self.prefs.get("CACHE_DIR", "~/Library/AutoPkg/Cache"))
        self.override_dirs = [os.path.expanduser(d) for d in self.prefs.get("RECIPE_OVERRIDE_DIRS", [])]
        self.repo_root = sh(["git", "-C", self.munki_repo, "rev-parse", "--show-toplevel"]).stdout.strip()
        self.state_dir = os.path.join(self.repo_root, args.state_dir)
        self.tracked = [os.path.relpath(self.munki_repo, self.repo_root), args.state_dir]
        self.base = sh(self.git("rev-parse", "--abbrev-ref", "HEAD")).stdout.strip()
        self.results = []

    # --- helpers -----------------------------------------------------------

    def git(self, *args):
        return ["git", "-C", self.repo_root, *args]

    def recipe_identifier(self, name):
        for d in self.override_dirs:
            for ext in (".recipe", ".recipe.plist"):
                path = os.path.join(d, name + ext)
                if os.path.isfile(path):
                    with open(path, "rb") as f:
                        return plistlib.load(f)["Identifier"]
        raise RuntimeError(f"No override named {name} in {self.override_dirs}")

    def downloads_dir(self, recipe_id):
        return os.path.join(self.cache_dir, recipe_id, "downloads")

    def download_files(self, recipe_id):
        return sorted(p for p in glob.glob(os.path.join(self.downloads_dir(recipe_id), "*"))
                      if os.path.isfile(p) and not p.endswith(".info.json")
                      and not os.path.basename(p).startswith("tmp"))

    def forget_downloads(self, recipe_id):
        """Drop the recipe's cached downloads, so the next check pass sees them as new."""
        shutil.rmtree(self.downloads_dir(recipe_id), ignore_errors=True)

    def marker(self, recipe_id):
        return os.path.join(self.cache_dir, recipe_id, PENDING_MARKER)

    def autopkg_run(self, name, *extra):
        fd, report = tempfile.mkstemp(suffix=".plist")
        os.close(fd)
        os.unlink(report)
        cmd = self.autopkg + ["run", "-v", name, "--prefs", self.args.prefs, "--report-plist", report, *extra]
        for kv in self.args.key or []:
            cmd += ["-k", kv]
        p = sh(cmd, check=False)
        rep = {}
        if os.path.exists(report):
            with open(report, "rb") as f:
                rep = plistlib.load(f)
            os.unlink(report)
        failures = [f.get("message", "").strip().splitlines()[-1] for f in rep.get("failures", [])]
        if p.returncode != 0 and not failures:
            failures = [(p.stderr or p.stdout).strip().splitlines()[-1] if (p.stderr or p.stdout).strip() else f"exit {p.returncode}"]
        summary = rep.get("summary_results", {})
        rows = lambda key: summary.get(key, {}).get("data_rows", [])  # noqa: E731
        return dict(rc=p.returncode, failures=failures,
                    downloads=[r["download_path"] for r in rows("url_downloader_summary_result")],
                    imported=rows("munki_importer_summary_result"),
                    uploaded=rows("s3_uploader_summary_result"))

    def worktree_changes(self):
        """Paths under the tracked areas that differ from HEAD (incl. untracked)."""
        p = sh(self.git("status", "--porcelain", "-uall", "--", *self.tracked))
        return {line[3:].strip('"') for line in p.stdout.splitlines()}

    # --- 1. restore --------------------------------------------------------

    def newest_entries(self, recipe_id):
        newest = {}
        for path in glob.glob(os.path.join(self.state_dir, recipe_id, "*.json")):
            with open(path) as f:
                entry = json.load(f)
            if entry.get("schema") != STATE_SCHEMA:
                continue
            key = entry["file_name"]
            if key not in newest or entry["recorded_at"] > newest[key]["recorded_at"]:
                newest[key] = entry
        return list(newest.values())

    def restore(self, recipe_id):
        restored = []
        for entry in self.newest_entries(recipe_id):
            path = os.path.join(self.downloads_dir(recipe_id), entry["file_name"])
            if os.path.exists(path):
                continue  # never replace a real file (or an existing placeholder)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.truncate(entry["file_size"])
            headers = {h: entry[k] for h, k in (("ETag", "etag"), ("Last-Modified", "last_modified")) if entry.get(k)}
            with open(path + ".info.json", "w") as f:
                json.dump({"http_headers": headers}, f)
            for header, xattr_name in XATTRS:
                if header in headers:
                    sh(["xattr", "-w", xattr_name, headers[header], path])
            restored.append(entry["file_name"])
        return restored

    # --- 4. save -----------------------------------------------------------

    def read_headers(self, path):
        info = path + ".info.json"
        if os.path.exists(info):
            with open(info) as f:
                headers = json.load(f).get("http_headers", {})
            return headers.get("ETag", ""), headers.get("Last-Modified", "")
        values = []
        for _, xattr_name in XATTRS:
            p = sh(["xattr", "-p", xattr_name, path], check=False)
            values.append(p.stdout.strip() if p.returncode == 0 else "")
        return tuple(values)

    def save_state(self, recipe_id, download_paths):
        saved = []
        for path in download_paths:
            if not os.path.isfile(path) or is_placeholder(path):
                continue
            etag, last_modified = self.read_headers(path)
            if not (etag or last_modified):
                continue  # nothing AutoPkg could compare; a restore would not help
            now = datetime.datetime.now(datetime.UTC)
            sha = sha256_file(path)
            entry = {
                "schema": STATE_SCHEMA,
                "recorded_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "file_name": os.path.basename(path),
                "file_size": os.path.getsize(path),
                "sha256": sha,
                "etag": etag,
                "last_modified": last_modified,
            }
            out = os.path.join(self.state_dir, recipe_id, f"{now.strftime('%Y%m%dT%H%M%SZ')}-{sha[:12]}.json")
            os.makedirs(os.path.dirname(out), exist_ok=True)
            with open(out, "w") as f:
                json.dump(entry, f, indent=2)
                f.write("\n")
            saved.append(os.path.relpath(out, self.repo_root))
        return saved

    # --- discard / commit --------------------------------------------------

    def discard(self, before):
        for rel in sorted(self.worktree_changes() - before):
            path = os.path.join(self.repo_root, rel)
            tracked = sh(self.git("ls-files", "--error-unmatch", rel), check=False).returncode == 0
            if tracked:
                sh(self.git("checkout", "--", rel))
            elif os.path.isfile(path):
                os.unlink(path)
        pkgs = os.path.join(self.munki_repo, "pkgs")
        for path in glob.glob(os.path.join(pkgs, "**", "*"), recursive=True):
            if os.path.isfile(path) and os.path.basename(path) != ".keep":
                os.unlink(path)

    def commit_branch(self, name, version, paths):
        branch = f"autopkg/{re.sub(r'[^A-Za-z0-9._-]+', '-', name.removesuffix('.munki'))}-{version}"
        # Same app and version as an existing branch: rebuild it, so a re-run
        # replaces the earlier proposal instead of competing with it.
        sh(self.git("checkout", "-q", "-B", branch))
        sh(self.git("add", "-A", "--", *paths))
        sh(self.git("commit", "-q", "-m", f"Update {name.removesuffix('.munki')} to {version}"))
        sh(self.git("checkout", "-q", self.base))
        return branch

    # --- per recipe --------------------------------------------------------

    def run_recipe(self, name):
        r = {"recipe": name}
        self.results.append(r)
        recipe_id = self.recipe_identifier(name)
        if os.path.exists(self.marker(recipe_id)):
            self.forget_downloads(recipe_id)
            os.unlink(self.marker(recipe_id))
            r["forgot_interrupted_download"] = True
        r["restored"] = self.restore(recipe_id)

        check = self.autopkg_run(name, "--check", "-k", "DOWNLOAD_MISSING_FILE=false")
        if check["failures"]:
            r.update(status="check failed", error=check["failures"][0])
            return
        if not check["downloads"]:
            r["status"] = "unchanged"
            return
        r["changed_downloads"] = [os.path.basename(p) for p in check["downloads"]]

        # Guard: never let the full pass read a placeholder.
        for path in self.download_files(recipe_id):
            if is_placeholder(path):
                for p in (path, path + ".info.json"):
                    if os.path.exists(p):
                        os.unlink(p)
                r.setdefault("placeholders_removed", []).append(os.path.basename(path))

        before = self.worktree_changes()
        with open(self.marker(recipe_id), "w"):
            pass
        full = self.autopkg_run(name, "--post", self.args.post)
        if full["failures"]:
            self.discard(before)
            self.forget_downloads(recipe_id)
            os.unlink(self.marker(recipe_id))
            r.update(status="failed, changes discarded, downloads forgotten", error=full["failures"][0])
            return
        if not full["imported"]:
            self.discard(before)
            os.unlink(self.marker(recipe_id))
            r["status"] = "changed, nothing imported"  # state left as is: see design doc
            return

        r["uploaded"] = [u.get("status") for u in full["uploaded"]]
        downloads = check["downloads"] + [p for p in self.download_files(recipe_id) if p not in check["downloads"]]
        r["state_saved"] = self.save_state(recipe_id, downloads)
        version = full["imported"][0].get("version", "unknown")
        paths = sorted(self.worktree_changes() - before)
        if self.args.no_git:
            r.update(status="imported (not committed)", paths=paths)
        else:
            r.update(status="imported", version=version, paths=paths, branch=self.commit_branch(name, version, paths))
        # Only now is the import safely recorded (on a branch); until here a
        # crash leaves the marker and the next run starts this recipe over.
        os.unlink(self.marker(recipe_id))

    def run(self, names):
        if self.worktree_changes():
            raise SystemExit(f"Uncommitted changes under {self.tracked}; refusing to run.")
        sh(["/usr/local/munki/makecatalogs", "-s", self.munki_repo])
        for name in names:
            log(f"--- {name}")
            try:
                self.run_recipe(name)
            except Exception as e:  # keep going with the other recipes
                self.results[-1].update(status="wrapper error", error=str(e))
                sh(self.git("checkout", "-q", self.base), check=False)
            log("    " + json.dumps(self.results[-1]))
        return self.results


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("recipes", nargs="+", help="override names, e.g. Firefox.munki")
    ap.add_argument("--prefs", required=True, help="AutoPkg prefs plist (MUNKI_REPO, CACHE_DIR, …)")
    ap.add_argument("--autopkg", default=os.environ.get("AUTOPKG", "autopkg"), help="AutoPkg command")
    ap.add_argument("--post", default=POST, help="post-processor run after each full pass")
    ap.add_argument("--state-dir", default="autopkg/download-state", help="relative to the git root")
    ap.add_argument("-k", "--key", action="append", help="extra -k KEY=VALUE for every AutoPkg run")
    ap.add_argument("--no-git", action="store_true", help="don't create branches/commits")
    ap.add_argument("--report", help="write the results as JSON here")
    args = ap.parse_args()
    results = Runner(args).run(args.recipes)
    if args.report:
        with open(args.report, "w") as f:
            json.dump(results, f, indent=1)
    sys.exit(1 if any(r["status"] in ("check failed", "wrapper error") or r["status"].startswith("failed")
                      for r in results) else 0)


if __name__ == "__main__":
    main()
