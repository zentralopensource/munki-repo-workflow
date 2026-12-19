import datetime
import json
import plistlib

import pytest
from conftest import git, read_plist, write_pkginfo

from munki_repo_workflow import lifecycle
from munki_repo_workflow.cli import main

NOW = datetime.datetime(2026, 12, 19, 12, 0, tzinfo=datetime.UTC)
OLD = datetime.datetime(2026, 12, 1)    # naive, as plistlib reads dates
RECENT = datetime.datetime(2026, 12, 15)
CANARY = {"modulo": 10, "default": 0, "tags": {"Canary": 10}}


def item(repo, rel, name, version, catalog="testing", created=OLD, **kw):
    return write_pkginfo(repo, rel, name=name, version=version, catalogs=[catalog],
                         _metadata={"creation_date": created}, **kw)


def test_promotion_rollout_and_pruning(customer_repo):
    root, config = customer_repo
    repo = root / "munki_repo"
    a1 = item(repo, "A-1.plist", "A", "1.0", "production")
    a2 = item(repo, "A-2.plist", "A", "1.10")                       # due: → production
    a3 = item(repo, "A-3.plist", "A", "1.9", "production")          # older than 1.10: deleted
    b1 = item(repo, "B-1.plist", "B", "2", "production")
    b2 = item(repo, "B-2.plist", "B", "3", created=RECENT)          # not due: B 2 stays
    c1 = item(repo, "C-1.plist", "C", "5", "production", installer_type="nopkg",
              zentral_monolith={"shards": CANARY})                  # due: → everyone
    c0 = item(repo, "C-0.plist", "C", "4", "production", installer_type="nopkg")
    d1 = write_pkginfo(repo, "D-1.plist", name="D", version="1", catalogs=["testing"])  # no _metadata
    e1 = item(repo, "E-1.plist", "E", "1", "beta")
    result = lifecycle.run(config, now=NOW, log=lambda m: None)
    changes = {(c.name, c.version): (c.action, c.detail) for c in result.changes}
    assert changes[("A", "1.10")] == ("promote", "catalog → production")
    assert changes[("A", "1.9")][0] == "delete" and changes[("A", "1.0")][0] == "delete"
    assert ("B", "3") not in changes and ("B", "2") not in changes  # B 3 not due yet: B 2 stays
    assert changes[("C", "5")] == ("rollout", "shards → everyone")
    assert changes[("C", "4")][0] == "delete"
    assert changes[("D", "1")] == ("skip", "no _metadata creation_date or rollout date")
    assert changes[("E", "1")] == ("skip", "unknown catalog beta")
    assert not a1.exists() and not a3.exists() and not c0.exists()
    assert b1.exists() and b2.exists() and d1.exists() and e1.exists()
    a2_data = read_plist(a2)
    assert a2_data["catalogs"] == ["production"]
    assert a2_data["_metadata"]["rollouts"] == [{"date": datetime.datetime(2026, 12, 19, 12, 0),
                                                 "catalog": "production"}]
    c1_data = read_plist(c1)
    assert c1_data["zentral_monolith"]["shards"] == {} and c1_data["catalogs"] == ["production"]
    assert len(result.edited) == 5


def test_last_rollout_wins_over_creation(customer_repo):
    root, config = customer_repo
    repo = root / "munki_repo"
    write_pkginfo(repo, "X.plist", name="X", version="1", catalogs=["production"],
                  zentral_monolith={"shards": CANARY},
                  _metadata={"creation_date": OLD, "rollouts": [{"date": RECENT, "shards": CANARY}]})
    result = lifecycle.run(config, now=NOW, dry_run=True, log=lambda m: None)
    assert result.edited == []


def test_dry_run_changes_nothing(customer_repo):
    root, config = customer_repo
    repo = root / "munki_repo"
    a1 = item(repo, "A-1.plist", "A", "1", "production")
    item(repo, "A-2.plist", "A", "2", "production")
    before = a1.read_bytes()
    result = lifecycle.run(config, now=NOW, dry_run=True, log=lambda m: None)
    assert [c.action for c in result.edited] == ["delete"]
    assert a1.read_bytes() == before


def state(root, recipe, name, at):
    path = root / "autopkg/download-state" / recipe / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "schema": "com.zentral.autopkg.download/v1", "recorded_at": at, "file_name": "F.dmg", "file_size": 1,
        "sha256": "a" * 64, "etag": '"x"', "last_modified": ""}))
    return path


def test_cli_lifecycle_pr(customer_repo, capsys):
    root, config = customer_repo
    repo = root / "munki_repo"
    item(repo, "A-1.plist", "A", "1", "production")
    item(repo, "A-2.plist", "A", "2")
    (root / "autopkg/RecipeOverrides/A.munki.recipe").write_bytes(plistlib.dumps({"Identifier": "local.munki.A"}))
    old = state(root, "local.munki.A", "1", "2026-01-01T00:00:00Z")
    new = state(root, "local.munki.A", "2", "2026-02-01T00:00:00Z")
    gone = state(root, "local.munki.Gone", "1", "2026-01-01T00:00:00Z")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "items")
    with pytest.raises(SystemExit) as e:
        main(["lifecycle", "--config", config.path, "--pr", "--no-pr", "--now", "2026-12-19T12:00:00"])
    err = capsys.readouterr().err
    assert e.value.code == 0, err
    assert git(root, "status", "--porcelain") == ""
    files = git(root, "ls-tree", "-r", "--name-only", "lifecycle/2026-12-19").split()
    assert "munki_repo/pkgsinfo/A-1.plist" not in files and "munki_repo/pkgsinfo/A-2.plist" in files
    assert str(new.relative_to(root)) in files
    assert str(old.relative_to(root)) not in files and str(gone.relative_to(root)) not in files
    log = git(root, "log", "-1", "--format=%s", "lifecycle/2026-12-19").strip()
    assert log == "Lifecycle 2026-12-19"
