"""Put an imported installer in the bucket and point its pkginfo at it.

After MunkiImporter (or makepkginfo, for a manual import) has copied an
installer into the local repo's pkgs/ folder and written its pkginfo:

1. hash the local file and check it against the pkginfo's
   installer_item_hash (uninstaller_item_hash for an uninstaller)
2. store it at pkgs/<dir>/<sha256>/<file> with a create-only write; an
   object already there is the same content, which counts as success
3. rewrite installer_item_location (and uninstaller_item_location) in the
   pkginfo to that key
4. delete the local copy, so the local pkgs/ folder stays empty

The pkginfo is written before the local file is deleted: a crash in between
leaves a stray local file, never a pkginfo pointing nowhere.
"""

import os
import plistlib
from dataclasses import asdict, dataclass

from .store import sha256_file

LOCATION_KEYS = (
    ("installer_item_location", "installer_item_hash"),
    ("uninstaller_item_location", "uninstaller_item_hash"),
)

STORED = "stored"
ALREADY_PRESENT = "already present"
NO_LOCAL_FILE = "no local file"


class InstallerError(Exception):
    pass


@dataclass(frozen=True)
class InstallerResult:
    location_key: str
    location: str          # the pkginfo's location after this step
    status: str            # stored, already present, no local file
    sha256: str | None = None
    size: int | None = None

    def as_dict(self):
        return asdict(self)


def hashed_location(location, sha256):
    """apps/Firefox/Firefox-146.0.dmg -> apps/Firefox/<sha256>/Firefox-146.0.dmg

    A location already under its hash folder is returned as is.
    """
    head, base = os.path.split(location)
    if os.path.basename(head) == sha256:
        return location
    return os.path.join(head, sha256, base)


def _check_location(location_key, location):
    parts = location.split("/")
    if os.path.isabs(location) or ".." in parts or "" in parts:
        raise InstallerError(f"{location_key}: not a path inside pkgs/: {location!r}")


def put_installers(pkginfo_path, munki_repo, store, log=lambda msg: None):
    """Store the installers a pkginfo references and rewrite its locations.

    Returns one InstallerResult per location key present in the pkginfo.
    """
    pkginfo_path, munki_repo = os.fspath(pkginfo_path), os.fspath(munki_repo)
    try:
        with open(pkginfo_path, "rb") as f:
            pkginfo = plistlib.load(f)
    except (OSError, plistlib.InvalidFileException, ValueError) as e:
        raise InstallerError(f"cannot read pkginfo {pkginfo_path}: {e}") from None
    pkgs_dir = os.path.join(munki_repo, "pkgs")

    results, uploaded = [], []
    for location_key, hash_key in LOCATION_KEYS:
        location = pkginfo.get(location_key)
        if not location:
            continue
        _check_location(location_key, location)
        local_path = os.path.join(pkgs_dir, location)
        if not os.path.isfile(local_path):
            # e.g. a pkginfo this step already handled: its location is the key
            log(f"{location_key}: no local file at pkgs/{location}, left as is")
            results.append(InstallerResult(location_key, location, NO_LOCAL_FILE))
            continue
        sha256 = sha256_file(local_path)
        expected = pkginfo.get(hash_key)
        if expected and expected != sha256:
            raise InstallerError(f"pkgs/{location}: SHA-256 {sha256} does not match {hash_key} {expected}")
        key = hashed_location(location, sha256)
        stored = store.put_if_absent("pkgs/" + key, local_path, sha256)
        status = STORED if stored else ALREADY_PRESENT
        log(f"{location_key}: {status}: {store.describe('pkgs/' + key)}")
        pkginfo[location_key] = key
        pkginfo.setdefault(hash_key, sha256)
        results.append(InstallerResult(location_key, key, status, sha256, os.path.getsize(local_path)))
        if local_path not in uploaded:  # installer and uninstaller can be one file
            uploaded.append(local_path)

    if not uploaded:
        return results

    tmp = pkginfo_path + ".munki-repo-workflow"
    with open(tmp, "wb") as f:
        plistlib.dump(pkginfo, f)
    os.replace(tmp, pkginfo_path)

    for local_path in uploaded:
        os.unlink(local_path)
        _prune_empty_dirs(os.path.dirname(local_path), pkgs_dir)
    return results


def _prune_empty_dirs(path, stop):
    stop = os.path.abspath(stop)
    path = os.path.abspath(path)
    while path.startswith(stop + os.sep):
        try:
            os.rmdir(path)
        except OSError:
            return
        path = os.path.dirname(path)
