"""How little does a restored AutoPkg cache entry need?

After one real download, records our own download-state entry (file name,
size, SHA-256, ETag, Last-Modified), wipes the cache, and restores it from
that entry in several ways, each followed by `autopkg run --check`:

  R1 sparse file + .info.json as the wrapper would write it (no download_url)
  R2 sparse file + .info.json with only http_headers {ETag, Last-Modified}
  R3 sparse file + pre-3.0 xattrs only (no .info.json)              AutoPkg 3.0
  R4 sparse file, no metadata at all (control)                       AutoPkg 3.0
  R5 sparse file + pre-3.0 xattrs only                               AutoPkg 2.9

    WORKDIR=<work dir from setup.sh> python3 -I restore_cases.py dockutil.munki local.munki.dockutil

AP29 (default /usr/local/bin/autopkg) is the AutoPkg 2.9 command for R5.
"""
import datetime
import glob
import hashlib
import json
import os
import plistlib
import shlex
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
S = os.environ.get("WORKDIR") or os.path.join(HERE, "work")
AP3 = [os.path.join(S, "ap3")]
AP29 = shlex.split(os.environ.get("AP29", "/usr/local/bin/autopkg"))
PREFS = os.path.join(S, "prefs.plist")
CURL_LOG = os.path.join(S, "curl.log")
CACHE = os.path.join(S, "cache")
XATTR_ETAG = "com.github.autopkg.etag"
XATTR_LM = "com.github.autopkg.last-modified"


def downloads_dir(recipe_id):
    return os.path.join(CACHE, recipe_id, "downloads")


def download_files(recipe_id):
    return [p for p in glob.glob(os.path.join(downloads_dir(recipe_id), "*"))
            if not p.endswith(".info.json") and not os.path.basename(p).startswith("tmp")]


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def file_state(path):
    if not os.path.exists(path):
        return "absent"
    st = os.stat(path)
    return f"size={st.st_size} blocks={st.st_blocks}" + (" (sparse)" if st.st_blocks == 0 else "")


def xattrs(path):
    p = subprocess.run(["xattr", path], capture_output=True, text=True)
    return [x for x in p.stdout.split() if x.startswith("com.github.autopkg")]


def state_entry(path):
    """What the wrapper would commit to git after a successful run."""
    meta = json.load(open(path + ".info.json"))
    headers = meta.get("http_headers", {})
    return {
        "schema": "com.zentral.autopkg.download/v1",
        "recorded_at": datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "file_name": os.path.basename(path),
        "file_size": os.path.getsize(path),
        "sha256": sha256(path),
        "etag": headers.get("ETag", ""),
        "last_modified": headers.get("Last-Modified", ""),
    }


def restore(recipe_id, entry, mode):
    shutil.rmtree(os.path.join(CACHE, recipe_id), ignore_errors=True)
    d = downloads_dir(recipe_id)
    os.makedirs(d)
    path = os.path.join(d, entry["file_name"])
    with open(path, "wb") as f:
        f.truncate(entry["file_size"])
    headers = {k: v for k, v in (("ETag", entry["etag"]), ("Last-Modified", entry["last_modified"])) if v}
    if mode == "wrapper-json":
        info = {"file_name": entry["file_name"], "file_size": entry["file_size"],
                "http_headers": dict(headers, **{"Content-Length": entry["file_size"]})}
        json.dump(info, open(path + ".info.json", "w"))
    elif mode == "minimal-json":
        json.dump({"http_headers": headers}, open(path + ".info.json", "w"))
    elif mode == "xattrs":
        for name, key in ((XATTR_ETAG, "ETag"), (XATTR_LM, "Last-Modified")):
            if key in headers:
                subprocess.run(["xattr", "-w", name, headers[key], path], check=True)
    return path


def run(cmd, recipe, case):
    open(CURL_LOG, "w").close()
    report = os.path.join(S, "reports", f"{recipe}-{case.split()[0]}.plist")
    if os.path.exists(report):
        os.unlink(report)
    t = time.time()
    p = subprocess.run(cmd + ["run", "-v", recipe, "--check", "--report-plist", report]
                       + (["--prefs", PREFS] if cmd is AP29 else []),
                       capture_output=True, text=True)
    rep = plistlib.load(open(report, "rb")) if os.path.exists(report) else {}
    summary = rep.get("summary_results", {})
    return dict(
        case=case, rc=p.returncode, secs=round(time.time() - t, 1),
        changed=bool(summary.get("url_downloader_summary_result", {}).get("data_rows")),
        unchanged_msg="Item at URL is unchanged." in p.stdout,
        failures=[f.get("message", "").strip().splitlines()[-1][:160] for f in rep.get("failures", [])],
        transfers=[l.rstrip("\n").split("\t") for l in open(CURL_LOG)
                   if "api.github.com" not in l and "Updates.xml" not in l],
    )


def main(recipe, recipe_id):
    os.makedirs(os.path.join(S, "reports"), exist_ok=True)
    shutil.rmtree(os.path.join(CACHE, recipe_id), ignore_errors=True)
    results = [run(AP3, recipe, "A cold download")]
    [path] = download_files(recipe_id)
    entry = state_entry(path)
    results[-1]["state_entry"] = entry

    cases = [
        ("R1 sparse + wrapper .info.json (no download_url)", "wrapper-json", AP3),
        ("R2 sparse + minimal .info.json (headers only)", "minimal-json", AP3),
        ("R3 sparse + xattrs only (3.0)", "xattrs", AP3),
        ("R4 sparse only, no metadata (3.0)", "none", AP3),
        ("R5 sparse + xattrs only (2.9)", "xattrs", AP29),
    ]
    for case, mode, cmd in cases:
        path = restore(recipe_id, entry, mode)
        r = run(cmd, recipe, case)
        r["file_after"] = file_state(path)
        r["info_json_after"] = os.path.exists(path + ".info.json")
        r["xattrs_after"] = xattrs(path) if os.path.exists(path) else []
        if os.path.exists(path) and os.stat(path).st_blocks:
            r["sha256_matches_state"] = sha256(path) == entry["sha256"]
        results.append(r)

    out = os.path.join(S, "reports", f"{recipe}-restore-results.json")
    json.dump(results, open(out, "w"), indent=1)
    print("state entry:", json.dumps(entry))
    for r in results:
        print(f"== {r['case']}: rc={r['rc']} {r['secs']}s changed={r['changed']} "
              f"unchanged_msg={r['unchanged_msg']} file={r.get('file_after')} "
              f"info.json={r.get('info_json_after')} xattrs={r.get('xattrs_after')}"
              + (f" sha_ok={r['sha256_matches_state']}" if "sha256_matches_state" in r else ""))
        for t in r["transfers"]:
            print("   curl:", " ".join(t[:3]), t[3][:80])
        for f in r["failures"]:
            print("   failure:", f)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
