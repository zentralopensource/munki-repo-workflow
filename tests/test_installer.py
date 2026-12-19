import os
import plistlib

import pytest
from conftest import BUCKET, add_import, read_plist, sha256

from munki_repo_workflow.installer import (
    ALREADY_PRESENT,
    NO_LOCAL_FILE,
    STORED,
    InstallerError,
    hashed_location,
    put_installers,
)
from munki_repo_workflow.store import FolderStore, S3Store


def test_hashed_location():
    h = "a" * 64
    assert hashed_location("apps/Firefox/Firefox-146.0.dmg", h) == f"apps/Firefox/{h}/Firefox-146.0.dmg"
    assert hashed_location(f"apps/Firefox/{h}/Firefox-146.0.dmg", h) == f"apps/Firefox/{h}/Firefox-146.0.dmg"
    assert hashed_location("Top.pkg", h) == f"{h}/Top.pkg"


def test_put_and_reimport(munki_repo, tmp_path):
    store = FolderStore(tmp_path / "bucket")
    data = b"firefox installer"
    pkginfo = add_import(munki_repo, "apps/Firefox/Firefox-146.0.dmg", data)
    key = f"apps/Firefox/{sha256(data)}/Firefox-146.0.dmg"

    results = put_installers(pkginfo, munki_repo, store)
    assert [(r.location_key, r.location, r.status) for r in results] == [
        ("installer_item_location", key, STORED)]
    assert read_plist(pkginfo)["installer_item_location"] == key
    assert (tmp_path / "bucket/pkgs" / key).read_bytes() == data
    assert not (munki_repo / "pkgs/apps").exists()  # emptied folders pruned
    assert (munki_repo / "pkgs").is_dir()           # pkgs/ itself kept

    # run again: nothing local, nothing to do
    assert put_installers(pkginfo, munki_repo, store)[0].status == NO_LOCAL_FILE

    # re-import after a rejected PR: same file, fresh pkginfo
    pkginfo = add_import(munki_repo, "apps/Firefox/Firefox-146.0.dmg", data)
    assert put_installers(pkginfo, munki_repo, store)[0].status == ALREADY_PRESENT
    assert read_plist(pkginfo)["installer_item_location"] == key


def test_hash_mismatch_changes_nothing(munki_repo, tmp_path):
    store = FolderStore(tmp_path / "bucket")
    pkginfo = add_import(munki_repo, "apps/A/A-1.pkg", b"real", installer_item_hash="0" * 64)
    before = pkginfo.read_bytes()
    with pytest.raises(InstallerError, match="does not match installer_item_hash"):
        put_installers(pkginfo, munki_repo, store)
    assert pkginfo.read_bytes() == before
    assert (munki_repo / "pkgs/apps/A/A-1.pkg").exists()
    assert store.list() == {}


def test_missing_hash_is_added(munki_repo, tmp_path):
    store = FolderStore(tmp_path / "bucket")
    pkginfo = add_import(munki_repo, "apps/A/A-1.pkg", b"data", installer_item_hash=None)
    put_installers(pkginfo, munki_repo, store)
    assert read_plist(pkginfo)["installer_item_hash"] == sha256(b"data")


def test_installer_and_uninstaller(munki_repo, tmp_path):
    store = FolderStore(tmp_path / "bucket")
    pkginfo = add_import(munki_repo, "apps/A/A-1.pkg", b"install", uninstaller_item_location="apps/A/Un-1.pkg")
    (munki_repo / "pkgs/apps/A/Un-1.pkg").write_bytes(b"uninstall")
    results = put_installers(pkginfo, munki_repo, store)
    assert [r.status for r in results] == [STORED, STORED]
    p = read_plist(pkginfo)
    assert p["uninstaller_item_location"] == f"apps/A/{sha256(b'uninstall')}/Un-1.pkg"
    assert p["uninstaller_item_hash"] == sha256(b"uninstall")
    assert not (munki_repo / "pkgs/apps").exists()


def test_installer_and_uninstaller_same_file(munki_repo, tmp_path):
    store = FolderStore(tmp_path / "bucket")
    pkginfo = add_import(munki_repo, "apps/A/A-1.pkg", b"both", uninstaller_item_location="apps/A/A-1.pkg")
    results = put_installers(pkginfo, munki_repo, store)
    assert [r.status for r in results] == [STORED, ALREADY_PRESENT]
    assert len({r.location for r in results}) == 1


@pytest.mark.parametrize("location", ["../../etc/x.pkg", "/abs/x.pkg", "apps//x.pkg"])
def test_bad_location(munki_repo, tmp_path, location):
    pkginfo = add_import(munki_repo, "apps/A/A-1.pkg", b"x", pkginfo_name="A.plist")
    p = read_plist(pkginfo)
    p["installer_item_location"] = location
    pkginfo.write_bytes(plistlib.dumps(p))
    with pytest.raises(InstallerError, match="not a path inside pkgs"):
        put_installers(pkginfo, munki_repo, FolderStore(tmp_path / "bucket"))


def test_unreadable_pkginfo(munki_repo, tmp_path):
    bad = munki_repo / "pkgsinfo/bad.plist"
    bad.write_text("not a plist")
    with pytest.raises(InstallerError, match="cannot read pkginfo"):
        put_installers(bad, munki_repo, FolderStore(tmp_path / "bucket"))


def test_s3_store_failure_keeps_local_state(munki_repo, s3):
    store = S3Store("no-such-bucket", client=s3)
    pkginfo = add_import(munki_repo, "apps/A/A-1.pkg", b"data")
    before = pkginfo.read_bytes()
    with pytest.raises(Exception, match="NoSuchBucket"):
        put_installers(pkginfo, munki_repo, store)
    assert pkginfo.read_bytes() == before
    assert (munki_repo / "pkgs/apps/A/A-1.pkg").exists()


def test_s3_store(munki_repo, s3):
    store = S3Store(BUCKET, "repo", client=s3)
    data = os.urandom(5000)
    pkginfo = add_import(munki_repo, "apps/A/A-1.pkg", data)
    assert put_installers(pkginfo, munki_repo, store)[0].status == STORED
    s3.head_object(Bucket=BUCKET, Key=f"repo/pkgs/apps/A/{sha256(data)}/A-1.pkg")
