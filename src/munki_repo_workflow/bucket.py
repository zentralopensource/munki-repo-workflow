"""Bucket bootstrap: the settings docs/architecture.md section 7 asks for.

- a lifecycle rule that aborts multipart uploads left unfinished under
  pkgs/ (the store aborts its own failures, a killed job can't). Other
  rules in the bucket are kept; ours is found by its ID
- no public access: S3's public access block, all four settings on. R2 has
  no such API (its buckets are private unless a public domain is turned on
  in the dashboard), so this is reported, not set
- versioning: reported. The design uses none (content-addressed keys,
  create-only writes)

Run by an admin with credentials that may change the bucket's
configuration; no CI role can. --dry-run reports only, but still reads the
configuration. On R2 that takes an Admin token (account-wide: R2 scopes
only object permissions to buckets), and R2 buckets already abort
unfinished multipart uploads after 7 days by default.
"""

from dataclasses import dataclass, field

RULE_ID = "com.zentral.munki.abort-incomplete-multipart"


@dataclass
class InitResult:
    lines: list = field(default_factory=list)
    changed: bool = False

    def add(self, line):
        self.lines.append(line)


def _code(e):
    return e.response.get("Error", {}).get("Code", "")


def _is_r2(store):
    return "r2.cloudflarestorage.com" in (store.client.meta.endpoint_url or "")


def _settings_denied(store, what):
    message = f"reading {what}: AccessDenied: these credentials can't read the bucket's configuration"
    if _is_r2(store):
        message += (" (R2: that takes an Admin Read token, an Object one isn't enough. R2 buckets abort "
                    "unfinished multipart uploads after 7 days by default: see the bucket's Settings, "
                    "Object lifecycle rules)")
    return RuntimeError(message)


def init(store, abort_days=7, dry_run=False):
    from botocore.exceptions import ClientError

    s3, bucket, result = store.client, store.bucket, InitResult()
    try:
        s3.head_bucket(Bucket=bucket)
    except ClientError as e:
        raise RuntimeError(f"bucket {bucket}: {_code(e) or e}") from None
    result.add(f"bucket {bucket}: reachable")

    # lifecycle: abort unfinished multipart uploads under pkgs/
    rule = {"ID": RULE_ID, "Status": "Enabled", "Filter": {"Prefix": store.prefix + "pkgs/"},
            "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": abort_days}}
    try:
        rules = s3.get_bucket_lifecycle_configuration(Bucket=bucket).get("Rules", [])
    except ClientError as e:
        if _code(e) == "AccessDenied":
            raise _settings_denied(store, "the lifecycle rules") from None
        if _code(e) != "NoSuchLifecycleConfiguration":
            raise RuntimeError(f"reading the lifecycle rules: {_code(e) or e}") from None
        rules = []
    current = next((r for r in rules if r.get("ID") == RULE_ID), None)
    if current == rule:
        result.add(f"lifecycle: {RULE_ID} already set ({abort_days} days)")
    else:
        new_rules = [r for r in rules if r.get("ID") != RULE_ID] + [rule]
        if dry_run:
            result.add(f"lifecycle: would {'update' if current else 'add'} {RULE_ID} ({abort_days} days), "
                       f"keeping {len(new_rules) - 1} other rules")
        else:
            s3.put_bucket_lifecycle_configuration(Bucket=bucket, LifecycleConfiguration={"Rules": new_rules})
            result.add(f"lifecycle: {'updated' if current else 'added'} {RULE_ID} ({abort_days} days)")
            result.changed = True

    # public access
    block = {"BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": True,
             "RestrictPublicBuckets": True}
    try:
        current = s3.get_public_access_block(Bucket=bucket)["PublicAccessBlockConfiguration"]
    except ClientError as e:
        code = _code(e)
        if code in ("NotImplemented", "NotImplementedError"):
            current = None
            result.add("public access: no PublicAccessBlock API here (R2: check that no r2.dev or custom "
                       "domain is enabled in the dashboard)")
            block = None
        elif code == "NoSuchPublicAccessBlockConfiguration":
            current = {}
        else:
            raise RuntimeError(f"reading the public access block: {code or e}") from None
    if block is not None:
        if current == block:
            result.add("public access: blocked")
        elif dry_run:
            result.add("public access: would block (all four settings)")
        else:
            s3.put_public_access_block(Bucket=bucket, PublicAccessBlockConfiguration=block)
            result.add("public access: blocked (all four settings)")
            result.changed = True

    try:
        status = s3.get_bucket_versioning(Bucket=bucket).get("Status") or "never enabled"
        result.add(f"versioning: {status} (not needed: keys are content-addressed, writes create-only)")
    except ClientError:
        result.add("versioning: not reported by this server")
    return result
