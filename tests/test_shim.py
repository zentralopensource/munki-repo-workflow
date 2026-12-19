"""The S3Uploader processor in AutoPkg's own Python, with the real autopkglib.

Its runs inside real AutoPkg, as --post, are in test_autopkg.py; here each
case drives main() directly.
"""

import json
import os
import sys

import macos
import pytest
from conftest import add_import, read_plist, sha256

from munki_repo_workflow import autopkg_recipes_dir, config

pytestmark = pytest.mark.requires("autopkg")

SHIM = os.path.join(autopkg_recipes_dir(), "SharedProcessors", "S3Uploader.py")
CLI = f"{sys.executable} -m munki_repo_workflow"

DRIVER = """
import importlib.util, json, sys
from autopkglib import ProcessorError
spec = importlib.util.spec_from_file_location("S3Uploader", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
proc = module.S3Uploader(json.loads(sys.argv[2]))
try:
    proc.main()
    result = {"env": proc.env}
except ProcessorError as e:
    result = {"error": str(e)}
print("RESULT " + json.dumps(result))
"""


def run_shim(env):
    """(result, the processor's output lines), from AutoPkg's Python."""
    p = macos.autopkg_python(DRIVER, SHIM, json.dumps({"verbose": 1, **env}))
    lines = p.stdout.splitlines()
    assert p.returncode == 0 and lines and lines[-1].startswith("RESULT "), p.stderr
    return json.loads(lines[-1].removeprefix("RESULT ")), lines[:-1]


def make_env(munki_repo, pkginfo, config_path, **extra):
    env = {
        "MUNKI_REPO_WORKFLOW_CLI": CLI,
        "MUNKI_REPO_WORKFLOW_CONFIG": str(config_path),
        "MUNKI_REPO": str(munki_repo),
        "munki_repo_changed": True,
        "pkginfo_repo_path": str(pkginfo),
        "munki_info": {"name": "A", "version": "1", "installer_item_location": "apps/A/A-1.pkg"},
    }
    env.update(extra)
    return env


def write_config(path, url):
    path.write_text(f'schema = "{config.SCHEMA}"\n[bucket]\nurl = "{url}"\n')
    return path


def test_upload(munki_repo, tmp_path):
    cfg = write_config(tmp_path / "c.toml", f"file://{tmp_path}/bucket")
    pkginfo = add_import(munki_repo, "apps/A/A-1.pkg", b"data")
    result, output = run_shim(make_env(munki_repo, pkginfo, cfg))
    key = f"apps/A/{sha256(b'data')}/A-1.pkg"
    assert read_plist(pkginfo)["installer_item_location"] == key
    assert result["env"]["munki_info"]["installer_item_location"] == key
    assert result["env"]["s3_uploader_summary_result"]["data"] == {
        "name": "A", "version": "1", "location": key, "status": "stored"}
    assert any(line.startswith("S3Uploader: ") and "stored: file://" in line for line in output), output


def test_nothing_imported(munki_repo, tmp_path):
    result, output = run_shim(make_env(munki_repo, "unused", "unused", munki_repo_changed=False))
    assert output == ["S3Uploader: Nothing imported, nothing to upload."]
    assert "s3_uploader_summary_result" not in result["env"]


def test_failure_raises(munki_repo, tmp_path):
    cfg = write_config(tmp_path / "c.toml", "https://not-a-bucket")
    pkginfo = add_import(munki_repo, "apps/A/A-1.pkg", b"data")
    result, _ = run_shim(make_env(munki_repo, pkginfo, cfg))
    assert "installer put failed: error: " in result["error"] and "s3://bucket" in result["error"], result


def test_cli_missing(munki_repo, tmp_path):
    pkginfo = add_import(munki_repo, "apps/A/A-1.pkg", b"data")
    env = make_env(munki_repo, pkginfo, "unused", MUNKI_REPO_WORKFLOW_CLI="/nonexistent/munki-repo-workflow")
    result, _ = run_shim(env)
    assert result["error"].startswith("cannot run /nonexistent/munki-repo-workflow"), result
