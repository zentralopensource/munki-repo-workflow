"""Can full AutoPkg runs share one Munki repo, with each recipe's files found
from AutoPkg's report instead of from `git status`?

For every run, the harness compares the files that changed under munki_repo/
with the paths the --report-plist names (MunkiImporter's and S3Uploader's
summary rows), and checks the bucket. Cases:

    sequential   each recipe alone, one after the other
    concurrent   all recipes at once on the same repo, ROUNDS times
    failures     concurrent, with a download that isn't a package, an
                 unreachable bucket, and a run killed after MunkiImporter

The pieces are the library's own test ones: the vendor server and installers
of tests/macos.py, the fixture recipes of tests/fixtures/recipes, the
S3Uploader shim with a folder as the bucket, and the installed AutoPkg.

    uv sync
    .venv/bin/python -I experiments/parallel-runs/run_cases.py [case ...]

Everything lands in work/ (or $WORKDIR); results in work/results.json.
"""

import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(ROOT, "tests"))
sys.path.insert(0, os.path.join(ROOT, "src"))

import macos  # noqa: E402

from munki_repo_workflow import autopkg  # noqa: E402
from munki_repo_workflow import config as config_mod  # noqa: E402

W = os.environ.get("WORKDIR") or os.path.join(HERE, "work")
ROUNDS = int(os.environ.get("ROUNDS", "3"))
POST = autopkg.POST
CLI = os.path.join(ROOT, ".venv", "bin", "munki-repo-workflow")
TOOLS = [f"Tool{i}" for i in range(1, 7)]  # flat packages
APPS = ["App1", "AppIcon"]  # apps in disk images; AppIcon's recipe extracts the icon


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True).stdout


def sh(*cmd):
    p = subprocess.run([str(c) for c in cmd], capture_output=True, text=True)
    if p.returncode:
        raise RuntimeError(f"{cmd[0]} failed: {(p.stderr or p.stdout).strip()}")
    return p.stdout


# --- installers ------------------------------------------------------------------

def icon_app_dmg(folder, name, version):
    """Like macos.Installers.app_dmg, with an icon, for MunkiImporter's extract_icon."""
    src = os.path.join(folder, f"src-{name}-{version}")
    contents = os.path.join(src, f"{name}.app", "Contents")
    os.makedirs(os.path.join(contents, "MacOS"))
    os.makedirs(os.path.join(contents, "Resources"))
    exe = os.path.join(contents, "MacOS", name)
    with open(exe, "w") as f:
        f.write("#!/bin/sh\nexit 0\n")
    os.chmod(exe, 0o755)
    shutil.copy("/System/Applications/Calculator.app/Contents/Resources/AppIcon.icns",
                os.path.join(contents, "Resources", "AppIcon.icns"))
    with open(os.path.join(contents, "Info.plist"), "wb") as f:
        plistlib.dump({"CFBundleExecutable": name, "CFBundleIdentifier": f"com.example.{name.lower()}",
                       "CFBundleName": name, "CFBundlePackageType": "APPL", "CFBundleIconFile": "AppIcon",
                       "CFBundleShortVersionString": version, "CFBundleVersion": version,
                       "LSMinimumSystemVersion": "13.0"}, f)
    out = os.path.join(folder, f"{name}-{version}.dmg")
    sh("hdiutil", "create", "-quiet", "-srcfolder", src, "-volname", name, "-format", "UDZO", "-ov", out)
    with open(out, "rb") as f:
        return f.read()


# --- the customer repo -----------------------------------------------------------

