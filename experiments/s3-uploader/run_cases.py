"""Exercise the S3Uploader post-processor end to end, with no downloads.

Builds small pkgs with pkgbuild, imports them with a local test recipe and
`autopkg run --pkg ... --post .../S3Uploader`, and checks the store, the
pkginfo and the local repo after each case.

    AUTOPKG="/usr/local/bin/autopkg" python3 -I run_cases.py file
    AUTOPKG="<venv>/bin/python -E -s <src>/Code/autopkg" python3 -I run_cases.py s3

The processor is the library's S3Uploader shim, which runs the
munki-repo-workflow CLI: $MUNKI_REPO_WORKFLOW_CLI, default .venv/bin/munki-repo-workflow
in this repo (`uv sync`). Its bucket comes from a config file in the work dir.

Store "file": a local folder stands in for the bucket.
Store "s3": a local S3 server at $S3_ENDPOINT (default http://127.0.0.1:5055,
e.g. `moto_server -p 5055`), bucket munki-test. Dummy credentials.
"""
import glob
import json
import os
import plistlib
import shlex
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(os.path.dirname(HERE))
AUTOPKG = shlex.split(os.environ.get("AUTOPKG", "/usr/local/bin/autopkg"))
STORE = sys.argv[1] if len(sys.argv) > 1 else "file"
LABEL = os.environ.get("LABEL", STORE)
W = os.path.join(os.environ.get("WORKDIR") or os.path.join(HERE, "work"), LABEL)
REPO = os.path.join(W, "munki_repo")
S3_ENDPOINT = os.environ.get("S3_ENDPOINT", "http://127.0.0.1:5055")
BUCKET = "munki-test"
POST = "com.zentral.autopkg.SharedProcessors/S3Uploader"
RECIPE = "S3UploaderTest.munki"
# Small pkgs go up as one PutObject, the big one as multipart.
THRESHOLD_MB = 10
CLI = os.environ.get("MUNKI_REPO_WORKFLOW_CLI") or os.path.join(REPO_ROOT, ".venv", "bin", "munki-repo-workflow")

AWS_ENV = dict(
    AWS_ACCESS_KEY_ID="test", AWS_SECRET_ACCESS_KEY="test", AWS_DEFAULT_REGION="us-east-1",
    AWS_CONFIG_FILE="/dev/null", AWS_SHARED_CREDENTIALS_FILE="/dev/null",
)


