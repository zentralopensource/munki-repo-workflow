import datetime
import os
import plistlib
import shutil
import subprocess

import pytest
from conftest import read_plist, sha256, write_pkginfo

from munki_repo_workflow import catalogs, check, importer
from munki_repo_workflow import pkginfo as pi
from munki_repo_workflow.store import FolderStore

MAKECATALOGS = "/usr/local/munki/makecatalogs"


def sample_repo(munki_repo):
    write_pkginfo(munki_repo, "apps/A-1.plist", name="A", version="1", catalogs=["production"],
                  installer_item_location="apps/A/" + "a" * 64 + "/A-1.pkg", installer_item_hash="a" * 64,
                  installer_item_size=1, notes="admin only", _metadata={"creation_date": datetime.datetime(2026, 1, 1)})
    write_pkginfo(munki_repo, "apps/A-2.plist", name="A", version="2", catalogs=["testing"],
                  installer_item_location="apps/A/A-2.pkg")
    write_pkginfo(munki_repo, "scripts/N-1.plist", name="N", version="1", catalogs=["testing", "production"],
                  installer_type="nopkg")
    write_pkginfo(munki_repo, "broken.plist", version="1")  # no name
    (munki_repo / "pkgsinfo" / ".hidden.plist").write_bytes(b"junk")
    (munki_repo / "pkgsinfo" / "junk.plist").write_bytes(b"not a plist")
    (munki_repo / "icons" / "A.png").write_bytes(b"png")


def test_make_catalogs(munki_repo):
    sample_repo(munki_repo)
    cats, errors = catalogs.make_catalogs(munki_repo)
    assert sorted(cats) == ["all", "production", "testing"]
    assert [i["name"] + i["version"] for i in cats["all"]] == ["A1", "A2", "N1"]
    assert [i["version"] for i in cats["production"]] == ["1", "1"]
    a1 = cats["all"][0]
    assert "notes" not in a1 and "_metadata" not in a1
    assert any("broken.plist: missing name" in e for e in errors)
    assert any("junk.plist: not a readable plist" in e for e in errors)
    assert not any(".hidden" in e for e in errors)


def test_build_writes_catalogs_and_icon_hashes(munki_repo):
    sample_repo(munki_repo)
    (munki_repo / "catalogs" / "old").write_bytes(plistlib.dumps([]))
    catalogs.build(munki_repo, log=lambda m: None)
    assert sorted(os.listdir(munki_repo / "catalogs")) == ["all", "production", "testing"]
    assert read_plist(munki_repo / "icons" / "_icon_hashes.plist") == {"A.png": sha256(b"png")}


def same_as_munki(munki_repo, tmp_path):
    """Build our catalogs and Munki's own (makecatalogs -s) from the same repo; compare."""
    theirs = tmp_path / "theirs"
    shutil.copytree(munki_repo, theirs)
    p = subprocess.run([MAKECATALOGS, "-s", str(theirs)], capture_output=True, text=True)
    catalogs.build(munki_repo, log=lambda m: None)
    names = sorted(os.listdir(theirs / "catalogs"))
    assert sorted(os.listdir(munki_repo / "catalogs")) == names

    def key(item):
        return item["name"], item["version"]
    for name in names:
        assert sorted(read_plist(munki_repo / "catalogs" / name), key=key) == \
            sorted(read_plist(theirs / "catalogs" / name), key=key)
    ours, theirs_hashes = munki_repo / "icons/_icon_hashes.plist", theirs / "icons/_icon_hashes.plist"
    assert ours.exists() == theirs_hashes.exists()
    if ours.exists():
        assert read_plist(ours) == read_plist(theirs_hashes)
    return p


@pytest.mark.requires("munki")
def test_same_catalogs_as_munki(munki_repo, tmp_path):
    sample_repo(munki_repo)
    p = same_as_munki(munki_repo, tmp_path)
    # exit status 1: it warns about broken.plist and junk.plist, as we do
    assert "broken.plist is missing name" in p.stdout + p.stderr


