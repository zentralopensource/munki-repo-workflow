"""Reading the repo's pkgsinfo: plist files, versions, installer locations.

Shared by catalogs, check, lifecycle, prune and the AutoPkg run. Nothing
here writes to the bucket.
"""

import os
import plistlib
import re
from dataclasses import dataclass

LOCATION_KEYS = (
    ("installer_item_location", "installer_item_hash", "installer_item_size"),
    ("uninstaller_item_location", "uninstaller_item_hash", "uninstaller_item_size"),
)
NO_INSTALLER_TYPES = ("nopkg", "apple_update_metadata")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class PkginfoError(Exception):
    pass


@dataclass
class Pkginfo:
    path: str      # relative to the Munki repo, e.g. pkgsinfo/apps/Firefox-146.0.plist
    data: dict

    @property
    def name(self):
        return self.data.get("name")

    @property
    def version(self):
        return str(self.data.get("version", ""))


def load_plist(path):
    with open(path, "rb") as f:
        return plistlib.load(f)


def dump_plist(data, path):
    """Write atomically: a crash never leaves half a plist."""
    tmp = os.fspath(path) + ".munki-repo-workflow"
    with open(tmp, "wb") as f:
        plistlib.dump(data, f)
    os.replace(tmp, path)


def list_items(munki_repo, kind):
    """Relative paths under <repo>/<kind>, as Munki lists them: hidden files
    and folders skipped, symlinks followed. Sorted, unlike Munki's."""
    root = os.path.join(munki_repo, kind)
    found = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=True):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for name in filenames:
            if not name.startswith("."):
                found.append(os.path.relpath(os.path.join(dirpath, name), root))
    return sorted(found)


def iter_pkgsinfo(munki_repo, errors=None):
    """Yield a Pkginfo for every readable pkginfo dict with a name.

    Unreadable files and pkginfo without a name are skipped; with an errors
    list, a message for each is appended to it.
    """
    for rel in list_items(munki_repo, "pkgsinfo"):
        ref = os.path.join("pkgsinfo", rel)
        try:
            data = load_plist(os.path.join(munki_repo, ref))
        except Exception as e:  # plistlib raises several types
            if errors is not None:
                errors.append(f"{ref}: not a readable plist: {e}")
            continue
        if not isinstance(data, dict):
            if errors is not None:
                errors.append(f"{ref}: not a dictionary")
            continue
        if "name" not in data:
            if errors is not None:
                errors.append(f"{ref}: missing name")
            continue
        yield Pkginfo(ref, data)


def has_installer(data):
    """False for items whose installer is not in our pkgs/ (nopkg, Apple
    update metadata, a PackageCompleteURL / PackageURL elsewhere)."""
    if data.get("installer_type") in NO_INSTALLER_TYPES:
        return False
    return not (data.get("PackageCompleteURL") or data.get("PackageURL"))


def locations(data):
    """(location key, location, hash, size in KiB) for every installer item
    this pkginfo keeps in pkgs/."""
    if not has_installer(data):
        return []
    found = []
    for location_key, hash_key, size_key in LOCATION_KEYS:
        location = data.get(location_key)
        if location:
            found.append((location_key, location, data.get(hash_key), data.get(size_key)))
    return found


def location_hash(location):
    """The SHA-256 in a location like apps/Firefox/<sha256>/Firefox.dmg, or None
    for a location in the old layout."""
    parts = location.split("/")
    if len(parts) >= 2 and _SHA256.match(parts[-2]):
        return parts[-2]
    return None


def size_matches(size_bytes, size_kib):
    """Munki records installer_item_size as int(bytes / 1024); allow 1 KiB
    of rounding from other tools."""
    if not isinstance(size_kib, int) or isinstance(size_kib, bool):
        return True  # nothing to compare with
    return abs(size_bytes // 1024 - size_kib) <= 1


# --- versions, compared the way Munki compares them --------------------------

_COMPONENT = re.compile(r"(\d+ | [a-z]+ | \.)", re.VERBOSE)


def _parse_version(vstring):
    parts = []
    for part in _COMPONENT.split(str(vstring)):
        if part and part != ".":
            try:
                parts.append(int(part))
            except ValueError:
                parts.append(part)
    return parts


class MunkiVersion:
    """Munki's MunkiLooseVersion: numbers compare as numbers, missing parts
    count as 0, and a number sorts before a string in the same place."""

    def __init__(self, vstring):
        self.vstring = str(vstring)
        self.parts = _parse_version(self.vstring)

    def _cmp(self, other):
        n = max(len(self.parts), len(other.parts))
        a = self.parts + [0] * (n - len(self.parts))
        b = other.parts + [0] * (n - len(other.parts))
        for x, y in zip(a, b, strict=True):
            if type(x) is not type(y):
                return -1 if isinstance(x, int) else 1
            if x != y:
                return -1 if x < y else 1
        return 0

    def __lt__(self, other):
        return self._cmp(other) < 0

    def __eq__(self, other):
        return isinstance(other, MunkiVersion) and self._cmp(other) == 0

    def __hash__(self):
        return hash(tuple(self.parts))

    def __repr__(self):
        return f"MunkiVersion({self.vstring!r})"
