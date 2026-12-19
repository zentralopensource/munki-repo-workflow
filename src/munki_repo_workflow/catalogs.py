"""Catalogs: build them, check them against the bucket, publish them.

`build` does what Munki's `makecatalogs -s` does (makecatalogslib.py), in
Python, so it runs on any runner without Munki:

- every pkginfo with a name goes in catalogs/all and in each of its
  catalogs; `notes` and keys starting with "_" (such as _metadata) are left
  out
- icons/_icon_hashes.plist maps every icon to its SHA-256
- catalogs no pkginfo uses any more are removed

A test compares the result with Munki's own makecatalogs where Munki is
installed.

`publish`, on a push to main: build, check every installer location
against one listing of pkgs/ in the bucket (nothing is downloaded), upload
catalogs/, icons/ and client_resources/, and ask Zentral to sync.
"""

import hashlib
import json
import os
import plistlib
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from . import pkginfo as pi
from .store import file_md5_etag

PUBLISHED_KINDS = ("catalogs", "icons", "client_resources")
ICON_HASHES = "_icon_hashes.plist"


class CatalogError(Exception):
    pass


# --- build -------------------------------------------------------------------

def make_catalogs(munki_repo):
    """{catalog name: [pkginfo]}, and warnings, as makecatalogs -s builds them."""
    errors, catalogs = [], {"all": []}
    for item in pi.iter_pkgsinfo(munki_repo, errors):
        data = dict(item.data)
        if data.get("notes"):
            del data["notes"]
        for key in [k for k in data if k.startswith("_")]:
            del data[key]
        catalogs["all"].append(data)
        for name in data.get("catalogs", []):
            if not name:
                errors.append(f"{item.path}: empty catalog name")
                continue
            catalogs.setdefault(name, []).append(data)
    lower = {}
    for name in catalogs:
        lower.setdefault(name.lower(), []).append(name)
    for names in lower.values():
        if len(names) > 1:
            errors.append(f"catalog names that differ only by case: {sorted(names)}")
    return catalogs, errors


def icon_hashes(munki_repo):
    icons_dir = os.path.join(munki_repo, "icons")
    hashes = {}
    for rel in pi.list_items(munki_repo, "icons"):
        if rel != ICON_HASHES:
            with open(os.path.join(icons_dir, rel), "rb") as f:
                hashes[rel] = hashlib.sha256(f.read()).hexdigest()
    return hashes


