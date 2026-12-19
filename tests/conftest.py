import hashlib
import os
import plistlib

import macos
import pytest

BUCKET = "munki-test"


# --- real tools ------------------------------------------------------------------

def pytest_configure(config):
    config.addinivalue_line("markers", "requires(*tools): runs real tools: macos, autopkg, munki (tests/macos.py)")


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    """Skip a test whose tools are missing, or fail it when they're required
    (MUNKI_REPO_WORKFLOW_REQUIRE_TOOLS, set in CI)."""
    reasons = [f"{tool}: {macos.missing(tool)}" for mark in item.iter_markers("requires") for tool in mark.args
               if macos.missing(tool)]
    if reasons:
        if os.environ.get(macos.REQUIRE_ENV):
            pytest.fail(f"required tools missing ({macos.REQUIRE_ENV} is set): {'; '.join(reasons)}")
        pytest.skip("; ".join(reasons))


@pytest.fixture
def aws_env(monkeypatch):
    """Dummy credentials, and nothing from the developer's own AWS setup."""
    for key in ("AWS_PROFILE", "AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_CONFIG_FILE", "/dev/null")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/dev/null")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


@pytest.fixture
def s3(aws_env):
    """An in-process moto S3 with one empty bucket; yields a boto3 client."""
    import boto3
    from moto import mock_aws

    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket=BUCKET)
        yield client


@pytest.fixture
def munki_repo(tmp_path):
    repo = tmp_path / "repo" / "munki_repo"
    for d in ("pkgs", "pkgsinfo", "catalogs", "icons"):
        (repo / d).mkdir(parents=True)
    return repo


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def add_import(munki_repo, location, data, pkginfo_name=None, **pkginfo_keys):
    """What MunkiImporter leaves: the installer in pkgs/ and its pkginfo."""
    installer = munki_repo / "pkgs" / location
    installer.parent.mkdir(parents=True, exist_ok=True)
    installer.write_bytes(data)
    pkginfo = {
        "name": os.path.basename(location).split("-")[0],
        "version": "1.0",
        "catalogs": ["testing"],
        "installer_item_location": location,
        "installer_item_hash": sha256(data),
        "installer_item_size": len(data) // 1024,
    }
    pkginfo.update(pkginfo_keys)
    pkginfo = {k: v for k, v in pkginfo.items() if v is not None}
    path = munki_repo / "pkgsinfo" / (pkginfo_name or os.path.splitext(location)[0] + ".plist")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(plistlib.dumps(pkginfo))
    return path


def read_plist(path):
    with open(path, "rb") as f:
        return plistlib.load(f)