class Repo:
    def __init__(self, base, vendor, installers):
        self.base, self.vendor, self.installers = base, vendor, installers
        self.root = os.path.join(base, "customer")
        self.repo = os.path.join(self.root, "munki_repo")
        self.bucket = os.path.join(base, "bucket")
        self.cache = os.path.join(base, "cache")
        self.prefs = os.path.join(base, "prefs.plist")
        os.environ["GIT_CONFIG_GLOBAL"] = os.devnull
        os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
        os.environ.pop(config_mod.CONFIG_ENV, None)
        os.makedirs(self.bucket)
        git(base, "init", "-q", "-b", "main", self.root)
        git(self.root, "config", "user.name", "Test")
        git(self.root, "config", "user.email", "test@example.com")
        self.config_path = os.path.join(self.root, config_mod.CONFIG_NAME)
        with open(self.config_path, "w") as f:
            f.write(f'schema = "com.zentral.munki.config/v1"\n[bucket]\nurl = "file://{self.bucket}"\n'
                    '[lifecycle]\ncatalogs = ["production", "testing"]\nrollout_delay_days = 7\n')
        with open(os.path.join(self.root, ".gitignore"), "w") as f:
            f.write("munki_repo/pkgs/\nmunki_repo/catalogs/\n")
        for d in ("munki_repo/pkgsinfo", "munki_repo/icons", "autopkg/RecipeOverrides", "autopkg/download-state"):
            os.makedirs(os.path.join(self.root, d))
            open(os.path.join(self.root, d, ".keep"), "w").close()
        shutil.copytree(os.path.join(ROOT, "tests", "fixtures", "recipes"),
                        os.path.join(self.root, "autopkg", "recipes"))
        # AppIcon: the App recipe, with MunkiImporter extracting the icon
        src = os.path.join(self.root, "autopkg", "recipes", "App.munki.recipe.yaml")
        text = open(src).read().replace("com.zentral.test.munki.App", "com.zentral.test.munki.AppIcon")
        text = text.replace("repo_subdirectory: '%MUNKI_REPO_SUBDIR%'",
                            "repo_subdirectory: '%MUNKI_REPO_SUBDIR%'\n      extract_icon: true")
        assert "extract_icon: true" in text
        with open(os.path.join(self.root, "autopkg", "recipes", "AppIcon.munki.recipe.yaml"), "w") as f:
            f.write(text)
        self.commit("repo")
        self.config = config_mod.load(self.config_path)
        autopkg.setup(self.config, self.prefs, [macos.AUTOPKG], cache_dir=self.cache,
                      repo_dir=os.path.join(base, "repos"), log=lambda m: None)
        for name in TOOLS:
            self.add("Tool.munki", name, "pkg")
        self.add("App.munki", "App1", "dmg")
        self.add("AppIcon.munki", "AppIcon", "dmg")
        self.commit("overrides")

    def commit(self, message):
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", message)

    def ap(self, *keys):
        return autopkg.AutoPkg([macos.AUTOPKG], self.prefs, keys)

    def add(self, parent, name, kind):
        """An override of `parent` named `name`.munki, downloading `name`.`kind` from the vendor."""
        rc, out = self.ap().command("make-override", parent, "-n", f"{name}.munki")
        assert rc == 0, out
        path = os.path.join(self.root, "autopkg", "RecipeOverrides", f"{name}.munki.recipe")
        with open(path, "rb") as f:
            data = plistlib.load(f)
        data["Input"]["NAME"] = name
        data["Input"]["DOWNLOAD_URL"] = self.vendor.url(f"{name}.{kind}")
        with open(path, "wb") as f:
            plistlib.dump(data, f)

    def publish(self, name, version, data=None):
        if data is None:
            if name.startswith("Tool"):
                data = open(self.installers.pkg(name, version), "rb").read()
            elif name == "AppIcon":
                data = icon_app_dmg(tempfile.mkdtemp(dir=self.base), name, version)
            else:
                data = open(self.installers.app_dmg(name, version), "rb").read()
        self.vendor.publish(f"{name}.{'pkg' if name.startswith('Tool') else 'dmg'}", data)

    def snapshot(self):
        """Every file under munki_repo/ but catalogs/: path -> (size, mtime_ns)."""
        out = {}
        for d, _, files in os.walk(self.repo):
            if os.path.relpath(d, self.repo).split(os.sep)[0] == "catalogs":
                continue
            for f in files:
                p = os.path.join(d, f)
                st = os.stat(p)
                out[os.path.relpath(p, self.root)] = (st.st_size, st.st_mtime_ns)
        return out

    def bucket_objects(self):
        return sorted(os.path.relpath(os.path.join(d, f), self.bucket)
                      for d, _, files in os.walk(self.bucket) for f in files)

    def reset(self):
        """Back to the committed state, with an empty cache and bucket, and catalogs/all built."""
        git(self.root, "reset", "-q", "--hard")
        git(self.root, "clean", "-q", "-fdx", "munki_repo")
        shutil.rmtree(self.cache, ignore_errors=True)
        shutil.rmtree(self.bucket)
        os.makedirs(self.bucket)
        from munki_repo_workflow import catalogs
        catalogs.build(self.repo, log=lambda m: None, icons=False)


# --- one run, and what its report claims -----------------------------------------

def claimed(report):
    """The repo paths (relative to the customer root) a run's report names."""
    paths = set()
    for row in report.imported:
        for key, sub in (("pkginfo_path", "pkgsinfo"), ("pkg_repo_path", "pkgs"), ("icon_repo_path", "icons")):
            if row.get(key):
                paths.add(os.path.join("munki_repo", sub, row[key]))
    return paths  # S3Uploader's row names bucket keys only: name, version, location, status


