"""The bucket: the Munki repo root on S3 or R2, or a local folder for tests.

Keys are relative to the Munki repo root (pkgs/…, catalogs/…, icons/…). The
store adds the bucket prefix.

Writes to pkgs/ are create-only (If-None-Match: *). An object that already
exists at a key is the same content (the key holds the SHA-256), so "already
present" counts as success, after a size check and a check of its sha256
metadata or SHA-256 checksum, when it has one.

Integrity of an upload:

- a single PUT (up to the multipart threshold) carries the file's SHA-256
  as x-amz-checksum-sha256: the hash in the key and in installer_item_hash.
  The server rejects the upload if the bytes it received don't match. After
  the upload, a HEAD with ChecksumMode must return that same checksum; a
  server that ignored the header returns none, and the upload fails
  instead of passing unchecked
- a multipart upload carries Content-MD5 on each part, and the object's
  ETag must then equal the MD5 of the part MD5s plus "-<parts>". No server
  checks a full-file SHA-256 on multipart (S3's SHA-256 is per part, and R2
  answers 501 NotImplemented to it on UploadPart), so the whole file is
  hashed again while the parts are read, and must match the key's SHA-256
  before the upload is completed
- the file's SHA-256 is also stored as `sha256` metadata

S3 documents x-amz-checksum-sha256 on PutObject. R2 doesn't, but verifies
it and returns it (experiments/real-bucket, 2026-12-19). R2 takes only one
checksum per request, so no Content-MD5 is sent next to it. boto3's own
default checksums (CRC32 since 1.36) are turned off: we send only what we
compute.
"""

import base64
import datetime
import hashlib
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from urllib.parse import unquote, urlparse

MIB = 1024 * 1024
DEFAULT_MULTIPART_THRESHOLD = 256 * MIB
DEFAULT_PART_SIZE = 64 * MIB
CHUNK = MIB


class StoreError(Exception):
    pass


@dataclass(frozen=True)
class StoredObject:
    key: str
    size: int
    etag: str = ""
    metadata: dict = field(default_factory=dict)
    checksum_sha256: str = ""  # base64, as x-amz-checksum-sha256
    checksum_type: str = ""  # FULL_OBJECT or COMPOSITE, when the server says


@dataclass(frozen=True)
class ListedObject:
    key: str
    size: int
    etag: str = ""
    last_modified: datetime.datetime | None = None  # aware, UTC


def file_md5_etag(path, part_size=None):
    """The ETag S3 and R2 give an object uploaded from this file: its MD5, or
    with part_size, the MD5 of the part MD5s plus "-<number of parts>"."""
    if part_size is None:
        h = hashlib.md5()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(CHUNK), b""):
                h.update(chunk)
        return h.hexdigest()
    digests = []
    with open(path, "rb") as f:
        while True:
            h, left = hashlib.md5(), part_size
            while left:
                chunk = f.read(min(CHUNK, left))
                if not chunk:
                    break
                h.update(chunk)
                left -= len(chunk)
            if left == part_size:
                break
            digests.append(h.digest())
    return f"{hashlib.md5(b''.join(digests)).hexdigest()}-{len(digests)}"


def sha256_checksum(path):
    """The x-amz-checksum-sha256 of a single-PUT object from this file."""
    return _b64(bytes.fromhex(sha256_file(path)))


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def _b64(digest):
    return base64.b64encode(digest).decode()


