import json

import pytest
from conftest import add_import, read_plist, sha256

from munki_repo_workflow import config
from munki_repo_workflow.cli import main


def run(capsys, *argv):
    with pytest.raises(SystemExit) as e:
        main(list(argv))
    out, err = capsys.readouterr()
    return e.value.code, out, err


def write_config(root, bucket_url, extra=""):
    path = root / config.CONFIG_NAME
    path.write_text(f'schema = "{config.SCHEMA}"\n[bucket]\nurl = "{bucket_url}"\n{extra}')
    return path


def test_config_check(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv(config.CONFIG_ENV, raising=False)
    path = write_config(tmp_path, "s3://acme/repo", "[zentral]\nfqdn = 'acme.zentral.cloud'\nrepository_id = 1\n")
    monkeypatch.chdir(tmp_path)
    status, _, err = run(capsys, "config", "check")
    assert status == 0
    assert f"{path}: OK" in err and "acme.zentral.cloud, repository 1" in err


def test_config_check_error(tmp_path, capsys):
    path = write_config(tmp_path, "https://nope")
    status, _, err = run(capsys, "config", "check", "--config", str(path))
    assert status == 1
    assert err.startswith("error: ") and "s3://bucket" in err


def test_installer_put_with_bucket(munki_repo, tmp_path, capsys):
    pkginfo = add_import(munki_repo, "apps/A/A-1.pkg", b"data")
    status, out, err = run(capsys, "installer", "put", "--pkginfo", str(pkginfo), "--munki-repo", str(munki_repo),
                           "--bucket", f"file://{tmp_path}/bucket", "--json")
    assert status == 0, err
    result = json.loads(out)
    key = f"apps/A/{sha256(b'data')}/A-1.pkg"
    assert result["results"] == [{"location_key": "installer_item_location", "location": key,
                                  "status": "stored", "sha256": sha256(b"data"), "size": 4}]
    assert read_plist(pkginfo)["installer_item_location"] == key
    assert "stored: file://" in err


def test_installer_put_finds_config_from_munki_repo(munki_repo, tmp_path, capsys, monkeypatch):
    monkeypatch.delenv(config.CONFIG_ENV, raising=False)
    monkeypatch.chdir(tmp_path)  # not inside the repo: found from --munki-repo
    write_config(munki_repo.parent, f"file://{tmp_path}/bucket")
    pkginfo = add_import(munki_repo, "apps/A/A-1.pkg", b"data")
    status, _, err = run(capsys, "installer", "put", "--pkginfo", str(pkginfo), "--munki-repo", str(munki_repo))
    assert status == 0, err
    assert (tmp_path / f"bucket/pkgs/apps/A/{sha256(b'data')}/A-1.pkg").exists()


def test_installer_put_errors(munki_repo, tmp_path, capsys, monkeypatch):
    monkeypatch.delenv(config.CONFIG_ENV, raising=False)
    pkginfo = add_import(munki_repo, "apps/A/A-1.pkg", b"data", installer_item_hash="0" * 64)
    status, _, err = run(capsys, "installer", "put", "--pkginfo", str(pkginfo), "--bucket", f"file://{tmp_path}")
    assert (status, err.strip()) == (1, "error: --bucket needs --munki-repo")
    status, _, err = run(capsys, "installer", "put", "--pkginfo", str(pkginfo), "--munki-repo", str(munki_repo),
                         "--bucket", f"file://{tmp_path}/bucket")
    assert status == 1 and "does not match installer_item_hash" in err


def test_installer_put_no_credentials(munki_repo, capsys, aws_env, monkeypatch):
    for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.delenv(key)
    pkginfo = add_import(munki_repo, "apps/A/A-1.pkg", b"data")
    status, _, err = run(capsys, "installer", "put", "--pkginfo", str(pkginfo), "--munki-repo", str(munki_repo),
                         "--bucket", "s3://bucket")
    assert status == 1
    assert err.startswith("error: Unable to locate credentials")
    assert "Traceback" not in err
