import base64
import hashlib
import os

import pytest
from conftest import BUCKET, sha256

from munki_repo_workflow.store import (
    MIB,
    FolderStore,
    S3Store,
    StoredObject,
    StoreError,
    file_md5_etag,
    open_store,
    sha256_checksum,
)


def write(tmp_path, data, name="installer.pkg"):
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def b64sha(data):
    return base64.b64encode(hashlib.sha256(data).digest()).decode()


# --- checksums and ETags --------------------------------------------------------

def test_sha256_checksum(tmp_path):
    data = os.urandom(2 * 1024 + 10)
    assert sha256_checksum(write(tmp_path, data)) == b64sha(data)


def test_file_md5_etag(tmp_path):
    data = os.urandom(2 * 1024 + 10)
    path = write(tmp_path, data)
    assert file_md5_etag(path) == hashlib.md5(data).hexdigest()
    parts = [data[:1024], data[1024:2048], data[2048:]]
    expected = hashlib.md5(b"".join(hashlib.md5(p).digest() for p in parts)).hexdigest() + "-3"
    assert file_md5_etag(path, part_size=1024) == expected
    exact = write(tmp_path, data[:2048], "exact.pkg")  # no empty last part
    assert file_md5_etag(exact, part_size=1024).endswith("-2")


# --- folder store --------------------------------------------------------------

def test_folder_store(tmp_path):
    store = FolderStore(tmp_path / "bucket")
    data = b"installer"
    path = write(tmp_path, data)
    assert store.put_if_absent("pkgs/apps/A/x/A.pkg", path, sha256(data)) is True
    assert store.put_if_absent("pkgs/apps/A/x/A.pkg", path, sha256(data)) is False
    assert store.head("pkgs/apps/A/x/A.pkg") == StoredObject("pkgs/apps/A/x/A.pkg", 9, checksum_sha256=b64sha(data))
    assert store.head("pkgs/nope") is None
    assert store.list("pkgs/") == {"pkgs/apps/A/x/A.pkg": 9}
    other = write(tmp_path, b"different", "other.pkg")
    with pytest.raises(StoreError, match="different content"):
        store.put_if_absent("pkgs/apps/A/x/A.pkg", other, sha256(b"different"))
    with pytest.raises(StoreError, match="outside the store"):
        store.put_if_absent("../escape.pkg", path, sha256(data))
    assert not [n for n in os.listdir(tmp_path / "bucket/pkgs/apps/A/x") if n.startswith(".upload-")]


# --- S3 store (moto) -------------------------------------------------------------

def make_store(s3, **kw):
    return S3Store(BUCKET, kw.pop("prefix", ""), client=s3, **kw)


def test_single_put(s3, tmp_path):
    data = os.urandom(10_000)
    path = write(tmp_path, data)
    store = make_store(s3, prefix="repo")
    key = f"pkgs/apps/A/{sha256(data)}/A-1.pkg"
    assert store.put_if_absent(key, path, sha256(data)) is True
    head = s3.head_object(Bucket=BUCKET, Key="repo/" + key, ChecksumMode="ENABLED")
    assert head["Metadata"] == {"sha256": sha256(data)}
    assert head["ChecksumSHA256"] == b64sha(data)
    assert store.put_if_absent(key, path, sha256(data)) is False
    assert store.list("pkgs/") == {key: len(data)}
    assert str(store) == f"s3://{BUCKET}/repo/"


def test_existing_object_checks(s3, tmp_path):
    data = os.urandom(1000)
    path = write(tmp_path, data)
    store = make_store(s3)
    s3.put_object(Bucket=BUCKET, Key="pkgs/size", Body=b"short")
    with pytest.raises(StoreError, match="different size"):
        store.put_if_absent("pkgs/size", path, sha256(data))
    s3.put_object(Bucket=BUCKET, Key="pkgs/meta", Body=data, Metadata={"sha256": "0" * 64})
    with pytest.raises(StoreError, match="exists with sha256"):
        store.put_if_absent("pkgs/meta", path, sha256(data))
    s3.put_object(Bucket=BUCKET, Key="pkgs/nometa-bad", Body=os.urandom(1000))
    with pytest.raises(StoreError, match="different content"):
        store.put_if_absent("pkgs/nometa-bad", path, sha256(data))
    s3.put_object(Bucket=BUCKET, Key="pkgs/nometa-good", Body=data)  # e.g. a server-side copy
    assert store.put_if_absent("pkgs/nometa-good", path, sha256(data)) is False
    # no metadata, a full-object SHA-256 checksum: compared to the file's
    s3.put_object(Bucket=BUCKET, Key="pkgs/sum-bad", Body=data, ChecksumAlgorithm="SHA256",
                  ChecksumSHA256=b64sha(b"other"))
    with pytest.raises(StoreError, match="SHA-256 checksum"):
        store.put_if_absent("pkgs/sum-bad", path, sha256(data))
    s3.put_object(Bucket=BUCKET, Key="pkgs/sum-good", Body=data, ChecksumAlgorithm="SHA256",
                  ChecksumSHA256=b64sha(data))
    assert store.put_if_absent("pkgs/sum-good", path, sha256(data)) is False


