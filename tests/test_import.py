"""`import`, with Munki's real makepkginfo on real installers (pkgbuild,
hdiutil) and the real pkgutil on a Developer ID signed package."""

import datetime
import hashlib
import os
import re
import urllib.request

import pytest
from conftest import git, sha256, write_pkginfo

from munki_repo_workflow import importer
from munki_repo_workflow.cli import main
from munki_repo_workflow.store import FolderStore

pytestmark = pytest.mark.requires("munki")

INSTALL_SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "workflow-scripts",
                              "install-macos-tools.sh")
MUNKI_TEAM_ID = "T4SK8ZXCXG"  # Developer ID Installer: Mac Admins Open Source


def pinned(tool):
    """(url, sha256) of a package install-macos-tools.sh pins."""
    with open(INSTALL_SCRIPT) as f:
        text = f.read()
    return (re.search(rf"^{tool}_URL=(\S+)$", text, re.M).group(1),
            re.search(rf"^{tool}_SHA256=([0-9a-f]{{64}})$", text, re.M).group(1))


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@pytest.fixture(scope="session")
def signed_pkg(request):
    """munkitools, the package install-macos-tools.sh pins: Developer ID
    signed and notarized. Downloaded once into pytest's cache (21 MB)."""
    url, digest = pinned("MUNKI")
    path = request.config.cache.mkdir("signed-pkg") / os.path.basename(url)
    if not path.exists() or file_sha256(path) != digest:
        part = path.with_suffix(".part")
        with urllib.request.urlopen(url, timeout=120) as r, open(part, "wb") as f:
            while chunk := r.read(1 << 20):
                f.write(chunk)
        assert file_sha256(part) == digest, f"{url}: not the pinned package"
        part.rename(path)
    return str(path)


def test_import(customer_repo, tmp_path, installers):
    root, config = customer_repo
    write_pkginfo(root / "munki_repo", "apps/Tool/Tool-1.0.plist", name="Tool", version="1.0",
                  catalogs=["production"], description="Our tool", category="Utilities", installer_type="nopkg",
                  zentral_monolith={"shards": {"modulo": 10, "default": 0, "tags": {"Canary": 10}}})
    installer = installers.pkg("Tool", "2.0")
    data = installer.read_bytes()
    store = FolderStore(tmp_path / "bucket")
    now = datetime.datetime(2026, 12, 19, 9, 30, tzinfo=datetime.UTC)
    path, pkginfo, results = importer.import_installer(config, store, str(installer),
                                                       extra_args=["--unattended_install"], now=now,
                                                       log=lambda m: None)
    key = f"apps/Tool/{sha256(data)}/Tool-2.0.pkg"
    assert path.endswith("munki_repo/pkgsinfo/apps/Tool/Tool-2.0.plist")
    # from makepkginfo: name and version read from the package, its receipt, the option passed through
    assert (pkginfo["name"], pkginfo["version"]) == ("Tool", "2.0")
    assert pkginfo["receipts"][0]["packageid"] == "com.example.tool"
    assert pkginfo["unattended_install"] is True
    assert pkginfo["installer_item_hash"] == sha256(data)
    # ours: the bucket location, the newest catalog, carried-over keys, the config's shards
    assert pkginfo["installer_item_location"] == key and pkginfo["catalogs"] == ["testing"]
    assert pkginfo["description"] == "Our tool" and pkginfo["category"] == "Utilities"
    assert pkginfo["_metadata"]["creation_date"] == datetime.datetime(2026, 12, 19, 9, 30)
    assert pkginfo["zentral_monolith"]["shards"]["tags"] == {"Canary": 10}
    assert [r.status for r in results] == ["stored"]
    assert (tmp_path / "bucket/pkgs" / key).read_bytes() == data
    assert not (root / "munki_repo/pkgs/apps/Tool/Tool-2.0.pkg").exists()

    with pytest.raises(importer.ImporterError, match="already in the repo"):
        importer.import_installer(config, store, str(installer), log=lambda m: None)


def test_cli_import_commits_a_branch(customer_repo, installers, capsys):
    root, config = customer_repo
    dmg = installers.app_dmg("Thing", "3")
    with pytest.raises(SystemExit) as e:
        main(["import", str(dmg), "--config", config.path, "--no-pr", "--json"])
    out, err = capsys.readouterr()
    assert e.value.code == 0, err
    assert git(root, "status", "--porcelain") == ""
    files = git(root, "ls-tree", "-r", "--name-only", "import/Thing-3").split()
    assert "munki_repo/pkgsinfo/apps/Thing/Thing-3.plist" in files  # name and version from the app in the DMG
    assert git(root, "log", "-1", "--format=%s", "import/Thing-3").strip() == "Import Thing 3"
    assert not (root / "munki_repo/pkgsinfo/apps/Thing/Thing-3.plist").exists()  # on the branch only


def test_signature_check(signed_pkg, installers, tmp_path):
    assert importer.check_pkg_signature(signed_pkg, MUNKI_TEAM_ID) == MUNKI_TEAM_ID
    with pytest.raises(importer.ImporterError, match=f"signed by team {MUNKI_TEAM_ID}, expected ZZZZZ99999"):
        importer.check_pkg_signature(signed_pkg, "ZZZZZ99999")
    unsigned = "(?s)not signed with a Developer ID certificate:.*Status: no signature"
    with pytest.raises(importer.ImporterError, match=unsigned):
        importer.check_pkg_signature(str(installers.pkg("Tool", "1.0")), MUNKI_TEAM_ID)
    with pytest.raises(importer.ImporterError, match="only checked for .pkg"):
        importer.check_pkg_signature(str(installers.app_dmg("App", "1.0")), MUNKI_TEAM_ID)


def test_cli_import_refuses_an_unsigned_package(customer_repo, installers, capsys):
    root, config = customer_repo
    with pytest.raises(SystemExit) as e:
        main(["import", str(installers.pkg("Tool", "1.0")), "--team-id", MUNKI_TEAM_ID, "--config", config.path,
              "--no-pr"])
    assert e.value.code != 0 and "not signed with a Developer ID certificate" in capsys.readouterr().err
    assert git(root, "status", "--porcelain") == "" and "import/" not in git(root, "branch")


def test_makepkginfo_failures(tmp_path):
    notes = tmp_path / "notes.txt"
    notes.write_text("not an installer")
    with pytest.raises(importer.ImporterError, match="makepkginfo failed: ERROR: .*notes.txt is not a supported "
                                                     "installer item"):
        importer.make_pkginfo(str(notes))
    bad = tmp_path / "Bad.pkg"  # a download that went wrong: an HTML page named .pkg
    bad.write_bytes(b"<html>Service unavailable</html>")
    with pytest.raises(importer.ImporterError, match="(?s)makepkginfo failed: .*Bad.pkg"):
        importer.make_pkginfo(str(bad))
