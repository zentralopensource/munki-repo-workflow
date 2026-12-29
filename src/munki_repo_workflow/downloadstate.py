"""AutoPkg download state, kept in git: schema com.zentral.autopkg.download/v1.

One small JSON file per successful download, add-only, never edited:

    autopkg/download-state/<recipe identifier>/<YYYYmmddTHHMMSSZ>-<sha256[:12]>.json

For each recipe and file_name the entry with the latest recorded_at wins.
Restoring rebuilds a missing download as an empty sparse file of the right
size, plus the two headers AutoPkg compares (ETag, Last-Modified), written
both as a minimal .info.json (AutoPkg 3.x) and as xattrs (2.9, and 3.0 as
a fallback). That conversion is the only code that knows AutoPkg's format.

See docs/design.md, section 5.
"""

import datetime
import json
import os
import re
import subprocess
import sys

from .store import sha256_file

STATE_SCHEMA = "com.zentral.autopkg.download/v1"
HEADERS = (("ETag", "etag", "com.github.autopkg.etag"),
           ("Last-Modified", "last_modified", "com.github.autopkg.last-modified"))
_NAME = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{12}\.json$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


# --- xattrs: macOS has no os.setxattr; tests replace these two -----------------

def set_xattr(path, name, value):
    if sys.platform == "darwin":
        subprocess.run(["/usr/bin/xattr", "-w", name, value, path], check=True, capture_output=True)
    else:
        os.setxattr(path, name, value.encode())


def get_xattr(path, name):
    if sys.platform == "darwin":
        p = subprocess.run(["/usr/bin/xattr", "-p", name, path], capture_output=True, text=True)
        return p.stdout.rstrip("\n") if p.returncode == 0 else ""
    try:
        return os.getxattr(path, name).decode()
    except OSError:
        return ""


# --- entries -------------------------------------------------------------------

def validate_entry(entry):
    """Problems with a v1 entry (empty list: valid)."""
    if not isinstance(entry, dict):
        return ["not a JSON object"]
    problems = []
    if entry.get("schema") != STATE_SCHEMA:
        problems.append(f"schema must be {STATE_SCHEMA}")
    for key, kind in (("recorded_at", str), ("file_name", str), ("file_size", int), ("sha256", str),
                      ("etag", str), ("last_modified", str)):
        if not isinstance(entry.get(key), kind) or isinstance(entry.get(key), bool):
            problems.append(f"{key} missing or not a {kind.__name__}")
    if isinstance(entry.get("file_name"), str) and ("/" in entry["file_name"] or entry["file_name"] in ("", ".", "..")):
        problems.append("file_name must be a plain file name")
    if isinstance(entry.get("sha256"), str) and not _SHA256.match(entry["sha256"]):
        problems.append("sha256 must be 64 lowercase hex digits")
    if isinstance(entry.get("file_size"), int) and entry["file_size"] < 0:
        problems.append("file_size must not be negative")
    if not (entry.get("etag") or entry.get("last_modified")):
        problems.append("etag or last_modified needed")
    extra = set(entry) - {"schema", "recorded_at", "file_name", "file_size", "sha256", "etag", "last_modified"}
    if extra:
        problems.append(f"unknown keys: {', '.join(sorted(extra))}")
    return problems


def read_entries(state_dir, recipe_id):
    """(path, entry) for every valid v1 entry of a recipe; others are ignored."""
    found = []
    folder = os.path.join(state_dir, recipe_id)
    if not os.path.isdir(folder):
        return found
    for name in sorted(os.listdir(folder)):
        if not name.endswith(".json"):
            continue
        path = os.path.join(folder, name)
        try:
            with open(path) as f:
                entry = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(entry, dict) and entry.get("schema") == STATE_SCHEMA and not validate_entry(entry):
            found.append((path, entry))
    return found


