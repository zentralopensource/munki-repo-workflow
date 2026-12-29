import datetime
import json
import os

import pytest
from conftest import sha256

from munki_repo_workflow import downloadstate as ds


def entry(name="App.dmg", at="2026-11-17T15:17:00Z", **kw):
    e = {"schema": ds.STATE_SCHEMA, "recorded_at": at, "file_name": name, "file_size": 4096,
         "sha256": "8f" * 32, "etag": '"e"', "last_modified": "Tue, 10 Nov 2026 04:17:07 GMT"}
    e.update(kw)
    return e


def write(state_dir, recipe, filename, e):
    path = state_dir / recipe / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(e))
    return path


def test_validate():
    assert ds.validate_entry(entry()) == []
    assert "file_name must be a plain file name" in ds.validate_entry(entry(name="../x"))
    assert "sha256 must be 64 lowercase hex digits" in ds.validate_entry(entry(sha256="ABC"))
    assert "etag or last_modified needed" in ds.validate_entry(entry(etag="", last_modified=""))
    assert "unknown keys: url" in ds.validate_entry(entry(url="https://x"))
    assert "file_size missing or not a int" in ds.validate_entry(entry(file_size=True))


def test_newest_wins_whatever_the_order(tmp_path):
    write(tmp_path, "r", "b.json", entry(at="2026-01-02T00:00:00Z", file_size=2))
    write(tmp_path, "r", "a.json", entry(at="2026-01-03T00:00:00Z", file_size=3))
    write(tmp_path, "r", "c.json", entry(name="Other.zip", at="2026-01-01T00:00:00Z"))
    write(tmp_path, "r", "v2.json", entry(schema="com.zentral.autopkg.download/v2", at="2030-01-01T00:00:00Z"))
    write(tmp_path, "r", "bad.json", {"schema": ds.STATE_SCHEMA})
    newest = ds.newest_entries(tmp_path, "r")
    assert newest["App.dmg"][1]["file_size"] == 3 and set(newest) == {"App.dmg", "Other.zip"}


@pytest.mark.requires("macos")
def test_restore_save_round_trip(tmp_path):
    state, downloads = tmp_path / "state", tmp_path / "cache/r/downloads"
    write(state, "r", "x.json", entry())
    assert ds.restore(state, "r", downloads) == ["App.dmg"]
    path = downloads / "App.dmg"
    assert ds.is_placeholder(path) and os.path.getsize(path) == 4096
    assert json.loads((downloads / "App.dmg.info.json").read_text()) == {
        "http_headers": {"ETag": '"e"', "Last-Modified": "Tue, 10 Nov 2026 04:17:07 GMT"}}
    # AutoPkg 2.9 reads the headers from these xattrs (test_autopkg: the 304 after a restore)
    assert ds.get_xattr(str(path), "com.github.autopkg.etag") == '"e"'
    assert ds.get_xattr(str(path), "com.github.autopkg.last-modified") == "Tue, 10 Nov 2026 04:17:07 GMT"
    assert ds.restore(state, "r", downloads) == []  # never replaces a file
    # a placeholder is never saved; a real download is
    assert ds.save(state, "r", [str(path)]) == []
    path.write_bytes(b"real")
    now = datetime.datetime(2026, 12, 1, 8, 0, tzinfo=datetime.UTC)
    [saved] = ds.save(state, "r", [str(path)], now=now)
    assert os.path.basename(saved) == f"20261201T080000Z-{sha256(b'real')[:12]}.json"
    e = json.loads(open(saved).read())
    assert e["sha256"] == sha256(b"real") and e["file_size"] == 4 and e["recorded_at"] == "2026-12-01T08:00:00Z"
    assert ds.validate_entry(e) == []


@pytest.mark.requires("macos")
def test_headers_from_xattrs_when_no_info_json(tmp_path):
    path = tmp_path / "App.dmg"
    path.write_bytes(b"x")
    assert ds.read_headers(str(path)) == ("", "")
    ds.set_xattr(str(path), "com.github.autopkg.etag", '"x"')
    assert ds.read_headers(str(path)) == ('"x"', "")
    assert ds.save(tmp_path / "state", "r", [str(path)])  # 2.9: headers only in xattrs


@pytest.mark.requires("macos")
def test_headers_of_an_update_over_a_placeholder(tmp_path):
    state, downloads = tmp_path / "state", tmp_path / "downloads"
    write(state, "r", "x.json", entry())
    ds.restore(state, "r", downloads)
    path = downloads / "App.dmg"

    def download():  # AutoPkg moves a new file into place: the placeholder's xattrs are gone
        path.unlink()
        path.write_bytes(b"real")

    # 2.9 writes the new headers as xattrs, and leaves the .info.json of the restore
    download()
    ds.set_xattr(str(path), "com.github.autopkg.last-modified", "Wed, 23 Dec 2026 22:09:41 GMT")
    assert ds.read_headers(str(path)) == ("", "Wed, 23 Dec 2026 22:09:41 GMT")  # never the old ETag with it
    # 3.0 writes them in both places; .info.json alone is enough
    download()
    (downloads / "App.dmg.info.json").write_text(json.dumps({"http_headers": {"ETag": '"new"'}}))
    assert ds.read_headers(str(path)) == ('"new"', "")


@pytest.mark.requires("macos")
def test_real_xattrs(tmp_path):
    path = tmp_path / "f"
    path.write_bytes(b"x")
    ds.set_xattr(str(path), "com.github.autopkg.last-modified", "Tue, 10 Nov 2026 04:17:07 GMT")
    assert ds.get_xattr(str(path), "com.github.autopkg.last-modified") == "Tue, 10 Nov 2026 04:17:07 GMT"
    assert ds.get_xattr(str(path), "com.github.autopkg.etag") == ""


def test_cleanup(tmp_path):
    old = write(tmp_path, "keep", "1.json", entry(at="2026-01-01T00:00:00Z"))
    new = write(tmp_path, "keep", "2.json", entry(at="2026-02-01T00:00:00Z"))
    other = write(tmp_path, "keep", "3.json", entry(name="B.zip"))
    gone = write(tmp_path, "removed", "1.json", entry())
    future = write(tmp_path, "keep", "4.json", entry(schema="com.zentral.autopkg.download/v2"))
    doomed = ds.cleanup(tmp_path, {"keep"})
    assert sorted(doomed) == sorted([str(old), str(gone)])
    assert all(p.exists() for p in (new, other, future))