def run_one(name, keys=()):
    t = time.time()
    r = REPO.ap(*keys).run(f"{name}.munki", "--post", POST)
    return {"name": name, "rc": r.rc, "seconds": round(time.time() - t, 1), "failures": r.failures,
            "imported": r.imported, "uploaded": r.uploaded, "claimed": sorted(claimed(r))}


def changed(before, after):
    new = sorted(set(after) - set(before))
    modified = sorted(p for p in set(after) & set(before) if after[p] != before[p])
    deleted = sorted(set(before) - set(after))
    return new, modified, deleted


def check_pkginfo(path):
    with open(os.path.join(REPO.root, path), "rb") as f:
        info = plistlib.load(f)
    loc = info.get("installer_item_location", "")
    parts = loc.split("/")
    hashed = len(parts) >= 3 and len(parts[-2]) == 64
    in_bucket = os.path.exists(os.path.join(REPO.bucket, "pkgs", loc))
    return {"name": info.get("name"), "location": loc, "hash_key": hashed, "in_bucket": in_bucket}


def run_batch(names, concurrent, keys_for=lambda n: ()):
    REPO.reset()
    for n in names:
        REPO.publish(n, "1.0")
    before = REPO.snapshot()
    t = time.time()
    results = {}
    if concurrent:
        threads = []
        for n in names:
            th = threading.Thread(target=lambda n=n: results.__setitem__(n, run_one(n, keys_for(n))))
            th.start()
            threads.append(th)
        for th in threads:
            th.join()
    else:
        for n in names:
            results[n] = run_one(n, keys_for(n))
    wall = round(time.time() - t, 1)
    after = REPO.snapshot()
    new, modified, deleted = changed(before, after)
    all_claimed = set().union(*(set(r["claimed"]) for r in results.values()))
    overlaps = [(a, b) for a in names for b in names if a < b
                and set(results[a]["claimed"]) & set(results[b]["claimed"])]
    pkginfos = {}
    for n, r in results.items():
        for p in r["claimed"]:
            if "/pkgsinfo/" in p and os.path.exists(os.path.join(REPO.root, p)):
                pkginfos[p] = check_pkginfo(p) | {"recipe": n}
    return {"concurrent": concurrent, "wall_seconds": wall, "runs": results,
            "new": new, "modified": modified, "deleted": deleted,
            "unclaimed": sorted(set(new + modified) - all_claimed),
            "claimed_but_absent": sorted(p for p in all_claimed if p not in after),
            "overlaps": overlaps, "pkginfos": pkginfos, "bucket": REPO.bucket_objects()}


def summarize(label, b):
    ok = [n for n, r in b["runs"].items() if r["rc"] == 0]
    bad = {n: r["failures"] for n, r in b["runs"].items() if r["rc"] != 0}
    wrong = {p: v for p, v in b["pkginfos"].items()
             if not (v["hash_key"] and v["in_bucket"] and v["name"] == v["recipe"])}
    print(f"\n== {label}: {b['wall_seconds'] or '-'} s, {len(ok)} ok, {len(bad)} failed")
    for n, f in bad.items():
        print(f"   failed {n}: {f[0][:160] if f else '?'}")
    print(f"   new {len(b['new'])}, modified {len(b['modified'])}, deleted {len(b['deleted'])}, "
          f"bucket objects {len(b['bucket'])}")
    print(f"   unclaimed: {b['unclaimed'] or 'none'}")
    absent = [p for p in b["claimed_but_absent"] if not p.startswith("munki_repo/pkgs/")]
    print(f"   claimed but absent: {absent or 'none'} (installers aside: the uploader deletes them)")
    print(f"   overlapping claims: {b['overlaps'] or 'none'}; pkginfo problems: {wrong or 'none'}")


# --- cases -------------------------------------------------------------------------

def slow_cli(seconds):
    """A MUNKI_REPO_WORKFLOW_CLI that waits before uploading, so that runs overlap."""
    path = os.path.join(REPO.base, f"slow-cli-{seconds}.sh")
    with open(path, "w") as f:
        f.write(f"#!/bin/sh\nsleep {seconds}\nexec {CLI} \"$@\"\n")
    os.chmod(path, 0o755)
    return path


def case_sequential():
    b = run_batch(TOOLS + APPS, concurrent=False)
    summarize("sequential", b)
    first = next(iter(b["runs"].values()))
    print(f"   report row keys: imported {sorted(first['imported'][0]) if first['imported'] else []}, "
          f"uploaded {sorted(first['uploaded'][0]) if first['uploaded'] else []}")
    return [b]


