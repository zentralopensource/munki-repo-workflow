"""Lifecycle: catalog promotion, shard rollout, pruning of old pkgsinfo.

The catalogs, delay and shards come from the config. For each item name, newest
version first:

- an item with zentral_monolith.shards moves one step down the shard
  ladder ([{} (everyone), the configured shards]) once its last rollout
  is older than the delay; any other item moves one catalog down the
  config's list (promoted towards the first: production, testing), the same way
- a rollout is recorded in _metadata.rollouts
- once a version is fully rolled out (first catalog, or shards {}), every
  older version's pkginfo is deleted

It edits pkgsinfo only. It never deletes an installer: the prune job does,
once no pkginfo on main or on an open PR references it. Items without an
installer (nopkg) are handled like any other.

It also clears the download state: every entry but the newest per recipe
and file, and the entries of recipes that have no override any more.
"""

import datetime
import os
from dataclasses import dataclass, field

from . import autopkg as ap
from . import downloadstate as ds
from . import pkginfo as pi
from .check import shard_options


@dataclass
class Change:
    path: str
    name: str
    version: str
    action: str   # promote, rollout, delete, skip
    detail: str = ""


@dataclass
class LifecycleResult:
    changes: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    state_deleted: list = field(default_factory=list)

    @property
    def edited(self):
        return [c for c in self.changes if c.action in ("promote", "rollout", "delete")]


def last_rollout(data):
    """The date of the last rollout (or the creation date), aware, or None."""
    metadata = data.get("_metadata")
    if not isinstance(metadata, dict):
        return None
    dates = [r.get("date") for r in metadata.get("rollouts") or [] if isinstance(r, dict)]
    dates = [d for d in dates if isinstance(d, datetime.datetime)]
    when = max(dates) if dates else metadata.get("creation_date")
    if not isinstance(when, datetime.datetime):
        return None
    return when if when.utcoffset() is not None else when.replace(tzinfo=datetime.UTC)


def _plist_date(now):
    # plistlib writes naive datetimes as UTC
    return now.astimezone(datetime.UTC).replace(tzinfo=None, microsecond=0)


def step(data, config, now):
    """Move one step if due. Returns (rank after, changed, detail); rank 0 is
    fully rolled out. Raises ValueError when the item can't be handled."""
    delay = datetime.timedelta(days=config.lifecycle.rollout_delay_days)
    zm = data.get("zentral_monolith")
    if isinstance(zm, dict) and "shards" in zm:
        ladder = shard_options(config)
        if zm["shards"] not in ladder:
            raise ValueError(f"unknown shards {zm['shards']}")
        rank = ladder.index(zm["shards"])
        if rank == 0:
            return 0, False, ""
        when = last_rollout(data)
        if when is None:
            raise ValueError("no _metadata creation_date or rollout date")
        if when + delay >= now:
            return rank, False, f"rollout due {(when + delay).date()}"
        new = ladder[rank - 1]
        zm["shards"] = new
        data.setdefault("_metadata", {}).setdefault("rollouts", []).append({"date": _plist_date(now), "shards": new})
        return rank - 1, True, f"shards → {new or 'everyone'}"
    catalogs = data.get("catalogs")
    order = list(config.lifecycle.catalogs)
    if not isinstance(catalogs, list) or len(catalogs) != 1:
        raise ValueError(f"catalogs must be one catalog, not {catalogs}")
    if catalogs[0] not in order:
        raise ValueError(f"unknown catalog {catalogs[0]}")
    rank = order.index(catalogs[0])
    if rank == 0:
        return 0, False, ""
    when = last_rollout(data)
    if when is None:
        raise ValueError("no _metadata creation_date or rollout date")
    if when + delay >= now:
        return rank, False, f"promotion due {(when + delay).date()}"
    new = order[rank - 1]
    data["catalogs"] = [new]
    data.setdefault("_metadata", {}).setdefault("rollouts", []).append({"date": _plist_date(now), "catalog": new})
    return rank - 1, True, f"catalog → {new}"


def run(config, now=None, dry_run=False, log=print):
    now = now or datetime.datetime.now(datetime.UTC)
    munki_repo = config.munki_repo_path
    result = LifecycleResult()
    by_name = {}
    for item in pi.iter_pkgsinfo(munki_repo, result.warnings):
        by_name.setdefault(item.name, []).append(item)
    for name in sorted(by_name, key=str.lower):
        items = sorted(by_name[name], key=lambda i: (pi.MunkiVersion(i.version), i.path), reverse=True)
        rolled_out = False
        for item in items:
            if rolled_out:
                result.changes.append(Change(item.path, name, item.version, "delete",
                                             "a newer version is fully rolled out"))
                if not dry_run:
                    os.unlink(os.path.join(munki_repo, item.path))
                continue
            try:
                rank, changed, detail = step(item.data, config, now)
            except ValueError as e:
                result.changes.append(Change(item.path, name, item.version, "skip", str(e)))
                result.warnings.append(f"{item.path}: {e}; left as is")
                continue
            if changed:
                action = "rollout" if "shards" in detail else "promote"
                result.changes.append(Change(item.path, name, item.version, action, detail))
                if not dry_run:
                    pi.dump_plist(item.data, os.path.join(munki_repo, item.path))
            if rank == 0:
                rolled_out = True
    layout = ap.Layout(config.root)
    keep = set()
    for path in ap.overrides(layout).values():
        try:
            keep.add(ap.recipe_identifier(path))
        except Exception as e:
            result.warnings.append(f"{path}: {e}")
    if os.path.isdir(layout.overrides_dir):
        result.state_deleted = ds.cleanup(layout.state_dir, keep)
        if not dry_run:
            for path in result.state_deleted:
                os.unlink(path)
                try:
                    os.rmdir(os.path.dirname(path))
                except OSError:
                    pass
    for c in result.edited:
        log(f"{c.action:8} {c.name} {c.version}: {c.detail}")
    if result.state_deleted:
        log(f"download state: {len(result.state_deleted)} old entries {'to delete' if dry_run else 'deleted'}")
    return result


def pr_body(result, root):
    from .notify import md_table
    lines = ["Lifecycle: promotions, rollouts and pruning of old versions.", ""]
    if result.edited:
        lines += [md_table(["Item", "Version", "Change", "Detail"],
                           [(c.name, c.version, c.action, c.detail) for c in result.edited]), ""]
    if result.state_deleted:
        lines += [f"Download state: {len(result.state_deleted)} entries deleted (older entries, and recipes "
                  "without an override).", ""]
    skipped = [c for c in result.changes if c.action == "skip"]
    if skipped:
        lines += ["Left as is:", ""] + [f"- `{c.path}`: {c.detail}" for c in skipped] + [""]
    lines.append("Installers are not deleted here: the prune job removes them from the bucket once no "
                 "pkginfo references them.")
    return "\n".join(lines)