def sh(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def aws(*args):
    env = dict(os.environ, **AWS_ENV)
    return sh(["aws", *args, "--endpoint-url", S3_ENDPOINT], env=env)


def setup():
    shutil.rmtree(W, ignore_errors=True)
    for d in ("pkgs", "pkgsinfo", "catalogs", "manifests", "icons"):
        os.makedirs(os.path.join(REPO, d))
    os.makedirs(os.path.join(W, "overrides"))
    os.makedirs(os.path.join(W, "build"))
    if STORE == "file":
        url = f"file://{os.path.join(W, 'bucket')}"
        os.makedirs(os.path.join(W, "bucket"))
    else:
        url = f"s3://{BUCKET}/repo"
        aws("s3api", "create-bucket", "--bucket", BUCKET)
        aws("s3", "rm", f"s3://{BUCKET}", "--recursive")
    prefs = {
        "MUNKI_REPO": REPO,
        "CACHE_DIR": os.path.join(W, "cache"),
        "RECIPE_SEARCH_DIRS": [os.path.join(HERE, "recipes"),
                               os.path.join(REPO_ROOT, "src", "munki_repo_workflow", "autopkg_recipes")],
        "RECIPE_OVERRIDE_DIRS": [os.path.join(W, "overrides")],
        "FAIL_RECIPES_WITHOUT_TRUST_INFO": False,
        "MUNKI_REPO_WORKFLOW_CLI": CLI,
        "MUNKI_REPO_WORKFLOW_CONFIG": write_config("config.toml", url),
    }
    with open(os.path.join(W, "prefs.plist"), "wb") as f:
        plistlib.dump(prefs, f)
    return url


def write_config(name, url):
    path = os.path.join(W, name)
    endpoint = f'endpoint_url = "{S3_ENDPOINT}"\n' if STORE == "s3" else ""
    with open(path, "w") as f:
        f.write(f'schema = "com.zentral.munki.config/v1"\n[bucket]\nurl = "{url}"\n{endpoint}'
                f"multipart_threshold_mb = {THRESHOLD_MB}\n")
    return path


def build_pkg(version, payload_bytes, tag):
    root = os.path.join(W, "build", f"root-{version}-{tag}")
    os.makedirs(root)
    with open(os.path.join(root, "payload.bin"), "wb") as f:
        f.write(os.urandom(payload_bytes))
    out = os.path.join(W, "build", tag, f"S3UploaderTest-{version}.pkg")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    p = sh(["pkgbuild", "--quiet", "--root", root, "--identifier", "com.zentral.autopkg.test.s3uploadertest",
            "--version", version, "--install-location", "/private/tmp/s3uploadertest", out])
    assert p.returncode == 0, p.stderr
    return out


def makecatalogs():
    p = sh(["/usr/local/munki/makecatalogs", "-s", REPO])
    assert p.returncode == 0, p.stdout + p.stderr


def store_keys():
    if STORE == "file":
        root = os.path.join(W, "bucket", "pkgs")
        return sorted(os.path.relpath(p, root) for p in glob.glob(os.path.join(root, "**", "*"), recursive=True)
                      if os.path.isfile(p))
    p = aws("s3api", "list-objects-v2", "--bucket", BUCKET, "--prefix", "repo/pkgs/", "--output", "json")
    return sorted(o["Key"].removeprefix("repo/pkgs/") for o in json.loads(p.stdout or "{}").get("Contents", []))


def pkginfos():
    out = {}
    for p in sorted(glob.glob(os.path.join(REPO, "pkgsinfo", "**", "*.plist"), recursive=True)):
        with open(p, "rb") as f:
            out[os.path.relpath(p, REPO)] = plistlib.load(f).get("installer_item_location")
    return out


def local_pkgs():
    return sorted(os.path.relpath(p, os.path.join(REPO, "pkgs"))
                  for p in glob.glob(os.path.join(REPO, "pkgs", "**", "*"), recursive=True) if os.path.isfile(p))


def run(case, pkg, extra=()):
    makecatalogs()
    report = os.path.join(W, f"report-{len(results)}.plist")
    env = dict(os.environ, AUTOPKG_RECIPE_MAP_PATH=os.path.join(W, "recipe_map.json"), **AWS_ENV)
    p = sh(AUTOPKG + ["run", "-v", RECIPE, "--prefs", os.path.join(W, "prefs.plist"), "--pkg", pkg,
                      "--post", POST, "--report-plist", report, *extra], env=env)
    rep = {}
    if os.path.exists(report):
        with open(report, "rb") as f:
            rep = plistlib.load(f)
    summary = rep.get("summary_results", {})
    r = dict(
        case=case, rc=p.returncode,
        imported=bool(summary.get("munki_importer_summary_result", {}).get("data_rows")),
        uploader=[row.get("status") for row in summary.get("s3_uploader_summary_result", {}).get("data_rows", [])],
        failures=[f.get("message", "").strip().splitlines()[-1][:160] for f in rep.get("failures", [])],
        uploader_log=[l.strip() for l in p.stdout.splitlines() if l.strip().startswith("S3Uploader") or
                      "stored:" in l or "already present:" in l or "nothing to upload" in l.lower()],
        pkginfos=pkginfos(), local_pkgs=local_pkgs(), store=store_keys(),
    )
    if p.returncode != 0 and not r["failures"]:
        r["stderr"] = (p.stderr or p.stdout).strip().splitlines()[-3:]
    results.append(r)
    return r


def inventory_check():
    """What the build job does: every catalog location must exist in the store."""
    makecatalogs()
    with open(os.path.join(REPO, "catalogs", "all"), "rb") as f:
        catalog = plistlib.load(f)
    keys = set(store_keys())
    missing = [i["installer_item_location"] for i in catalog
               if i.get("installer_item_location") and i["installer_item_location"] not in keys]
    return dict(catalog_items=len(catalog), missing=missing)


results = []


def main():
    setup()
    small_v1 = build_pkg("1.0", 4096, "a")
    rebuilt_v1 = build_pkg("1.0", 4096, "b")  # same version, different bytes
    big_v2 = build_pkg("2.0", (THRESHOLD_MB + 10) * 1024 * 1024, "a")
    small_v3 = build_pkg("3.0", 4096, "a")

    run("1 new version (single put)", small_v1)
    run("2 same file again", small_v1)
    run("3 big new version (multipart)", big_v2)
    # Rejected PR: the next run starts from main, which doesn't have the
    # pkginfo. (Another pkginfo must remain: with none left, makecatalogs -s
    # leaves the old catalogs/all in place.)
    for p in glob.glob(os.path.join(REPO, "pkgsinfo", "**", "*-1.0.plist"), recursive=True):
        os.unlink(p)
    run("4 re-import after rejected PR", small_v1)
    run("5 same version, rebuilt pkg", rebuilt_v1)
    if STORE == "file":
        bad_url = f"file:///nonexistent-{os.getpid()}/repo"
    else:
        bad_url = "s3://no-such-bucket-munki/repo"
    bad = ["-k", f"MUNKI_REPO_WORKFLOW_CONFIG={write_config('bad-config.toml', bad_url)}"]
    run("6 store unavailable", small_v3, bad)
    inv = inventory_check()

    with open(os.path.join(W, "results.json"), "w") as f:
        json.dump(dict(results=results, inventory=inv), f, indent=1)
    for r in results:
        print(f"== {r['case']}: rc={r['rc']} imported={r['imported']} uploader={r['uploader']}")
        for l in r["uploader_log"]:
            print("   log:", l[:150])
        for l in r["failures"] + r.get("stderr", []):
            print("   failure:", l)
        print("   pkginfo locations:", list(r["pkginfos"].values()))
        print("   local pkgs/:", r["local_pkgs"] or "empty")
        print("   store:", r["store"])
    print("== inventory check:", inv)


if __name__ == "__main__":
    main()