@pytest.mark.requires("munki")
def test_same_catalogs_as_munki_from_makepkginfo(munki_repo, tmp_path, installers):
    """pkgsinfo written by makepkginfo itself: receipts, installs, dates, every key it writes."""
    built = [(installers.pkg("Tool", "1.0"), "production"), (installers.pkg("Tool", "2.0"), "testing"),
             (installers.app_dmg("App", "1.0"), "testing")]
    for installer, catalog in built:
        data = importer.make_pkginfo(str(installer), ["--catalog", catalog])
        write_pkginfo(munki_repo, f"apps/{data['name']}-{data['version']}.plist", **data)
    p = same_as_munki(munki_repo, tmp_path)
    assert p.returncode == 0, p.stdout + p.stderr
    all_items = read_plist(munki_repo / "catalogs/all")
    assert sorted((i["name"], i["version"]) for i in all_items) == [("App", "1.0"), ("Tool", "1.0"), ("Tool", "2.0")]
    assert all("_metadata" not in i and (i.get("receipts") or i.get("installs")) for i in all_items)


def test_versions_compare_like_munki():
    v = pi.MunkiVersion
    assert v("1.10") > v("1.9")
    assert v("1.0") == v("1")
    assert v("2.0b1") < v("2.0b2")
    assert v("1.0.1") > v("1.0")
    assert v("10") > v("9.9.9")
    assert sorted(["1.2", "1.10", "1.9.1"], key=v) == ["1.2", "1.9.1", "1.10"]


def test_locations_and_hash():
    assert pi.locations({"installer_type": "nopkg", "installer_item_location": "x"}) == []
    assert pi.locations({"PackageCompleteURL": "https://x", "installer_item_location": "x"}) == []
    assert pi.locations({"installer_item_location": "a/b.pkg", "uninstaller_item_location": "a/u.pkg",
                         "installer_item_size": 3}) == [
        ("installer_item_location", "a/b.pkg", None, 3), ("uninstaller_item_location", "a/u.pkg", None, None)]
    assert pi.location_hash("apps/X/" + "f" * 64 + "/X.dmg") == "f" * 64
    assert pi.location_hash("apps/X/X.dmg") is None
    assert pi.size_matches(2048, 2) and pi.size_matches(4000, 3) and not pi.size_matches(10_000, 2)


def put(store, key, data):
    store.put_bytes(key, data)


def test_check_inventory(munki_repo, tmp_path):
    store = FolderStore(tmp_path / "bucket")
    good = b"x" * 2048
    h = sha256(good)
    put(store, f"pkgs/apps/G/{h}/G.pkg", good)
    put(store, "pkgs/apps/S/S.pkg", b"x" * 10_000)
    write_pkginfo(munki_repo, "G.plist", name="G", version="1", installer_item_location=f"apps/G/{h}/G.pkg",
                  installer_item_hash=h, installer_item_size=2)
    write_pkginfo(munki_repo, "S.plist", name="S", version="1", installer_item_location="apps/S/S.pkg",
                  installer_item_size=2)
    write_pkginfo(munki_repo, "M.plist", name="M", version="1", installer_item_location="apps/M/M.pkg")
    write_pkginfo(munki_repo, "H.plist", name="H", version="1", installer_item_location=f"apps/G/{h}/G.pkg",
                  installer_item_hash="0" * 64)
    write_pkginfo(munki_repo, "N.plist", name="N", version="1", installer_type="nopkg")
    write_pkginfo(munki_repo, "L.plist", name="L", version="1")
    problems = sorted(str(p) for p in catalogs.check_inventory(list(pi.iter_pkgsinfo(munki_repo)),
                                                               store.objects("pkgs/")))
    assert problems == [
        f"pkgsinfo/H.plist: apps/G/{h}/G.pkg: the hash in the key is not the pkginfo's installer_item_hash "
        + "0" * 64,
        "pkgsinfo/L.plist: no installer_item_location (and not a nopkg item)",
        "pkgsinfo/M.plist: installer_item_location apps/M/M.pkg is not in the bucket",
        "pkgsinfo/S.plist: apps/S/S.pkg is 10000 bytes in the bucket, but installer_item_size says 2 KiB",
    ]


