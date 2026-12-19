"""Prune: delete installers no pkginfo references any more.

docs/design.md, section 4:

- Referenced = every installer_item_location / uninstaller_item_location in
  the pkgsinfo of the default branch and of every open PR, read with
  `git ls-tree` / `git cat-file`, with no checkout. A pkginfo in no
  catalog still counts.
- Delete objects under pkgs/ that are unreferenced and older than the
  grace period (by LastModified). The grace period covers runs whose PR
  doesn't exist yet.
- Refuse to run when the referenced set looks wrong: no pkginfo on the
  default branch, a referenced installer missing from the bucket on more
  than a few pkginfo, or more candidates than max_deletes.
- Only keys under pkgs/ are ever deleted. The dry run (the default in the
  CLI) reports what would go.
"""

import datetime
import os
import plistlib
from dataclasses import dataclass, field

from . import pkginfo as pi

MISSING_TOLERANCE = 0.1  # refuse if more than 10% of the referenced keys are missing


class PruneError(Exception):
    pass


@dataclass
class PruneResult:
    refs: list = field(default_factory=list)
    referenced: int = 0
    objects: int = 0
    candidates: list = field(default_factory=list)  # ListedObject
    in_grace: list = field(default_factory=list)
    missing: list = field(default_factory=list)
    deleted: list = field(default_factory=list)
    errors: dict = field(default_factory=dict)


def referenced_at(git, ref, pkgsinfo_path):
    """{pkgs/<location>} for the pkgsinfo at a git ref."""
    blobs = git.ls_tree(ref, pkgsinfo_path)
    blobs = [(b, p) for b, p in blobs if not os.path.basename(p).startswith(".")]
    data = git.read_blobs([b for b, _ in blobs])
    keys, count = set(), 0
    for blob, _path in blobs:
        try:
            d = plistlib.loads(data[blob])
        except Exception:
            continue
        if not isinstance(d, dict):
            continue
        count += 1
        for _key, location, _hash, _size in pi.locations(d):
            keys.add("pkgs/" + location)
    return keys, count


def prune(git, store, pkgsinfo_path, refs, grace_days, max_deletes, dry_run=True, now=None, log=print):
    """refs: git refs to read, the default branch first."""
    now = now or datetime.datetime.now(datetime.UTC)
    result = PruneResult(refs=list(refs))
    referenced = set()
    for i, ref in enumerate(refs):
        keys, count = referenced_at(git, ref, pkgsinfo_path)
        if i == 0 and count == 0:
            raise PruneError(f"no pkginfo at {ref}:{pkgsinfo_path}; refusing to prune")
        log(f"{ref}: {count} pkginfo, {len(keys)} installer keys")
        referenced |= keys
    result.referenced = len(referenced)
    objects = store.objects("pkgs/")
    result.objects = len(objects)
    result.missing = sorted(referenced - set(objects))
    if referenced and len(result.missing) > max(3, MISSING_TOLERANCE * len(referenced)):
        raise PruneError(f"{len(result.missing)} of {len(referenced)} referenced installers are not in the "
                         "bucket listing: wrong bucket or prefix? refusing to prune")
    grace = datetime.timedelta(days=grace_days)
    for key, obj in sorted(objects.items()):
        if key in referenced or not key.startswith("pkgs/"):
            continue
        if obj.last_modified is None or obj.last_modified + grace > now:
            result.in_grace.append(obj)
        else:
            result.candidates.append(obj)
    log(f"bucket: {result.objects} objects under pkgs/, {result.referenced} referenced, "
        f"{len(result.candidates)} to delete, {len(result.in_grace)} unreferenced but in the grace period")
    if len(result.candidates) > max_deletes:
        raise PruneError(f"{len(result.candidates)} objects to delete, more than max_deletes ({max_deletes}); "
                         "check the dry-run report, then run with a higher --max-deletes")
    if dry_run:
        return result
    keys = [o.key for o in result.candidates]
    if any(not k.startswith("pkgs/") for k in keys):  # never; but never is the point
        raise PruneError("refusing to delete outside pkgs/")
    result.errors = store.delete(keys)
    result.deleted = [k for k in keys if k not in result.errors]
    for k in result.deleted:
        log(f"deleted {k}")
    for k, e in result.errors.items():
        log(f"not deleted {k}: {e}")
    return result


def report(result, dry_run):
    from .notify import md_table
    lines = [f"### Prune {'(dry run)' if dry_run else ''}".rstrip(), "",
             f"Refs: {', '.join(f'`{r}`' for r in result.refs)}", "",
             f"{result.objects} objects under `pkgs/`, {result.referenced} referenced.", ""]
    rows = [(f"`{o.key}`", o.size, o.last_modified.strftime("%Y-%m-%d") if o.last_modified else "")
            for o in result.candidates]
    if rows:
        lines += [f"{'Would delete' if dry_run else 'Deleted'}:", "", md_table(["Key", "Bytes", "Modified"], rows), ""]
    if result.missing:
        lines += ["Referenced but missing from the bucket:", ""] + [f"- `{k}`" for k in result.missing] + [""]
    if result.errors:
        lines += ["Errors:", ""] + [f"- `{k}`: {e}" for k, e in result.errors.items()]
    return "\n".join(lines)
