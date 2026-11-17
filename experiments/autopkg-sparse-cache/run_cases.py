"""Sparse-cache experiment driver for AutoPkg 3.0 (run from source).

Cases per recipe:
  A cold cache                      --check
  B warm cache (real file)          --check
  C sparse file + .info.json        --check
  D .info.json only, file removed   --check -k DOWNLOAD_MISSING_FILE=false
  E sparse file + stale ETag/LM     --check   (simulated vendor update)
  F sparse file, full run           (no --check) -> expect a loud failure
"""
import glob
import json
import os
import plistlib
import shutil
import subprocess
import sys
import time

S = os.environ.get("WORKDIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "work")
AP3 = os.path.join(S, "ap3")
CURL_LOG = os.path.join(S, "curl.log")
CACHE = os.path.join(S, "cache")


def download_files(recipe_id):
    d = os.path.join(CACHE, recipe_id, "downloads")
    return [p for p in glob.glob(os.path.join(d, "*")) if not p.endswith(".info.json") and not os.path.basename(p).startswith("tmp")]


def file_state(path):
    if not os.path.exists(path):
        return "absent"
    st = os.stat(path)
    return f"size={st.st_size} blocks={st.st_blocks}" + (" (sparse)" if st.st_blocks == 0 else "")


def make_sparse(path):
    meta = json.load(open(path + ".info.json"))
    os.remove(path)
    with open(path, "wb") as f:
        f.truncate(meta["file_size"])


def run(recipe, case, extra):
    open(CURL_LOG, "w").close()
    report = os.path.join(S, "reports", f"{recipe}-{case}.plist")
    cmd = [AP3, "run", "-v", recipe, "--report-plist", report] + extra
    t = time.time()
    p = subprocess.run(cmd, capture_output=True, text=True)
    dt = time.time() - t
    rep = plistlib.load(open(report, "rb")) if os.path.exists(report) else {}
    summary = rep.get("summary_results", {})
    changed = bool(summary.get("url_downloader_summary_result", {}).get("data_rows"))
    failures = [f.get("message", "").strip().splitlines()[0] for f in rep.get("failures", [])]
    transfers = [l.rstrip("\n").split("\t") for l in open(CURL_LOG) if "api.github.com" not in l and "Updates.xml" not in l]
    unchanged_msg = "Item at URL is unchanged." in p.stdout
    return dict(case=case, rc=p.returncode, secs=round(dt, 1), changed=changed, unchanged_msg=unchanged_msg,
                failures=failures, transfers=transfers, stdout_tail=p.stdout.strip().splitlines()[-4:])


def main(recipe, recipe_id, with_full_run):
    shutil.rmtree(os.path.join(CACHE, recipe_id), ignore_errors=True)
    results = []
    check = ["--check"]

    results.append(run(recipe, "A cold", check))
    [path] = download_files(recipe_id)
    results[-1]["file"] = file_state(path)
    results[-1]["info_json"] = json.load(open(path + ".info.json"))

    results.append(run(recipe, "B warm", check))
    results[-1]["file"] = file_state(path)

    make_sparse(path)
    results.append(run(recipe, "C sparse", check))
    results[-1]["file"] = file_state(path)

    os.remove(path)
    results.append(run(recipe, "D sidecar only", check + ["-k", "DOWNLOAD_MISSING_FILE=false"]))
    results[-1]["file"] = file_state(path)

    with open(path, "wb") as f:
        f.truncate(json.load(open(path + ".info.json"))["file_size"])
    meta = json.load(open(path + ".info.json"))
    meta["http_headers"]["ETag"] = '"stale-etag"'
    if meta["http_headers"].get("Last-Modified"):
        meta["http_headers"]["Last-Modified"] = "Mon, 01 Jan 2001 00:00:00 GMT"
    json.dump(meta, open(path + ".info.json", "w"))
    results.append(run(recipe, "E stale etag", check))
    results[-1]["file"] = file_state(path)

    if with_full_run:
        make_sparse(path)
        results.append(run(recipe, "F full run on sparse", []))
        results[-1]["file"] = file_state(path)
        results[-1]["munki_repo_pkgs"] = sorted(os.listdir(os.path.join(S, "munki_repo", "pkgs")))

    out = os.path.join(S, "reports", f"{recipe}-results.json")
    json.dump(results, open(out, "w"), indent=1)
    for r in results:
        print(f"== {r['case']}: rc={r['rc']} {r['secs']}s changed={r['changed']} unchanged_msg={r['unchanged_msg']} file={r.get('file')}")
        for t in r["transfers"]:
            print("   curl:", " ".join(t[:3]), t[3][:90])
        if r["failures"]:
            print("   failure:", r["failures"][0][:200])
    print("info.json:", json.dumps(results[0].get("info_json"), indent=1))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], sys.argv[3] == "full")
