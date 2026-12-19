"""PR checks: everything a merge to main must not break. Read-only.

- every pkginfo is a readable plist dict with a name and a version
- its catalogs are catalogs the lifecycle knows; its shards, if any, are
  the configured ones
- installers are never in git (the local pkgs/ folder holds no file)
- every installer location is in the bucket, with the right size and the
  key's hash equal to the pkginfo's hash (one listing of pkgs/; skipped
  without bucket access)
- download-state entries are valid
"""

import json
import os

from . import catalogs as cat
from . import pkginfo as pi
from .downloadstate import STATE_SCHEMA, validate_entry


def shard_options(config):
    """The shard values a pkginfo may carry: {} (everyone) and the configured shards."""
    options = [{}]
    shards = config.lifecycle.shards
    if shards:
        options.append({"modulo": shards.modulo, "default": shards.default, "tags": dict(shards.tags)})
    return options


def check_repo(config, store=None, state_dir=None, log=print):
    """Returns (problems, warnings) as lists of strings."""
    munki_repo = config.munki_repo_path
    problems, warnings = [], []
    errors = []
    items = list(pi.iter_pkgsinfo(munki_repo, errors))
    problems += errors
    known_catalogs = set(config.lifecycle.catalogs)
    shards = shard_options(config)
    seen = {}
    for item in items:
        d = item.data
        if not d.get("version"):
            problems.append(f"{item.path}: missing version")
        catalogs = d.get("catalogs")
        if not isinstance(catalogs, list) or not catalogs:
            problems.append(f"{item.path}: catalogs must be a non-empty list")
        else:
            unknown = [c for c in catalogs if c not in known_catalogs]
            if unknown:
                problems.append(f"{item.path}: unknown catalogs {unknown} (the config has "
                                f"{sorted(known_catalogs)})")
        zm = d.get("zentral_monolith")
        if isinstance(zm, dict) and "shards" in zm and zm["shards"] not in shards:
            problems.append(f"{item.path}: zentral_monolith.shards {zm['shards']} is not one of {shards}")
        for location_key, location, _hash, _size in pi.locations(d):
            parts = location.split("/")
            if os.path.isabs(location) or ".." in parts or "" in parts:
                problems.append(f"{item.path}: {location_key} is not a path inside pkgs/: {location!r}")
        seen.setdefault((d.get("name"), str(d.get("version"))), []).append(item.path)
    for (name, version), paths in seen.items():
        if len(paths) > 1:
            warnings.append(f"{name} {version} is in several pkginfo files: {', '.join(paths)}")

    local_pkgs = pi.list_items(munki_repo, "pkgs")
    for rel in local_pkgs:
        problems.append(f"pkgs/{rel}: installers never go in git; this file must be in the bucket only")

    if store is not None:
        objects = store.objects("pkgs/")
        problems += [str(p) for p in cat.check_inventory(items, objects)]
        log(f"bucket: {len(objects)} objects under pkgs/ checked against {len(items)} pkginfo")
    else:
        warnings.append("bucket not checked (no access)")

    if state_dir and os.path.isdir(state_dir):
        for root, _dirs, files in os.walk(state_dir):
            for name in files:
                if name.startswith("."):
                    continue
                path = os.path.join(root, name)
                rel = os.path.relpath(path, os.path.dirname(state_dir))
                if not name.endswith(".json"):
                    problems.append(f"{rel}: not a .json file")
                    continue
                try:
                    with open(path) as f:
                        entry = json.load(f)
                except ValueError as e:
                    problems.append(f"{rel}: not JSON: {e}")
                    continue
                if isinstance(entry, dict) and entry.get("schema") not in (None, STATE_SCHEMA):
                    warnings.append(f"{rel}: unknown schema {entry.get('schema')}, ignored by this version")
                    continue
                problems += [f"{rel}: {p}" for p in validate_entry(entry)]
    return problems, warnings