def case_concurrent():
    out = []
    slow = slow_cli(2)
    for i in range(ROUNDS):
        b = run_batch(TOOLS + APPS, concurrent=True, keys_for=lambda n: (f"MUNKI_REPO_WORKFLOW_CLI={slow}",))
        summarize(f"concurrent, round {i + 1}", b)
        out.append(b)
    return out


def case_failures():
    bad_config = os.path.join(REPO.base, "bad.toml")
    with open(bad_config, "w") as f:
        f.write('schema = "com.zentral.munki.config/v1"\n[bucket]\nurl = "file:///nonexistent-bucket"\n')
    slow = slow_cli(2)
    names = TOOLS + APPS

    def keys_for(n):
        if n == "Tool2":
            return (f"MUNKI_REPO_WORKFLOW_CONFIG={bad_config}",)
        return (f"MUNKI_REPO_WORKFLOW_CLI={slow}",)

    REPO.reset()
    for n in names:
        REPO.publish(n, "1.0")
    REPO.publish("Tool1", "1.0", data=b"<html>Service unavailable</html>")  # not a package
    before = REPO.snapshot()
    results = {}
    threads = [threading.Thread(target=lambda n=n: results.__setitem__(n, run_one(n, keys_for(n))))
               for n in names if n != "Tool3"]
    for th in threads:
        th.start()
    # Tool3: killed while its uploader waits, after MunkiImporter wrote its files
    hang = os.path.join(REPO.base, "hang-cli.sh")
    with open(hang, "w") as f:
        f.write("#!/bin/sh\nsleep 600\n")
    os.chmod(hang, 0o755)
    fd, report = tempfile.mkstemp(suffix=".plist")
    os.close(fd)
    os.unlink(report)
    p = subprocess.Popen([macos.AUTOPKG, "run", "-v", "Tool3.munki", "--prefs", REPO.prefs, "--report-plist", report,
                          "--post", POST, "-k", f"MUNKI_REPO_WORKFLOW_CLI={hang}"],
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
    deadline = time.time() + 120
    while time.time() < deadline and not any("Tool3" in k and "/pkgsinfo/" in k for k in REPO.snapshot()):
        time.sleep(0.5)
    time.sleep(1)
    os.killpg(p.pid, 9)
    p.wait()
    results["Tool3"] = {"name": "Tool3", "rc": p.returncode, "killed": True, "report_written": os.path.exists(report),
                        "failures": ["killed"], "imported": [], "uploaded": [], "claimed": []}
    for th in threads:
        th.join()
    after = REPO.snapshot()
    new, modified, deleted = changed(before, after)
    all_claimed = set().union(*(set(r["claimed"]) for r in results.values()))
    b = {"concurrent": True, "wall_seconds": None, "runs": results, "new": new, "modified": modified,
         "deleted": deleted, "unclaimed": sorted(set(new + modified) - all_claimed),
         "claimed_but_absent": sorted(p for p in all_claimed if p not in after), "overlaps": [],
         "pkginfos": {}, "bucket": REPO.bucket_objects()}
    for n, r in results.items():
        for path in r["claimed"]:
            if "/pkgsinfo/" in path and os.path.exists(os.path.join(REPO.root, path)):
                b["pkginfos"][path] = check_pkginfo(path) | {"recipe": n}
    summarize("failures", b)
    for n in ("Tool1", "Tool2", "Tool3"):
        r = results[n]
        print(f"   {n}: rc {r['rc']}, claimed {r['claimed'] or 'nothing'}"
              + (f", report written: {r['report_written']}" if r.get("killed") else ""))
    return [b]


CASES = {"sequential": case_sequential, "concurrent": case_concurrent, "failures": case_failures}

if __name__ == "__main__":
    wanted = sys.argv[1:] or list(CASES)
    shutil.rmtree(W, ignore_errors=True)
    os.makedirs(W)
    vendor = macos.Vendor()
    installers = macos.Installers(__import__("pathlib").Path(tempfile.mkdtemp(dir=W)))
    REPO = Repo(W, vendor, installers)
    print("AutoPkg", subprocess.run([macos.AUTOPKG, "version"], capture_output=True, text=True).stdout.strip())
    out = {}
    try:
        for c in wanted:
            out[c] = CASES[c]()
    finally:
        vendor.close()
        with open(os.path.join(W, "results.json"), "w") as f:
            json.dump(out, f, indent=1, default=str)
