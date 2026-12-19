from unittest import mock

from botocore.exceptions import ClientError
from conftest import BUCKET

from munki_repo_workflow import bucket
from munki_repo_workflow.store import S3Store


def test_init_on_s3(s3):
    s3.put_bucket_lifecycle_configuration(Bucket=BUCKET, LifecycleConfiguration={"Rules": [
        {"ID": "theirs", "Status": "Enabled", "Filter": {"Prefix": "logs/"}, "Expiration": {"Days": 30}}]})
    store = S3Store(BUCKET, "repo", client=s3)

    dry = bucket.init(store, dry_run=True)
    assert "lifecycle: would add com.zentral.munki.abort-incomplete-multipart (7 days), keeping 1 other rules" \
        in dry.lines
    assert "public access: would block (all four settings)" in dry.lines and not dry.changed

    result = bucket.init(store)
    assert result.changed
    rules = {r["ID"]: r for r in s3.get_bucket_lifecycle_configuration(Bucket=BUCKET)["Rules"]}
    assert set(rules) == {"theirs", bucket.RULE_ID}
    assert rules[bucket.RULE_ID]["Filter"] == {"Prefix": "repo/pkgs/"}
    assert rules[bucket.RULE_ID]["AbortIncompleteMultipartUpload"] == {"DaysAfterInitiation": 7}
    assert all(s3.get_public_access_block(Bucket=BUCKET)["PublicAccessBlockConfiguration"].values())
    assert any(line.startswith("versioning: never enabled") for line in result.lines)

    again = bucket.init(store)
    assert not again.changed
    assert "lifecycle: com.zentral.munki.abort-incomplete-multipart already set (7 days)" in again.lines


def test_init_on_r2_like_server(s3):
    """R2 has no PublicAccessBlock or versioning API: reported, not set."""
    def not_implemented(**kw):
        raise ClientError({"Error": {"Code": "NotImplemented", "Message": "x"}}, "op")
    store = S3Store(BUCKET, "", client=s3)
    with mock.patch.object(s3, "get_public_access_block", side_effect=not_implemented), \
            mock.patch.object(s3, "put_public_access_block", side_effect=AssertionError), \
            mock.patch.object(s3, "get_bucket_versioning", side_effect=not_implemented):
        result = bucket.init(store)
    assert any("no PublicAccessBlock API here" in line for line in result.lines)
    assert "versioning: not reported by this server" in result.lines
