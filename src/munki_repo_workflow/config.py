"""The repo's configuration: munki-repo-workflow.toml, schema com.zentral.munki.config/v1.

Everything customer-specific lives here (and in the repo's secrets), never in
the library. Unknown keys are errors, so a typo fails loudly instead of
silently falling back to a default.

    schema = "com.zentral.munki.config/v1"
    munki_repo = "munki_repo"                 # optional, relative to this file

    [bucket]
    url = "s3://acme-munki/repo"              # the Munki repo root in the bucket
    endpoint_url = "https://<account>.r2.cloudflarestorage.com"   # optional
    region = "auto"                           # optional
    multipart_threshold_mb = 256              # optional

    [zentral]                                 # optional
    fqdn = "acme.zentral.cloud"
    repository_id = 1
    api_token_secret = "ZENTRAL_API_TOKEN"   # optional: name of the env var / secret

    [lifecycle]                               # optional
    catalogs = ["production", "testing"]      # promoted towards the first; imports go to the last
    rollout_delay_days = 7
    shards = { modulo = 10, default = 0, tags = { Canary = 10 } }

    [autopkg]                                 # optional
    jobs = 1                                  # recipes run at the same time
    timeout_minutes = 60                      # per AutoPkg pass of one recipe

    [prune]                                   # optional
    grace_days = 7
    max_deletes = 50

    [notify]                                  # optional
    slack_webhook_secret = "SLACK_WEBHOOK_URL"   # optional: name of the env var / secret
"""

import os
import re
import tomllib
from dataclasses import dataclass, field
from urllib.parse import urlparse

SCHEMA = "com.zentral.munki.config/v1"
CONFIG_NAME = "munki-repo-workflow.toml"
CONFIG_ENV = "MUNKI_REPO_WORKFLOW_CONFIG"

MIN_PART_MB = 5  # S3's minimum part size
MAX_SINGLE_PUT_MB = 5 * 1024  # S3's maximum single PutObject


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class BucketConfig:
    url: str
    endpoint_url: str | None = None
    region: str | None = None
    multipart_threshold_mb: int = 256


@dataclass(frozen=True)
class ZentralConfig:
    fqdn: str
    repository_id: int
    api_token_secret: str = "ZENTRAL_API_TOKEN"


@dataclass(frozen=True)
class Shards:
    modulo: int
    default: int
    tags: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class LifecycleConfig:
    catalogs: tuple[str, ...] = ("production", "testing")
    rollout_delay_days: int = 7
    shards: Shards | None = None


@dataclass(frozen=True)
class AutoPkgConfig:
    jobs: int = 1
    timeout_minutes: int = 60


@dataclass(frozen=True)
class PruneConfig:
    grace_days: int = 7
    max_deletes: int = 50


@dataclass(frozen=True)
class NotifyConfig:
    slack_webhook_secret: str = "SLACK_WEBHOOK_URL"


@dataclass(frozen=True)
class Config:
    path: str
    bucket: BucketConfig
    munki_repo: str = "munki_repo"
    zentral: ZentralConfig | None = None
    lifecycle: LifecycleConfig = LifecycleConfig()
    autopkg: AutoPkgConfig = AutoPkgConfig()
    prune: PruneConfig = PruneConfig()
    notify: NotifyConfig = NotifyConfig()

    @property
    def root(self):
        return os.path.dirname(os.path.abspath(self.path))

    @property
    def munki_repo_path(self):
        return os.path.join(self.root, self.munki_repo)


# --- reading -----------------------------------------------------------------

_MISSING = object()


class _Table:
    """A TOML table read key by key: type checks, then unknown keys are errors."""

    def __init__(self, data, where):
        if not isinstance(data, dict):
            raise ConfigError(f"{where}: must be a table")
        self.data = dict(data)
        self.where = where

    def _name(self, key):
        return f"{self.where}.{key}" if self.where else key

    def get(self, key, types, default=_MISSING):
        if key not in self.data:
            if default is _MISSING:
                raise ConfigError(f"{self._name(key)}: required")
            return default
        value = self.data.pop(key)
        # bool is an int in Python, but never what an int setting means
        if isinstance(value, bool) and bool not in types:
            raise ConfigError(f"{self._name(key)}: must be {_type_names(types)}, not a boolean")
        if not isinstance(value, types):
            raise ConfigError(f"{self._name(key)}: must be {_type_names(types)}")
        return value

    def int(self, key, default=_MISSING, minimum=None, maximum=None):
        present = key in self.data
        value = self.get(key, (int,), default)
        if not present:
            return value
        if minimum is not None and value < minimum:
            raise ConfigError(f"{self._name(key)}: must be at least {minimum}")
        if maximum is not None and value > maximum:
            raise ConfigError(f"{self._name(key)}: must be at most {maximum}")
        return value

    def table(self, key, required=False):
        if key not in self.data:
            if required:
                raise ConfigError(f"{self._name(key)}: required")
            return None
        return _Table(self.data.pop(key), self._name(key))

    def done(self):
        if self.data:
            raise ConfigError(f"{self.where or 'top level'}: unknown keys: {', '.join(sorted(self.data))}")


def _type_names(types):
    names = {str: "a string", int: "an integer", list: "a list", dict: "a table", bool: "a boolean"}
    return " or ".join(names.get(t, t.__name__) for t in types)


def check_bucket_url(url, where="bucket.url"):
    u = urlparse(url)
    if u.scheme == "s3" and u.netloc and not u.query and not u.fragment:
        return
    if u.scheme == "file" and not u.netloc and u.path.startswith("/"):
        return
    raise ConfigError(f"{where}: must be s3://bucket[/prefix] or file:///absolute/path, not {url!r}")