def test_multipart(s3, tmp_path):
    data = os.urandom(11 * MIB)
    path = write(tmp_path, data)
    store = make_store(s3, multipart_threshold=5 * MIB, part_size=5 * MIB)
    key = "pkgs/apps/Big/x/Big.pkg"
    assert store.put_if_absent(key, path, sha256(data)) is True
    head = s3.head_object(Bucket=BUCKET, Key=key)
    assert head["ETag"].strip('"') == file_md5_etag(path, 5 * MIB)
    assert head["ETag"].strip('"').endswith("-3")
    assert head["Metadata"] == {"sha256": sha256(data)}
    assert s3.get_object(Bucket=BUCKET, Key=key)["Body"].read() == data
    assert store.put_if_absent(key, path, sha256(data)) is False
    assert not s3.list_multipart_uploads(Bucket=BUCKET).get("Uploads")


@pytest.mark.parametrize("size", [1000, 6 * MIB])
def test_lost_race_is_already_present(s3, tmp_path, monkeypatch, size):
    """Another writer stores the key between our HEAD and our write: 412."""
    data = os.urandom(size)
    path = write(tmp_path, data)
    store = make_store(s3, multipart_threshold=5 * MIB, part_size=5 * MIB)
    s3.put_object(Bucket=BUCKET, Key="pkgs/k", Body=data, Metadata={"sha256": sha256(data)})
    real_head, calls = store.head, []

    def head(key):
        calls.append(key)
        return None if len(calls) == 1 else real_head(key)

    monkeypatch.setattr(store, "head", head)
    assert store.put_if_absent("pkgs/k", path, sha256(data)) is False
    assert not s3.list_multipart_uploads(Bucket=BUCKET).get("Uploads")


@pytest.mark.parametrize("size,etag,checksum,error", [
    (1000, None, "AAAA", "checksum AAAA != expected"),
    (1000, None, "", "returned no SHA-256"),  # the server ignored the header, so checked nothing
    (6 * MIB, "f" * 32, None, "ETag"),  # multipart
])
def test_mismatch_after_upload(s3, tmp_path, monkeypatch, size, etag, checksum, error):
    data = os.urandom(size)
    path = write(tmp_path, data)
    store = make_store(s3, multipart_threshold=5 * MIB, part_size=5 * MIB)
    real_head = store.head

    def head(key):
        obj = real_head(key)
        return obj and StoredObject(obj.key, obj.size, obj.etag if etag is None else etag, obj.metadata,
                                    obj.checksum_sha256 if checksum is None else checksum)

    monkeypatch.setattr(store, "head", head)
    with pytest.raises(StoreError, match=error):
        store.put_if_absent("pkgs/k", path, sha256(data))


def test_multipart_file_changed_during_upload(s3, tmp_path):
    data = os.urandom(11 * MIB)
    path = write(tmp_path, data)
    store = make_store(s3, multipart_threshold=5 * MIB, part_size=5 * MIB)
    with pytest.raises(StoreError, match="changed during the upload"):
        store.put_if_absent("pkgs/k", path, sha256(b"what the installer step hashed"))
    assert not s3.list_multipart_uploads(Bucket=BUCKET).get("Uploads")
    assert store.head("pkgs/k") is None


def test_failed_part_aborts_the_upload(s3, tmp_path, monkeypatch):
    data = os.urandom(11 * MIB)
    path = write(tmp_path, data)
    store = make_store(s3, multipart_threshold=5 * MIB, part_size=5 * MIB)
    real_upload_part, calls = s3.upload_part, []

    def upload_part(**kw):
        calls.append(kw["PartNumber"])
        if kw["PartNumber"] == 2:
            from botocore.exceptions import ClientError
            raise ClientError({"Error": {"Code": "InternalError", "Message": "boom"}}, "UploadPart")
        return real_upload_part(**kw)

    monkeypatch.setattr(s3, "upload_part", upload_part)
    with pytest.raises(StoreError, match="InternalError boom"):
        store.put_if_absent("pkgs/k", path, sha256(data))
    assert calls == [1, 2]
    assert not s3.list_multipart_uploads(Bucket=BUCKET).get("Uploads")
    assert store.head("pkgs/k") is None


def test_head_403_is_an_error_not_missing(s3, tmp_path, monkeypatch):
    # Without ListBucket, S3 answers HEAD on a missing key with 403: never read it as "absent".
    from botocore.exceptions import ClientError

    def head_object(**kw):
        raise ClientError({"Error": {"Code": "403", "Message": "Forbidden"},
                           "ResponseMetadata": {"HTTPStatusCode": 403}}, "HeadObject")

    monkeypatch.setattr(s3, "head_object", head_object)
    monkeypatch.setattr(s3, "put_object", lambda **kw: pytest.fail("uploaded after a 403 HEAD"))
    store = make_store(s3)
    with pytest.raises(StoreError, match="ListBucket"):
        store.head("pkgs/k")
    path = write(tmp_path, b"x")
    with pytest.raises(StoreError, match="ListBucket"):
        store.put_if_absent("pkgs/k", path, sha256(b"x"))


def test_missing_bucket(s3, tmp_path):
    path = write(tmp_path, b"x")
    store = S3Store("no-such-bucket", client=s3)
    with pytest.raises(StoreError, match="NoSuchBucket"):
        store.put_if_absent("pkgs/k", path, sha256(b"x"))


def test_open_store(tmp_path, aws_env):
    assert isinstance(open_store(f"file://{tmp_path}"), FolderStore)
    s = open_store("s3://bucket/some/prefix/", multipart_threshold_mb=64)
    assert (s.bucket, s.prefix, s.multipart_threshold) == ("bucket", "some/prefix/", 64 * MIB)
    assert open_store("s3://bucket").prefix == ""
    with pytest.raises(StoreError):
        open_store("https://bucket")
