import textwrap

import pytest

from munki_repo_workflow import config
from munki_repo_workflow.config import ConfigError

FULL = """
schema = "com.zentral.munki.config/v1"
munki_repo = "munki_repo"

[bucket]
url = "s3://acme-munki/repo"
endpoint_url = "https://example.r2.cloudflarestorage.com"
region = "auto"
multipart_threshold_mb = 128

[zentral]
fqdn = "acme.zentral.cloud"
repository_id = 1

[lifecycle]
catalogs = ["production", "testing"]
rollout_delay_days = 7
shards = { modulo = 10, default = 0, tags = { Canary = 10 } }

[autopkg]
jobs = 4
timeout_minutes = 30

[prune]
grace_days = 7
max_deletes = 50

[notify]
slack_webhook_secret = "SLACK_WEBHOOK_URL"
"""

MINIMAL = """
schema = "com.zentral.munki.config/v1"
[bucket]
url = "s3://acme-munki"
"""


def write(tmp_path, text, name=config.CONFIG_NAME):
    path = tmp_path / name
    path.write_text(textwrap.dedent(text))
    return path


def test_full_example(tmp_path):
    c = config.load(write(tmp_path, FULL))
    assert c.bucket.url == "s3://acme-munki/repo"
    assert c.bucket.endpoint_url == "https://example.r2.cloudflarestorage.com"
    assert c.bucket.region == "auto"
    assert c.bucket.multipart_threshold_mb == 128
    assert c.zentral.fqdn == "acme.zentral.cloud" and c.zentral.repository_id == 1
    assert c.lifecycle.catalogs == ("production", "testing")
    assert c.lifecycle.shards.modulo == 10 and c.lifecycle.shards.tags == {"Canary": 10}
    assert c.autopkg.jobs == 4 and c.autopkg.timeout_minutes == 30
    assert c.prune.max_deletes == 50
    assert c.notify.slack_webhook_secret == "SLACK_WEBHOOK_URL"
    assert c.munki_repo_path == str(tmp_path / "munki_repo")


def test_minimal_gets_defaults(tmp_path):
    c = config.load(write(tmp_path, MINIMAL))
    assert c.bucket.endpoint_url is None
    assert c.bucket.multipart_threshold_mb == 256
    assert c.zentral is None
    assert c.lifecycle.catalogs == ("production", "testing")
    assert c.lifecycle.rollout_delay_days == 7 and c.lifecycle.shards is None
    assert c.autopkg.jobs == 1 and c.autopkg.timeout_minutes == 60
    assert c.prune.grace_days == 7
    assert c.notify.slack_webhook_secret == "SLACK_WEBHOOK_URL"  # the default


@pytest.mark.parametrize("text, message", [
    ('schema = "com.zentral.munki.config/v2"\n[bucket]\nurl = "s3://b"', "expected"),
    ('[bucket]\nurl = "s3://b"', "schema: required"),
    ('schema = "com.zentral.munki.config/v1"', "bucket: required"),
    ("typo = 1\n" + MINIMAL, "top level: unknown keys: typo"),
    (MINIMAL + "typo = 1\n", "bucket: unknown keys: typo"),
    (MINIMAL + "endpoint = 'https://x'\n", "bucket: unknown keys: endpoint"),
    (MINIMAL + "multipart_threshold_mb = true\n", "not a boolean"),
    (MINIMAL + "multipart_threshold_mb = 4\n", "at least 5"),
    (MINIMAL + "multipart_threshold_mb = '256'\n", "must be an integer"),
    (MINIMAL + "endpoint_url = 'r2.example.com'\n", "http(s) URL"),
    (MINIMAL.replace("s3://acme-munki", "https://acme-munki"), "s3://bucket"),
    (MINIMAL.replace("s3://acme-munki", "s3:///no-bucket"), "s3://bucket"),
    (MINIMAL.replace("s3://acme-munki", "file://relative/path"), "file:///absolute"),
    (MINIMAL + "[zentral]\nfqdn = 'https://acme.zentral.cloud'\nrepository_id = 1\n", "host name"),
    (MINIMAL + "[zentral]\nfqdn = 'acme.zentral.cloud'\nrepository_id = 0\n", "at least 1"),
    (MINIMAL + "[lifecycle]\ncatalogs = []\n", "non-empty list"),
    (MINIMAL + "[lifecycle]\ncatalogs = ['a', 'a']\n", "duplicate"),
    (MINIMAL + "[lifecycle]\nshards = { modulo = 10, default = 11 }\n", "at most 10"),
    (MINIMAL + "[lifecycle]\nshards = { modulo = 10, default = 0, tags = { Canary = 11 } }\n", "from 0 to 10"),
    (MINIMAL + "[lifecycle]\nshards = { modulo = 10, default = 0, extra = 1 }\n", "unknown keys: extra"),
    (MINIMAL + "[autopkg]\njobs = 0\n", "at least 1"),
    (MINIMAL + "[autopkg]\njobs = 17\n", "at most 16"),
    (MINIMAL + "[autopkg]\ntimeout_minutes = 0\n", "at least 1"),
    (MINIMAL + "[prune]\ngrace_days = 0\n", "at least 1"),
    (MINIMAL + "[notify]\nslack_webhook_secret = 'https://hooks.slack.com/x'\n", "name of an env var"),
    ('schema = "com.zentral.munki.config/v1"\nmunki_repo = "../elsewhere"\n[bucket]\nurl = "s3://b"',
     "inside the repo"),
])
def test_invalid(tmp_path, text, message):
    with pytest.raises(ConfigError, match=None) as e:
        config.load(write(tmp_path, text))
    assert message in str(e.value)
    assert str(tmp_path) in str(e.value)  # the error names the file


def test_bad_toml(tmp_path):
    with pytest.raises(ConfigError, match="config.toml"):
        config.load(write(tmp_path, "schema = ", name="config.toml"))


def test_missing_file(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        config.load(tmp_path / "nope.toml")


def test_find_walks_up(tmp_path, monkeypatch):
    monkeypatch.delenv(config.CONFIG_ENV, raising=False)
    path = write(tmp_path, MINIMAL)
    nested = tmp_path / "munki_repo" / "pkgsinfo"
    nested.mkdir(parents=True)
    assert config.find([str(nested)]) == str(path)


def test_find_env_wins(tmp_path, monkeypatch):
    write(tmp_path, MINIMAL)
    monkeypatch.setenv(config.CONFIG_ENV, "/somewhere/else.toml")
    assert config.find([str(tmp_path)]) == "/somewhere/else.toml"


def test_find_nothing(tmp_path, monkeypatch):
    monkeypatch.delenv(config.CONFIG_ENV, raising=False)
    with pytest.raises(ConfigError, match="no munki-repo-workflow.toml"):
        config.find([str(tmp_path)])