class FolderStore:
    """A local folder laid out like the bucket (tests, dry runs)."""

    def __init__(self, root):
        self.root = os.path.abspath(root)

    def __str__(self):
        return f"file://{self.root}/"

    def describe(self, key):
        return f"file://{os.path.join(self.root, key)}"

    def _path(self, key):
        path = os.path.normpath(os.path.join(self.root, key))
        if not path.startswith(self.root + os.sep):
            raise StoreError(f"key outside the store: {key!r}")
        return path

    def head(self, key):
        path = self._path(key)
        if not os.path.isfile(path):
            return None
        return StoredObject(key, os.path.getsize(path), checksum_sha256=sha256_checksum(path))

    def objects(self, prefix=""):
        """{key: ListedObject} for every object whose key starts with prefix."""
        found = {}
        for root, _dirs, files in os.walk(self.root):
            for name in files:
                path = os.path.join(root, name)
                key = os.path.relpath(path, self.root)
                if key.startswith(prefix) and not name.startswith(".upload-"):
                    st = os.stat(path)
                    found[key] = ListedObject(key, st.st_size, file_md5_etag(path), datetime.datetime.fromtimestamp(
                        st.st_mtime, datetime.UTC))
        return found

    def list(self, prefix=""):
        return {k: o.size for k, o in self.objects(prefix).items()}

    def put_bytes(self, key, data):
        """Write or overwrite (catalogs, icons): never used under pkgs/."""
        dest = self._path(key)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dest), prefix=".upload-")
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, dest)

    def delete(self, keys):
        """Delete these keys; returns {key: error} for the ones that failed."""
        errors = {}
        for key in keys:
            try:
                os.unlink(self._path(key))
            except OSError as e:
                errors[key] = str(e)
        return errors

    def put_if_absent(self, key, path, sha256):
        """True if stored, False if the key already held this content."""
        dest = self._path(key)
        try:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dest), prefix=".upload-")
        except OSError as e:
            raise StoreError(f"cannot write {self.describe(key)}: {e}") from None
        os.close(fd)
        try:
            shutil.copyfile(path, tmp)
            try:
                os.link(tmp, dest)  # atomic, fails if dest exists
            except FileExistsError:
                if sha256_file(dest) != sha256:
                    raise StoreError(f"{self.describe(key)} exists with different content") from None
                return False
            return True
        finally:
            os.unlink(tmp)


