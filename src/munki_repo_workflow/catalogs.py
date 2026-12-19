"""Catalogs: build them.

`build` does what Munki's `makecatalogs -s` does (makecatalogslib.py), in
Python, so it runs on any runner without Munki:

- every pkginfo with a name goes in catalogs/all and in each of its
  catalogs; `notes` and keys starting with "_" (such as _metadata) are left
  out
- icons/_icon_hashes.plist maps every icon to its SHA-256
- catalogs no pkginfo uses any more are removed

A test compares the result with Munki's own makecatalogs where Munki is
installed.
"""

import hashlib
import os

from . import pkginfo as pi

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
