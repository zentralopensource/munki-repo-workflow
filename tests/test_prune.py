import datetime
import os
import time

import pytest
from conftest import git, sha256, write_pkginfo

from munki_repo_workflow import prune
from munki_repo_workflow.cli import main
from munki_repo_workflow.git import Git
from munki_repo_workflow.store import FolderStore

NOW = datetime.datetime.now(datetime.UTC)


def key(name, data):
    return f"apps/{name}/{sha256(data)}/{name}.pkg"


def age(store, k, days):
    t = time.time() - days * 86400
    os.utime(os.path.join(store.root, k), (t, t))


@pytest.fixture
def setup(customer_repo, tmp_path):
    """main references A and N (nopkg); an open PR references B; C is orphaned
    (old), D is orphaned but recent."""
    root, config = customer_repo
    repo = root / "munki_repo"
    store = FolderStore(tmp_path / "bucket")
    for name in "ABCD":
        data = name.encode() * 10
        store.put_bytes("pkgs/" + key(name, data), data)
        age(store, "pkgs/" + key(name, data), 30 if name != "D" else 1)
    store.put_bytes("catalogs/all", b"never touched")
    age(store, "catalogs/all", 30)
    write_pkginfo(repo, "A.plist", name="A", version="1", installer_item_location=key("A", b"A" * 10))
    write_pkginfo(repo, "N.plist", name="N", version="1", installer_type="nopkg", installer_item_location="ignored")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "A")
    git(root, "push", "-q", "origin", "main")
    git(root, "checkout", "-q", "-b", "pr")
    write_pkginfo(repo, "B.plist", name="B", version="1", installer_item_location=key("B", b"B" * 10))
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "B")
    pr_head = git(root, "rev-parse", "HEAD").strip()
    git(root, "checkout", "-q", "main")
    return root, config, store, pr_head


def test_prune(setup):
    root, config, store, pr_head = setup
    g = Git(root)
    result = prune.prune(g, store, "munki_repo/pkgsinfo", ["main", pr_head], 7, 10, dry_run=True, log=lambda m: None)
    assert [o.key for o in result.candidates] == ["pkgs/" + key("C", b"C" * 10)]
    assert [o.key for o in result.in_grace] == ["pkgs/" + key("D", b"D" * 10)]
    assert result.referenced == 2 and result.objects == 4 and result.missing == []
    assert store.head("pkgs/" + key("C", b"C" * 10)) is not None  # dry run

    result = prune.prune(g, store, "munki_repo/pkgsinfo", ["main", pr_head], 7, 10, dry_run=False,
                         log=lambda m: None)
    assert result.deleted == ["pkgs/" + key("C", b"C" * 10)]
    assert sorted(store.list()) == sorted(["catalogs/all"] + ["pkgs/" + key(n, n.encode() * 10) for n in "ABD"])
    assert "Deleted:" in prune.report(result, dry_run=False)


def test_without_the_pr_its_installer_would_go(setup):
    root, config, store, _ = setup
    result = prune.prune(Git(root), store, "munki_repo/pkgsinfo", ["main"], 7, 10, log=lambda m: None)
    assert sorted(o.key for o in result.candidates) == ["pkgs/" + key(n, n.encode() * 10) for n in "BC"]


def test_guards(setup, tmp_path):
    root, config, store, pr_head = setup
    g = Git(root)
    with pytest.raises(prune.PruneError, match="more than max_deletes"):
        prune.prune(g, store, "munki_repo/pkgsinfo", ["main"], 7, 1, log=lambda m: None)
    with pytest.raises(prune.PruneError, match="no pkginfo"):
        prune.prune(g, store, "munki_repo/nope", ["main"], 7, 10, log=lambda m: None)
    empty = FolderStore(tmp_path / "other-bucket")
    for i in range(5):
        write_pkginfo(root / "munki_repo", f"M{i}.plist", name=f"M{i}", version="1",
                      installer_item_location=f"apps/M{i}.pkg")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "more")
    with pytest.raises(prune.PruneError, match="wrong bucket or prefix"):
        prune.prune(g, empty, "munki_repo/pkgsinfo", ["main"], 7, 10, log=lambda m: None)


def test_cli_prune(setup, capsys):
    root, config, store, pr_head = setup
    with pytest.raises(SystemExit) as e:
        main(["prune", "--config", config.path, "--dry-run", "--no-open-prs", "--json"])
    out, err = capsys.readouterr()
    assert e.value.code == 0, err
    assert "refs/remotes/origin/main: 2 pkginfo" in err
    import json
    assert json.loads(out)["candidates"] == ["pkgs/" + key(n, n.encode() * 10) for n in "BC"]


def test_cli_prune_now(setup, capsys):
    """--now runs as a later date: D (1 day old) leaves its grace period."""
    root, config, store, pr_head = setup
    later = (NOW + datetime.timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S")  # no offset: UTC
    with pytest.raises(SystemExit) as e:
        main(["prune", "--config", config.path, "--dry-run", "--no-open-prs", "--json",
              "--grace-days", "1", "--now", later])
    out, err = capsys.readouterr()
    assert e.value.code == 0, err
    import json
    assert json.loads(out)["candidates"] == ["pkgs/" + key(n, n.encode() * 10) for n in "BCD"]


@pytest.mark.parametrize("option", ["--grace-days", "--max-deletes"])
def test_cli_prune_overrides_are_at_least_1(setup, capsys, option):
    """0 used to fall back to the config silently."""
    root, config, store, pr_head = setup
    with pytest.raises(SystemExit) as e:
        main(["prune", "--config", config.path, "--dry-run", "--no-open-prs", option, "0"])
    assert e.value.code == 2
    assert "must be at least 1, not 0" in capsys.readouterr().err