def _read_bucket(t):
    url = t.get("url", (str,))
    check_bucket_url(url)
    endpoint_url = t.get("endpoint_url", (str,), None)
    if endpoint_url is not None and urlparse(endpoint_url).scheme not in ("http", "https"):
        raise ConfigError("bucket.endpoint_url: must be an http(s) URL")
    bucket = BucketConfig(
        url=url,
        endpoint_url=endpoint_url,
        region=t.get("region", (str,), None),
        multipart_threshold_mb=t.int("multipart_threshold_mb", 256, MIN_PART_MB, MAX_SINGLE_PUT_MB),
    )
    t.done()
    return bucket


_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_FQDN = re.compile(r"^(?=.{1,253}$)([A-Za-z0-9-]{1,63}\.)+[A-Za-z0-9-]{1,63}$")


def _read_zentral(t):
    fqdn = t.get("fqdn", (str,))
    if not _FQDN.match(fqdn):
        raise ConfigError(f"zentral.fqdn: must be a host name (no scheme or path), not {fqdn!r}")
    secret = t.get("api_token_secret", (str,), "ZENTRAL_API_TOKEN")
    if not _ENV_NAME.match(secret):
        raise ConfigError("zentral.api_token_secret: must be the name of an env var / secret")
    zentral = ZentralConfig(fqdn=fqdn, repository_id=t.int("repository_id", minimum=1), api_token_secret=secret)
    t.done()
    return zentral


def _read_shards(data):
    t = _Table(data, "lifecycle.shards")
    modulo = t.int("modulo", minimum=1)
    default = t.int("default", minimum=0, maximum=modulo)
    tags = t.get("tags", (dict,), {})
    for tag, value in tags.items():
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= modulo:
            raise ConfigError(f"lifecycle.shards.tags.{tag}: must be an integer from 0 to {modulo}")
    t.done()
    return Shards(modulo=modulo, default=default, tags=dict(tags))


def _read_lifecycle(t):
    catalogs = t.get("catalogs", (list,), ["production", "testing"])
    if not catalogs or not all(isinstance(c, str) and c for c in catalogs):
        raise ConfigError("lifecycle.catalogs: must be a non-empty list of catalog names")
    if len(set(catalogs)) != len(catalogs):
        raise ConfigError("lifecycle.catalogs: duplicate catalog names")
    shards = t.get("shards", (dict,), None)
    lifecycle = LifecycleConfig(
        catalogs=tuple(catalogs),
        rollout_delay_days=t.int("rollout_delay_days", 7, minimum=0),
        shards=_read_shards(shards) if shards is not None else None,
    )
    t.done()
    return lifecycle


def _read_autopkg(t):
    autopkg = AutoPkgConfig(
        jobs=t.int("jobs", 1, minimum=1, maximum=16),
        timeout_minutes=t.int("timeout_minutes", 60, minimum=1),
    )
    t.done()
    return autopkg


def _read_prune(t):
    prune = PruneConfig(
        grace_days=t.int("grace_days", 7, minimum=1),
        max_deletes=t.int("max_deletes", 50, minimum=1),
    )
    t.done()
    return prune


def _read_notify(t):
    secret = t.get("slack_webhook_secret", (str,), "SLACK_WEBHOOK_URL")
    if not _ENV_NAME.match(secret):
        raise ConfigError("notify.slack_webhook_secret: must be the name of an env var / secret")
    t.done()
    return NotifyConfig(slack_webhook_secret=secret)


def parse(data, path):
    t = _Table(data, "")
    schema = t.get("schema", (str,))
    if schema != SCHEMA:
        raise ConfigError(f"schema: expected {SCHEMA!r}, found {schema!r}")
    munki_repo = t.get("munki_repo", (str,), "munki_repo")
    if os.path.isabs(munki_repo) or ".." in munki_repo.split("/"):
        raise ConfigError("munki_repo: must be a path inside the repo, relative to the config file")
    bucket = _read_bucket(t.table("bucket", required=True))
    zentral = t.table("zentral")
    lifecycle = t.table("lifecycle")
    autopkg = t.table("autopkg")
    prune = t.table("prune")
    notify = t.table("notify")
    config = Config(
        path=path,
        munki_repo=munki_repo,
        bucket=bucket,
        zentral=_read_zentral(zentral) if zentral else None,
        lifecycle=_read_lifecycle(lifecycle) if lifecycle else LifecycleConfig(),
        autopkg=_read_autopkg(autopkg) if autopkg else AutoPkgConfig(),
        prune=_read_prune(prune) if prune else PruneConfig(),
        notify=_read_notify(notify) if notify else NotifyConfig(),
    )
    t.done()
    return config


def load(path):
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        raise ConfigError(f"{path}: not found") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from None
    try:
        return parse(data, path)
    except ConfigError as e:
        raise ConfigError(f"{path}: {e}") from None


def find(start_dirs=None):
    """The config path: $MUNKI_REPO_WORKFLOW_CONFIG, else the first
    munki-repo-workflow.toml found in a start dir or one of its parents."""
    env = os.environ.get(CONFIG_ENV)
    if env:
        return env
    for start in start_dirs or [os.getcwd()]:
        d = os.path.abspath(start)
        while True:
            candidate = os.path.join(d, CONFIG_NAME)
            if os.path.isfile(candidate):
                return candidate
            parent = os.path.dirname(d)
            if parent == d:
                break
            d = parent
    raise ConfigError(f"no {CONFIG_NAME} found (pass --config or set {CONFIG_ENV})")
