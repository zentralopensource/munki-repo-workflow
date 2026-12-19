"""Import an installer by hand (a vendor portal download, an internal build).

The same path as AutoPkg: makepkginfo writes the pkginfo, `installer`
stores the installer under its SHA-256 key, and the change goes to main in
a PR.

1. Optionally check the signature: a .pkg must be signed by the given
   Apple Developer team (pkgutil --check-signature).
2. makepkginfo FILE [its own options] → pkginfo.
3. name, version (optional overrides), catalogs = [the newest catalog of
   the lifecycle, e.g. testing], _metadata (created_by, creation_date).
4. Keys an admin set by hand on the previous version of the same item
   (description, category, requires, …) are carried over.
5. The installer is copied to the local pkgs/<subdir>/, the pkginfo
   written to pkgsinfo/<subdir>/<name>-<version>.plist, and both go through
   `installer.put_installers`, which uploads and rewrites the location.
"""

import datetime
import os
import plistlib
import re
import shutil
import subprocess

from . import __version__
from . import pkginfo as pi
from .installer import put_installers

MAKEPKGINFO = "/usr/local/munki/makepkginfo"

# Set by hand on an item, not derived from the installer: carried over from
# the newest existing version of the same name.
INHERITED_KEYS = (
    "blocking_applications", "category", "description", "developer", "display_name", "featured",
    "forced_install", "forced_uninstall", "icon_name", "localized_strings", "requires",
    "unattended_install", "unattended_uninstall", "unused_software_removal_info", "update_for",
    "zentral_monolith",
)


class ImporterError(Exception):
    pass


def check_pkg_signature(path, team_id):
    if not path.endswith(".pkg"):
        raise ImporterError("--team-id is only checked for .pkg files")
    p = subprocess.run(["/usr/sbin/pkgutil", "--check-signature", path], capture_output=True, text=True)
    out = p.stdout or ""
    if p.returncode != 0 or "signed by a developer certificate issued by Apple" not in out:
        raise ImporterError(f"{os.path.basename(path)}: not signed with a Developer ID certificate:\n{out.strip()}")
    m = re.search(r"1\. Developer ID Installer: .*\(([A-Z0-9]{10})\)", out)
    if not m or m.group(1) != team_id:
        found = m.group(1) if m else "none"
        raise ImporterError(f"{os.path.basename(path)}: signed by team {found}, expected {team_id}")
    return m.group(1)


def make_pkginfo(path, extra_args=(), makepkginfo=MAKEPKGINFO):
    p = subprocess.run([makepkginfo, *extra_args, path], capture_output=True)
    if p.returncode != 0:
        raise ImporterError(f"makepkginfo failed: {p.stderr.decode(errors='replace').strip()}")
    try:
        data = plistlib.loads(p.stdout)
    except Exception as e:
        raise ImporterError(f"makepkginfo gave no plist: {e}") from None
    if not isinstance(data, dict):
        raise ImporterError("makepkginfo gave no pkginfo dictionary")
    return data


def newest_existing(munki_repo, name):
    items = [i for i in pi.iter_pkgsinfo(munki_repo) if i.name == name]
    if not items:
        return None
    return max(items, key=lambda i: (pi.MunkiVersion(i.version), i.path))


def import_installer(config, store, path, *, name=None, version=None, subdir=None, catalog=None,
                     extra_args=(), makepkginfo=MAKEPKGINFO, now=None, log=print):
    """Returns (pkginfo path relative to the repo root, pkginfo dict, put results)."""
    munki_repo = config.munki_repo_path
    if not os.path.isfile(path):
        raise ImporterError(f"{path}: not a file")
    data = make_pkginfo(path, extra_args, makepkginfo)
    if data.get("uninstaller_item_location"):
        raise ImporterError("uninstaller items are not supported by import yet")
    if name:
        data["name"] = name
    if version:
        data["version"] = version
    if not data.get("name") or not data.get("version"):
        raise ImporterError("makepkginfo found no name or version: pass --name and --version")
    name, version = data["name"], str(data["version"])
    previous = newest_existing(munki_repo, name)
    if previous:
        for key in INHERITED_KEYS:
            if key in previous.data and key not in data:
                data[key] = previous.data[key]
        log(f"keys carried over from {previous.path}")
        if any(pi.MunkiVersion(i.version) == pi.MunkiVersion(version)
               for i in pi.iter_pkgsinfo(munki_repo) if i.name == name):
            raise ImporterError(f"{name} {version} is already in the repo")
    data["catalogs"] = [catalog or config.lifecycle.catalogs[-1]]
    if isinstance(data.get("zentral_monolith"), dict) and "shards" in data["zentral_monolith"] \
            and config.lifecycle.shards:
        s = config.lifecycle.shards
        data["zentral_monolith"]["shards"] = {"modulo": s.modulo, "default": s.default, "tags": dict(s.tags)}
    when = (now or datetime.datetime.now(datetime.UTC)).astimezone(datetime.UTC).replace(tzinfo=None,
                                                                                         microsecond=0)
    data["_metadata"] = {"created_by": f"munki-repo-workflow {__version__} import", "creation_date": when}
    subdir = (subdir or f"apps/{name}").strip("/")
    if ".." in subdir.split("/"):
        raise ImporterError("--subdir must stay inside the repo")
    file_name = os.path.basename(path)
    data["installer_item_location"] = f"{subdir}/{file_name}"
    local = os.path.join(munki_repo, "pkgs", subdir, file_name)
    os.makedirs(os.path.dirname(local), exist_ok=True)
    shutil.copyfile(path, local)
    safe = re.sub(r"[^A-Za-z0-9._ -]+", "-", f"{name}-{version}")
    pkginfo_path = os.path.join(munki_repo, "pkgsinfo", subdir, f"{safe}.plist")
    if os.path.exists(pkginfo_path):
        os.unlink(local)
        raise ImporterError(f"{pkginfo_path} exists")
    os.makedirs(os.path.dirname(pkginfo_path), exist_ok=True)
    pi.dump_plist(data, pkginfo_path)
    try:
        results = put_installers(pkginfo_path, munki_repo, store, log=log)
    except Exception:
        os.unlink(pkginfo_path)
        if os.path.exists(local):
            os.unlink(local)
        raise
    return pkginfo_path, pi.load_plist(pkginfo_path), results
