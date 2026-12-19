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
def vendor():
    v = macos.Vendor()
    yield v
    v.close()


@pytest.fixture(scope="session")
def installers(tmp_path_factory):
    return macos.Installers(tmp_path_factory.mktemp("installers"))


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


# --- a customer repo -------------------------------------------------------------

def git(path, *args):
    import subprocess
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True).stdout


CONFIG_TEXT = """schema = "com.zentral.munki.config/v1"
[bucket]
url = "{bucket}"
[lifecycle]
catalogs = ["production", "testing"]
rollout_delay_days = 7
shards = {{ modulo = 10, default = 0, tags = {{ Canary = 10 }} }}
"""


@pytest.fixture
def customer_repo(tmp_path, monkeypatch):
    """A git checkout of a customer repo, with an `origin` bare remote and a
    file:// bucket. Returns (root, config)."""
    from munki_repo_workflow import config as config_mod

    for key in ("GITHUB_TOKEN", "GITHUB_REPOSITORY", "GITHUB_STEP_SUMMARY", "SLACK_WEBHOOK_URL",
                config_mod.CONFIG_ENV, "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL"):
        monkeypatch.delenv(key, raising=False)
    # nothing from the developer's own git setup (commit signing, hooks, …)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    origin = tmp_path / "origin.git"
    root = tmp_path / "customer"
    bucket = tmp_path / "bucket"
    bucket.mkdir()
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git(tmp_path, "init", "-q", "-b", "main", str(root))
    git(root, "config", "user.name", "Test")
    git(root, "config", "user.email", "test@example.com")
    git(root, "remote", "add", "origin", str(origin))
    (root / config_mod.CONFIG_NAME).write_text(CONFIG_TEXT.format(bucket=f"file://{bucket}"))
    (root / ".gitignore").write_text("munki_repo/pkgs/\nmunki_repo/catalogs/\n")
    for d in ("munki_repo/pkgsinfo", "munki_repo/icons", "autopkg/RecipeOverrides", "autopkg/download-state"):
        (root / d).mkdir(parents=True)
        (root / d / ".keep").write_text("")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "init")
    git(root, "push", "-q", "origin", "main")
    return root, config_mod.load(str(root / config_mod.CONFIG_NAME))


def write_pkginfo(munki_repo, rel, **data):
    path = munki_repo / "pkgsinfo" / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(plistlib.dumps(data))
    return path


class FakeGitHub:
    """GitHub's PR API, in memory."""

    def __init__(self):
        self.pulls, self.comments, self.next = {}, [], 1

    def open_pulls(self):
        return [pr for pr in self.pulls.values() if pr["state"] == "open"]

    def find_pulls(self, kind, key=None):
        from munki_repo_workflow.github import parse_marker
        found = []
        for pr in self.open_pulls():
            fields = parse_marker(pr["body"])
            if fields and fields.get("kind") == kind and (key is None or fields.get("key") == key):
                found.append((pr, fields))
        return found

    def create_pull(self, head, base, title, body):
        pr = {"number": self.next, "head": {"ref": head, "sha": ""}, "base": {"ref": base}, "title": title,
              "body": body, "state": "open", "html_url": f"https://github.example/pr/{self.next}"}
        self.pulls[self.next] = pr
        self.next += 1
        return pr

    def update_pull(self, number, **fields):
        self.pulls[number].update(fields)
        return self.pulls[number]

    def comment(self, number, body):
        self.comments.append((number, body))

    def close_pull(self, number, comment=None):
        if comment:
            self.comment(number, comment)
        return self.update_pull(number, state="closed")