class S3Store:
    """An S3 or R2 bucket through boto3; prefix is the Munki repo root."""

    def __init__(self, bucket, prefix="", endpoint_url=None, region=None,
                 multipart_threshold=DEFAULT_MULTIPART_THRESHOLD, part_size=DEFAULT_PART_SIZE,
                 client=None):
        self.bucket = bucket
        self.prefix = prefix.strip("/") + "/" if prefix.strip("/") else ""
        self.multipart_threshold = multipart_threshold
        self.part_size = part_size
        self.client = client or self._make_client(endpoint_url, region)

    @staticmethod
    def _make_client(endpoint_url, region):
        import boto3
        from botocore.config import Config

        # response: R2 answers a ranged GET with the whole object's SHA-256 (S3
        # sends none), which botocore would compare with the range it got
        config = Config(
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            retries={"mode": "standard", "max_attempts": 5},
        )
        return boto3.client("s3", endpoint_url=endpoint_url, region_name=region, config=config)

    def __str__(self):
        return f"s3://{self.bucket}/{self.prefix}"

    def _key(self, key):
        return self.prefix + key

    def describe(self, key):
        return f"s3://{self.bucket}/{self._key(key)}"

    @staticmethod
    def _error(e):
        err = e.response.get("Error", {})
        status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        return err.get("Code", ""), status, err.get("Message", "") or str(e)

    def head(self, key):
        from botocore.exceptions import ClientError

        try:
            r = self.client.head_object(Bucket=self.bucket, Key=self._key(key), ChecksumMode="ENABLED")
        except ClientError as e:
            code, status, message = self._error(e)
            if code != "NoSuchBucket" and (status == 404 or code in ("404", "NoSuchKey", "NotFound")):
                return None
            hint = " (without s3:ListBucket a missing key gives 403)" if status == 403 else ""
            raise StoreError(f"HEAD {self.describe(key)}: {code or status} {message}{hint}") from None
        return StoredObject(key, r["ContentLength"], r.get("ETag", "").strip('"'), r.get("Metadata") or {},
                            r.get("ChecksumSHA256") or "", r.get("ChecksumType") or "")

    def objects(self, prefix=""):
        """{key: ListedObject} for every object whose key starts with prefix."""
        from botocore.exceptions import ClientError

        found = {}
        try:
            pages = self.client.get_paginator("list_objects_v2").paginate(
                Bucket=self.bucket, Prefix=self._key(prefix))
            for page in pages:
                for obj in page.get("Contents") or []:
                    key = obj["Key"][len(self.prefix):]
                    found[key] = ListedObject(key, obj["Size"], obj.get("ETag", "").strip('"'),
                                              obj.get("LastModified"))
        except ClientError as e:
            code, status, message = self._error(e)
            raise StoreError(f"listing {self.describe(prefix)}: {code or status} {message}") from None
        return found

    def list(self, prefix=""):
        return {k: o.size for k, o in self.objects(prefix).items()}

    def put_bytes(self, key, data):
        """Write or overwrite (catalogs, icons): never used under pkgs/.

        The SHA-256 checksum is checked by the server, as for installers."""
        from botocore.exceptions import ClientError

        try:
            self.client.put_object(Bucket=self.bucket, Key=self._key(key), Body=data,
                                   ChecksumAlgorithm="SHA256", ChecksumSHA256=_b64(hashlib.sha256(data).digest()))
        except ClientError as e:
            code, status, message = self._error(e)
            raise StoreError(f"PUT {self.describe(key)}: {code or status} {message}") from None

    def delete(self, keys):
        """Delete these keys, 1000 per request; returns {key: error} for the ones that failed."""
        from botocore.exceptions import ClientError

        keys, errors = list(keys), {}
        for i in range(0, len(keys), 1000):
            batch = keys[i:i + 1000]
            try:
                r = self.client.delete_objects(Bucket=self.bucket, Delete={
                    "Objects": [{"Key": self._key(k)} for k in batch], "Quiet": True})
            except ClientError as e:
                code, status, message = self._error(e)
                errors.update({k: f"{code or status} {message}" for k in batch})
                continue
            for err in r.get("Errors") or []:
                errors[err["Key"][len(self.prefix):]] = f"{err.get('Code')} {err.get('Message', '')}".strip()
        return errors

    def put_if_absent(self, key, path, sha256):
        """True if stored, False if the key already held this content."""
        size = os.path.getsize(path)
        existing = self.head(key)
        if existing is not None:
            self._check_existing(existing, path, size, sha256)
            return False
        if size <= self.multipart_threshold:
            stored, expected_checksum, expected_etag = self._put_single(key, path, sha256)
        else:
            stored, expected_checksum, expected_etag = self._put_multipart(key, path, sha256)
        obj = self.head(key)
        if obj is None:
            raise StoreError(f"{self.describe(key)} missing after upload")
        if not stored:  # lost a race to another writer of the same key
            self._check_existing(obj, path, size, sha256)
            return False
        if obj.size != size:
            raise StoreError(f"{self.describe(key)}: stored {obj.size} bytes, file has {size}")
        if expected_checksum:
            if not obj.checksum_sha256:
                raise StoreError(f"{self.describe(key)}: the server returned no SHA-256 checksum, so it may "
                                 "not have checked the upload")
            if obj.checksum_sha256 != expected_checksum:
                raise StoreError(f"{self.describe(key)}: SHA-256 checksum {obj.checksum_sha256} "
                                 f"!= expected {expected_checksum}")
        if expected_etag and obj.etag != expected_etag:
            raise StoreError(
                f"{self.describe(key)}: ETag {obj.etag} != expected {expected_etag}. Either the stored "
                "bytes differ, or the bucket doesn't use MD5 ETags (S3 with SSE-KMS)")
        return True

    def _check_existing(self, obj, path, size, sha256):
        where = self.describe(obj.key)
        if obj.size != size:
            raise StoreError(f"{where} exists with a different size ({obj.size}, file has {size})")
        stored_sha = obj.metadata.get("sha256")
        if stored_sha:
            if stored_sha != sha256:
                raise StoreError(f"{where} exists with sha256 {stored_sha}")
        elif obj.checksum_sha256 and "-" not in obj.checksum_sha256 and obj.checksum_type != "COMPOSITE":
            if obj.checksum_sha256 != _b64(bytes.fromhex(sha256)):
                raise StoreError(f"{where} exists with different content (SHA-256 checksum {obj.checksum_sha256})")
        elif obj.etag and "-" not in obj.etag and obj.etag != file_md5_etag(path):
            raise StoreError(f"{where} exists with different content (ETag {obj.etag})")

    def _put_single(self, key, path, sha256):
        from botocore.exceptions import ClientError

        checksum = _b64(bytes.fromhex(sha256))
        with open(path, "rb") as body:
            for attempt in range(3):
                body.seek(0)
                try:
                    self.client.put_object(
                        Bucket=self.bucket, Key=self._key(key), Body=body,
                        ChecksumAlgorithm="SHA256", ChecksumSHA256=checksum, IfNoneMatch="*",
                        Metadata={"sha256": sha256},
                    )
                    return True, checksum, None
                except ClientError as e:
                    code, status, message = self._error(e)
                    if status == 412 or code == "PreconditionFailed":
                        return False, checksum, None
                    if code == "ConditionalRequestConflict" and attempt < 2:
                        continue  # a concurrent write to the same key; retry
                    raise StoreError(f"upload to {self.describe(key)}: {code or status} {message}") from None
        raise StoreError(f"upload to {self.describe(key)} failed")

    def _put_multipart(self, key, path, sha256):
        from botocore.exceptions import ClientError

        s3_key = self._key(key)
        try:
            upload_id = self.client.create_multipart_upload(
                Bucket=self.bucket, Key=s3_key, Metadata={"sha256": sha256})["UploadId"]
        except ClientError as e:
            code, status, message = self._error(e)
            raise StoreError(f"upload to {self.describe(key)}: {code or status} {message}") from None
        try:
            parts, digests, whole = [], [], hashlib.sha256()
            with open(path, "rb") as f:
                while chunk := f.read(self.part_size):
                    whole.update(chunk)
                    digest = hashlib.md5(chunk).digest()
                    digests.append(digest)
                    r = self.client.upload_part(
                        Bucket=self.bucket, Key=s3_key, UploadId=upload_id,
                        PartNumber=len(digests), Body=chunk, ContentMD5=_b64(digest),
                    )
                    parts.append({"PartNumber": len(digests), "ETag": r["ETag"]})
            if whole.hexdigest() != sha256:
                raise StoreError(f"{path} changed during the upload: its SHA-256 is now {whole.hexdigest()}")
            expected_etag = f"{hashlib.md5(b''.join(digests)).hexdigest()}-{len(digests)}"
            try:
                self.client.complete_multipart_upload(
                    Bucket=self.bucket, Key=s3_key, UploadId=upload_id,
                    MultipartUpload={"Parts": parts}, IfNoneMatch="*",
                )
            except ClientError as e:
                code, status, _ = self._error(e)
                if status == 412 or code == "PreconditionFailed":
                    self._abort(s3_key, upload_id)
                    return False, None, expected_etag
                raise
            return True, None, expected_etag
        except ClientError as e:
            self._abort(s3_key, upload_id)
            code, status, message = self._error(e)
            raise StoreError(f"upload to {self.describe(key)}: {code or status} {message}") from None
        except BaseException:
            self._abort(s3_key, upload_id)
            raise

    def _abort(self, s3_key, upload_id):
        try:
            self.client.abort_multipart_upload(Bucket=self.bucket, Key=s3_key, UploadId=upload_id)
        except Exception:
            pass  # the bucket's abort-incomplete-uploads rule cleans up


def open_store(url, endpoint_url=None, region=None, multipart_threshold_mb=None):
    """s3://bucket[/prefix] or file:///path, the Munki repo root."""
    u = urlparse(url)
    if u.scheme == "file" and not u.netloc:
        return FolderStore(unquote(u.path))
    if u.scheme == "s3" and u.netloc:
        threshold = multipart_threshold_mb * MIB if multipart_threshold_mb else DEFAULT_MULTIPART_THRESHOLD
        return S3Store(u.netloc, unquote(u.path), endpoint_url, region, threshold)
    raise StoreError(f"bucket URL must be s3://bucket[/prefix] or file:///path, not {url!r}")


def store_from_config(bucket_config):
    return open_store(bucket_config.url, bucket_config.endpoint_url, bucket_config.region,
                      bucket_config.multipart_threshold_mb)