def build(munki_repo, log=print, icons=True):
    """Write catalogs/ and (with icons) icons/_icon_hashes.plist; returns the
    warnings. The AutoPkg run needs only the catalogs: it leaves icons/ alone."""
    catalogs, errors = make_catalogs(munki_repo)
    catalogs_dir = os.path.join(munki_repo, "catalogs")
    os.makedirs(catalogs_dir, exist_ok=True)
    for name in pi.list_items(munki_repo, "catalogs"):
        if name not in catalogs:
            os.unlink(os.path.join(catalogs_dir, name))
            log(f"removed catalogs/{name}")
    for name, items in catalogs.items():
        path = os.path.join(catalogs_dir, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        pi.dump_plist(items, path)
    hashes = icon_hashes(munki_repo) if icons else {}
    if hashes:
        pi.dump_plist(hashes, os.path.join(munki_repo, "icons", ICON_HASHES))
    log(f"catalogs: {', '.join(f'{n} ({len(v)})' for n, v in sorted(catalogs.items()))}")
    for e in errors:
        log(f"warning: {e}")
    return errors


# --- inventory check -----------------------------------------------------------

@dataclass
class Problem:
    path: str
    message: str

    def __str__(self):
        return f"{self.path}: {self.message}"


def check_inventory(items, objects):
    """Problems with the installer locations of these Pkginfo, against a
    listing of the bucket ({key: ListedObject} of pkgs/)."""
    problems = []
    for item in items:
        for location_key, location, sha256, size_kib in pi.locations(item.data):
            obj = objects.get("pkgs/" + location)
            if obj is None:
                problems.append(Problem(item.path, f"{location_key} {location} is not in the bucket"))
                continue
            size_key = location_key.replace("location", "size")
            if not pi.size_matches(obj.size, size_kib):
                problems.append(Problem(item.path, f"{location} is {obj.size} bytes in the bucket, but "
                                                   f"{size_key} says {size_kib} KiB"))
            key_hash = pi.location_hash(location)
            if key_hash and sha256 and key_hash != sha256:
                problems.append(Problem(item.path, f"{location}: the hash in the key is not the pkginfo's "
                                                   f"{location_key.replace('location', 'hash')} {sha256}"))
        if pi.has_installer(item.data) and not item.data.get("installer_item_location"):
            problems.append(Problem(item.path, "no installer_item_location (and not a nopkg item)"))
    return problems


# --- publish -------------------------------------------------------------------

@dataclass
class PublishResult:
    uploaded: list = field(default_factory=list)
    unchanged: int = 0
    emptied: list = field(default_factory=list)   # catalogs no longer built: overwritten with []
    stale: list = field(default_factory=list)     # icons / client resources only in the bucket
    sync: dict | None = None


def upload_tree(munki_repo, store, kinds=PUBLISHED_KINDS, dry_run=False, log=print):
    """Upload changed files of these folders (MD5 ETag compared with one
    listing). Objects the repo no longer has are never deleted (the build
    role can't delete): a stale catalog is overwritten with an empty
    catalog, other stale objects are reported."""
    result = PublishResult()
    for kind in kinds:
        local = pi.list_items(munki_repo, kind)
        remote = store.objects(kind + "/")
        for rel in local:
            key = f"{kind}/{rel}"
            path = os.path.join(munki_repo, kind, rel)
            obj = remote.get(key)
            if obj and obj.size == os.path.getsize(path) and obj.etag == file_md5_etag(path):
                result.unchanged += 1
                continue
            if not dry_run:
                with open(path, "rb") as f:
                    store.put_bytes(key, f.read())
            result.uploaded.append(key)
            log(f"{'would upload' if dry_run else 'uploaded'} {key}")
        local_keys = {f"{kind}/{rel}" for rel in local}
        for key in sorted(set(remote) - local_keys):
            if kind == "catalogs":
                if not dry_run:
                    store.put_bytes(key, plistlib.dumps([]))
                result.emptied.append(key)
                log(f"{'would empty' if dry_run else 'emptied'} {key}: no pkginfo uses it any more")
            else:
                result.stale.append(key)
    return result


def zentral_sync(fqdn, repository_id, token, poll_interval=10, max_polls=120, opener=None, sleep=time.sleep,
                 log=print):
    """Ask Zentral to sync the repository and wait for the result.

    Returns {"status": SUCCESS / SKIPPED / FAILURE / …, "summary": text}.
    Newer servers run the sync as a task and answer with a task_result_url
    to poll; older ones sync during the request.
    """
    opener = opener or urllib.request.urlopen
    base = f"https://{fqdn}"

    def call(method, url):
        req = urllib.request.Request(url, method=method, headers={"Authorization": f"Token {token}",
                                                                  "Accept": "application/json"})
        try:
            with opener(req, timeout=60) as r:
                body = r.read()
                return r.status, json.loads(body) if body else {}
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read() or b"{}")
            except ValueError:
                return e.code, {}
        except urllib.error.URLError as e:
            return 0, {"error": str(e.reason)}

    status, response = call("POST", f"{base}/api/monolith/repositories/{repository_id}/sync/")
    if not 200 <= status < 300:
        error = response.get("error") if isinstance(response, dict) else None
        return {"status": "FAILURE", "summary": f"Sync failed: {error or f'HTTP {status}'}"}
    task_url = response.get("task_result_url") if isinstance(response, dict) else None
    if not task_url:
        return {"status": "SUCCESS", "summary": "Repository synced (the server gave no task result)."}
    log(f"Zentral: sync task started, polling {task_url}")
    result = {}
    for _ in range(max_polls):
        status, result = call("GET", base + task_url)
        if status == 200 and not result.get("unready"):
            break
        sleep(poll_interval)
    else:
        return {"status": "TIMEOUT", "summary": f"The sync task was not done after {max_polls * poll_interval} s."}
    if result.get("status") != "SUCCESS":
        return {"status": result.get("status") or "FAILURE",
                "summary": f"The sync task ended with status {result.get('status')}."}
    inner = result.get("result") or {}
    if inner.get("status") == "SKIPPED":
        return {"status": "SKIPPED", "summary": "Sync skipped: another sync of this repository is running."}
    operations = inner.get("operations") or {}
    if not operations:
        return {"status": "SUCCESS", "summary": "No changes."}
    lines = [f"{kind}: " + ", ".join(f"{n} {op}" for op, n in ops.items()) for kind, ops in operations.items()]
    return {"status": "SUCCESS", "summary": "\n".join(lines), "operations": operations}