def test_upload_tree(munki_repo, tmp_path):
    store = FolderStore(tmp_path / "bucket")
    write_pkginfo(munki_repo, "N.plist", name="N", version="1", catalogs=["testing"], installer_type="nopkg")
    (munki_repo / "icons" / "N.png").write_bytes(b"png")
    put(store, "catalogs/retired", plistlib.dumps([{"name": "old"}]))
    put(store, "icons/gone.png", b"old")
    catalogs.build(munki_repo, log=lambda m: None)

    dry = catalogs.upload_tree(munki_repo, store, dry_run=True, log=lambda m: None)
    assert sorted(dry.uploaded) == ["catalogs/all", "catalogs/testing", "icons/N.png", "icons/_icon_hashes.plist"]
    assert store.head("catalogs/all") is None

    first = catalogs.upload_tree(munki_repo, store, log=lambda m: None)
    assert first.uploaded == dry.uploaded and first.unchanged == 0
    assert first.emptied == ["catalogs/retired"] and first.stale == ["icons/gone.png"]
    assert read_plist(tmp_path / "bucket/catalogs/retired") == []
    assert read_plist(tmp_path / "bucket/catalogs/testing")[0]["name"] == "N"

    second = catalogs.upload_tree(munki_repo, store, log=lambda m: None)
    assert second.uploaded == [] and second.unchanged == 4


def test_check_repo(customer_repo, tmp_path):
    root, config = customer_repo
    repo = root / "munki_repo"
    store = FolderStore(tmp_path / "bucket")
    data = b"x" * 3000
    h = sha256(data)
    put(store, f"pkgs/apps/A/{h}/A.pkg", data)
    write_pkginfo(repo, "A-1.plist", name="A", version="1", catalogs=["testing"],
                  installer_item_location=f"apps/A/{h}/A.pkg", installer_item_hash=h, installer_item_size=2,
                  zentral_monolith={"shards": {"modulo": 10, "default": 0, "tags": {"Canary": 10}}})
    write_pkginfo(repo, "A-1-copy.plist", name="A", version="1", catalogs=["testing"], installer_type="nopkg")
    problems, warnings = check.check_repo(config, store, str(root / "autopkg/download-state"), log=lambda m: None)
    assert problems == []
    assert warnings == ["A 1 is in several pkginfo files: pkgsinfo/A-1-copy.plist, pkgsinfo/A-1.plist"]

    write_pkginfo(repo, "B.plist", name="B", catalogs=["beta"], installer_item_location="../B.pkg",
                  zentral_monolith={"shards": {"modulo": 5}})
    (repo / "pkgs/apps").mkdir(parents=True)
    (repo / "pkgs/apps/B.pkg").write_bytes(b"b")
    state = root / "autopkg/download-state/local.munki.B"
    state.mkdir(parents=True)
    (state / "bad.json").write_text('{"schema": "com.zentral.autopkg.download/v1"}')
    (state / "future.json").write_text('{"schema": "com.zentral.autopkg.download/v9"}')
    problems, warnings = check.check_repo(config, None, str(root / "autopkg/download-state"), log=lambda m: None)
    text = "\n".join(problems)
    assert "pkgsinfo/B.plist: missing version" in text
    assert "unknown catalogs ['beta']" in text
    assert "zentral_monolith.shards {'modulo': 5}" in text
    assert "installer_item_location is not a path inside pkgs/" in text
    assert "pkgs/apps/B.pkg: installers never go in git" in text
    assert "download-state/local.munki.B/bad.json: recorded_at missing" in text
    assert any("future.json: unknown schema" in w for w in warnings)
    assert "bucket not checked (no access)" in warnings