def newest_entries(state_dir, recipe_id):
    """{file_name: (path, entry)}, the entry with the latest recorded_at for each."""
    newest = {}
    for path, entry in read_entries(state_dir, recipe_id):
        key = entry["file_name"]
        if key not in newest or (entry["recorded_at"], path) > (newest[key][1]["recorded_at"], newest[key][0]):
            newest[key] = (path, entry)
    return newest


def is_placeholder(path):
    st = os.stat(path)
    return st.st_size > 0 and st.st_blocks == 0


def restore(state_dir, recipe_id, downloads_dir):
    """Rebuild the recipe's missing downloads as sparse placeholders.
    A file already there (real or placeholder) is never replaced. Returns
    the restored file names."""
    restored = []
    for name, (_path, entry) in sorted(newest_entries(state_dir, recipe_id).items()):
        path = os.path.join(downloads_dir, name)
        if os.path.lexists(path):
            continue
        os.makedirs(downloads_dir, exist_ok=True)
        with open(path, "wb") as f:
            f.truncate(entry["file_size"])
        headers = {header: entry[key] for header, key, _ in HEADERS if entry.get(key)}
        with open(path + ".info.json", "w") as f:
            json.dump({"http_headers": headers}, f)
        for header, _key, xattr_name in HEADERS:
            if header in headers:
                set_xattr(path, xattr_name, headers[header])
        restored.append(name)
    return restored


def read_headers(path):
    """(ETag, Last-Modified) AutoPkg recorded for a download: from the xattrs,
    else from .info.json. AutoPkg moves a new file into place for each
    download, then writes its xattrs (2.9 and 3.0), so they always belong to
    that file. 3.0 also rewrites .info.json; 2.9 leaves the one restore() wrote
    for the placeholder, with the previous version's headers."""
    headers = tuple(get_xattr(path, xattr_name) for _h, _k, xattr_name in HEADERS)
    if any(headers):
        return headers
    info = path + ".info.json"
    if os.path.exists(info):
        try:
            with open(info) as f:
                headers = json.load(f).get("http_headers", {})
        except (OSError, ValueError, AttributeError):
            headers = {}
        return headers.get("ETag", ""), headers.get("Last-Modified", "")
    return "", ""


def save(state_dir, recipe_id, download_paths, now=None):
    """Add one entry per real download that has headers. Returns the new paths."""
    saved = []
    for path in download_paths:
        if not os.path.isfile(path) or is_placeholder(path):
            continue
        etag, last_modified = read_headers(path)
        if not (etag or last_modified):
            continue  # nothing AutoPkg could compare: a restore would not help
        when = now or datetime.datetime.now(datetime.UTC)
        sha = sha256_file(path)
        entry = {
            "schema": STATE_SCHEMA,
            "recorded_at": when.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "file_name": os.path.basename(path),
            "file_size": os.path.getsize(path),
            "sha256": sha,
            "etag": etag,
            "last_modified": last_modified,
        }
        out = os.path.join(state_dir, recipe_id, f"{when.strftime('%Y%m%dT%H%M%SZ')}-{sha[:12]}.json")
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out, "w") as f:
            json.dump(entry, f, indent=2)
            f.write("\n")
        saved.append(out)
    return saved


def cleanup(state_dir, keep_recipe_ids):
    """Entries to delete: every entry except the newest per recipe and
    file_name, and every entry of a recipe not in keep_recipe_ids. Files of
    unknown schemas are left alone. Returns the paths (nothing is deleted)."""
    doomed = []
    if not os.path.isdir(state_dir):
        return doomed
    for recipe_id in sorted(os.listdir(state_dir)):
        if not os.path.isdir(os.path.join(state_dir, recipe_id)):
            continue
        entries = read_entries(state_dir, recipe_id)
        if recipe_id not in keep_recipe_ids:
            doomed += [path for path, _ in entries]
            continue
        keep = {path for path, _ in newest_entries(state_dir, recipe_id).values()}
        doomed += [path for path, _ in entries if path not in keep]
    return doomed
