"""The library's bucket store against a real S3 or R2 bucket.

Checks what moto can't: whether the server verifies SHA-256 checksums (and
Content-MD5), the checksums and ETags it returns, create-only writes
(If-None-Match) on PutObject and CompleteMultipartUpload, the status of a
HEAD on a missing key, and the whole `installer put` path.

    AWS_ACCESS_KEY_ID=… AWS_SECRET_ACCESS_KEY=… AWS_REGION=auto \\
      uv run python experiments/real-bucket/run_cases.py s3://<bucket>/<test-prefix>/ \\
      [--endpoint-url https://<account>.r2.cloudflarestorage.com]

Everything goes under <test-prefix>/<run id>/, which must contain "test", and
is deleted at the end (objects and unfinished multipart uploads). Never point
it at a Munki repo root. Results go to work/results-<run id>.json, without
the bucket name.
"""

import argparse
import base64
import concurrent.futures
import hashlib
import json
import os
import plistlib
import subprocess
import sys
import time
from urllib.parse import urlparse

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from munki_repo_workflow.store import (
    MIB,
    S3Store,
    StoreError,
    file_md5_etag,
    sha256_file,
)

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.join(HERE, "work")


def b64(digest):
    return base64.b64encode(digest).decode()


def error_of(e):
    err = e.response.get("Error", {})
    return f"{e.response.get('ResponseMetadata', {}).get('HTTPStatusCode')} {err.get('Code')}"


class Run:
    def __init__(self, args):
        u = urlparse(args.url)
        self.bucket = u.netloc
        self.run_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        self.prefix = f"{u.path.strip('/')}/{self.run_id}/"
        self.endpoint_url = args.endpoint_url
        quiet = Config(request_checksum_calculation="when_required",
                       response_checksum_validation="when_required")
        self.client = boto3.client("s3", endpoint_url=args.endpoint_url, config=quiet)
        # boto3's defaults (CRC32 checksums since 1.36), to see what the server does with them
        self.default_client = boto3.client("s3", endpoint_url=args.endpoint_url)
        self.results = []
        os.makedirs(WORK, exist_ok=True)

    def key(self, rel):
        return self.prefix + rel

    def file(self, name, size):
        path = os.path.join(WORK, self.run_id, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(os.urandom(size))
        return path

    def case(self, name, fn):
        t = time.monotonic()
        try:
            outcome = fn()
            ok = True
        except Exception as e:  # noqa: BLE001 - every outcome is a result here
            outcome, ok = f"{type(e).__name__}: {e}", False
        r = {"case": name, "ok": ok, "outcome": outcome, "seconds": round(time.monotonic() - t, 2)}
        self.results.append(r)
        print(f"{'ok  ' if ok else 'FAIL'} {name}: {outcome}", flush=True)
        return r

    # --- cases -------------------------------------------------------------

    def cases(self):
        store = S3Store(self.bucket, self.prefix, client=self.client,
                        multipart_threshold=5 * MIB, part_size=5 * MIB)
        small = self.file("small.pkg", 300_000)
        small_sha = sha256_file(small)
        big = self.file("big.pkg", 12 * MIB + 123)
        big_sha = sha256_file(big)
        with open(small, "rb") as f:
            small_bytes = f.read()

        def single_put():
            stored = store.put_if_absent("pkgs/small.pkg", small, small_sha)
            head = self.client.head_object(Bucket=self.bucket, Key=self.key("pkgs/small.pkg"),
                                           ChecksumMode="ENABLED")
            assert stored is True, stored
            assert head["ChecksumSHA256"] == b64(bytes.fromhex(small_sha)), head.get("ChecksumSHA256")
            assert head["Metadata"] == {"sha256": small_sha}, head["Metadata"]
            md5 = "MD5" if head["ETag"].strip('"') == hashlib.md5(small_bytes).hexdigest() else "not the MD5"
            return (f"stored; HEAD checksum = the file's SHA-256, type {head.get('ChecksumType')}; "
                    f"ETag {md5}; metadata sha256 kept")
        self.case("single PUT through the store (SHA-256 checksum + If-None-Match)", single_put)

        def store_wrong_sha():
            try:
                store.put_if_absent("pkgs/wrong-key-sha.pkg", small, hashlib.sha256(b"other").hexdigest())
            except StoreError as e:
                return f"refused: {str(e).split(': ', 1)[-1]}"
            return "STORED with a SHA-256 that isn't the file's"
        self.case("single PUT through the store, SHA-256 not the file's", store_wrong_sha)

        self.case("same key again (HEAD first)",
                  lambda: "already present" if store.put_if_absent("pkgs/small.pkg", small, small_sha) is False
                  else "stored again?!")

        def raw_412():
            try:
                self.client.put_object(Bucket=self.bucket, Key=self.key("pkgs/small.pkg"), Body=small_bytes,
                                       IfNoneMatch="*")
            except ClientError as e:
                return f"rejected: {error_of(e)}"
            return "ACCEPTED: overwrote an existing key"
        self.case("PutObject If-None-Match on an existing key", raw_412)

        def wrong_md5():
            try:
                self.client.put_object(Bucket=self.bucket, Key=self.key("pkgs/wrong-md5.pkg"), Body=small_bytes,
                                       ContentMD5=b64(hashlib.md5(b"other").digest()))
            except ClientError as e:
                return f"rejected: {error_of(e)}"
            return "ACCEPTED a wrong Content-MD5"
        self.case("PutObject with a wrong Content-MD5", wrong_md5)

        def wrong_sha256():
            try:
                self.client.put_object(Bucket=self.bucket, Key=self.key("pkgs/wrong-sha.pkg"), Body=small_bytes,
                                       ChecksumSHA256=b64(hashlib.sha256(b"other").digest()))
            except ClientError as e:
                return f"rejected: {error_of(e)}"
            return "ACCEPTED a wrong x-amz-checksum-sha256 (not verified)"
        self.case("PutObject with a wrong x-amz-checksum-sha256", wrong_sha256)

        def right_sha256():
            r = self.client.put_object(Bucket=self.bucket, Key=self.key("pkgs/right-sha.pkg"), Body=small_bytes,
                                       ChecksumSHA256=b64(hashlib.sha256(small_bytes).digest()))
            head = self.client.head_object(Bucket=self.bucket, Key=self.key("pkgs/right-sha.pkg"),
                                           ChecksumMode="ENABLED")
            return (f"accepted; PutObject returned ChecksumSHA256={'ChecksumSHA256' in r}, "
                    f"HeadObject returned ChecksumSHA256={'ChecksumSHA256' in head}")
        self.case("PutObject with the right x-amz-checksum-sha256", right_sha256)

        def md5_and_sha256():
            try:
                self.client.put_object(Bucket=self.bucket, Key=self.key("pkgs/both.pkg"), Body=small_bytes,
                                       ContentMD5=b64(hashlib.md5(small_bytes).digest()),
                                       ChecksumSHA256=b64(hashlib.sha256(small_bytes).digest()))
            except ClientError as e:
                return f"rejected: {error_of(e)}: {e.response.get('Error', {}).get('Message', '')}"
            return "accepted"
        self.case("PutObject with Content-MD5 and x-amz-checksum-sha256 together", md5_and_sha256)

        def sdk_default():
            r = self.default_client.put_object(Bucket=self.bucket, Key=self.key("pkgs/sdk-default.pkg"),
                                               Body=small_bytes)
            got = self.client.get_object(Bucket=self.bucket, Key=self.key("pkgs/sdk-default.pkg"))["Body"].read()
            assert got == small_bytes
            return f"accepted, bytes intact; response checksums: {[k for k in r if k.startswith('Checksum')]}"
        self.case("PutObject with boto3's default checksums (CRC32)", sdk_default)

        def multipart():
            stored = store.put_if_absent("pkgs/big.pkg", big, big_sha)
            head = self.client.head_object(Bucket=self.bucket, Key=self.key("pkgs/big.pkg"), ChecksumMode="ENABLED")
            etag = head["ETag"].strip('"')
            assert stored is True
            assert etag == file_md5_etag(big, 5 * MIB), (etag, file_md5_etag(big, 5 * MIB))
            body = self.client.get_object(Bucket=self.bucket, Key=self.key("pkgs/big.pkg"))["Body"]
            h = hashlib.sha256()
            for chunk in iter(lambda: body.read(MIB), b""):
                h.update(chunk)
            assert h.hexdigest() == big_sha
            return (f"stored in 3 parts; ETag {etag} as computed; downloaded SHA-256 matches; "
                    f"HEAD checksums: {[k for k in head if k.startswith('Checksum')]}")
        self.case("multipart upload through the store (Content-MD5 per part)", multipart)

        def part_wrong_sha():
            key = self.key("pkgs/part-sha.pkg")
            upload_id = self.client.create_multipart_upload(Bucket=self.bucket, Key=key,
                                                            ChecksumAlgorithm="SHA256")["UploadId"]
            try:
                self.client.upload_part(Bucket=self.bucket, Key=key, UploadId=upload_id, PartNumber=1,
                                        Body=small_bytes, ChecksumSHA256=b64(hashlib.sha256(b"other").digest()))
                outcome = "ACCEPTED a wrong x-amz-checksum-sha256"
            except ClientError as e:
                outcome = f"rejected: {error_of(e)}: {e.response.get('Error', {}).get('Message', '')[:60]}"
            self.client.abort_multipart_upload(Bucket=self.bucket, Key=key, UploadId=upload_id)
            return outcome
        self.case("UploadPart with a wrong x-amz-checksum-sha256 (not used by the store)", part_wrong_sha)

        def multipart_412():
            key = self.key("pkgs/big.pkg")
            upload_id = self.client.create_multipart_upload(Bucket=self.bucket, Key=key)["UploadId"]
            with open(big, "rb") as f:
                chunk = f.read(5 * MIB)
            part = self.client.upload_part(Bucket=self.bucket, Key=key, UploadId=upload_id, PartNumber=1,
                                           Body=chunk, ContentMD5=b64(hashlib.md5(chunk).digest()))
            try:
                self.client.complete_multipart_upload(
                    Bucket=self.bucket, Key=key, UploadId=upload_id, IfNoneMatch="*",
                    MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": part["ETag"]}]})
                outcome = "ACCEPTED: overwrote an existing key"
            except ClientError as e:
                outcome = f"rejected: {error_of(e)}"
            try:
                self.client.abort_multipart_upload(Bucket=self.bucket, Key=key, UploadId=upload_id)
                outcome += "; abort afterwards: OK"
            except ClientError as e:
                outcome += f"; abort afterwards: {error_of(e)}"
            size = self.client.head_object(Bucket=self.bucket, Key=key)["ContentLength"]
            return outcome + f"; object still {size} bytes"
        self.case("CompleteMultipartUpload If-None-Match on an existing key", multipart_412)

        def part_wrong_md5():
            key = self.key("pkgs/part-md5.pkg")
            upload_id = self.client.create_multipart_upload(Bucket=self.bucket, Key=key)["UploadId"]
            try:
                self.client.upload_part(Bucket=self.bucket, Key=key, UploadId=upload_id, PartNumber=1,
                                        Body=small_bytes, ContentMD5=b64(hashlib.md5(b"other").digest()))
                outcome = "ACCEPTED a wrong Content-MD5"
            except ClientError as e:
                outcome = f"rejected: {error_of(e)}"
            self.client.abort_multipart_upload(Bucket=self.bucket, Key=key, UploadId=upload_id)
            return outcome
        self.case("UploadPart with a wrong Content-MD5", part_wrong_md5)

        def head_missing():
            key = self.key(f"pkgs/never-written-{os.urandom(8).hex()}.pkg")
            try:
                self.client.head_object(Bucket=self.bucket, Key=key)
                return "FOUND a key that was never written"
            except ClientError as e:
                raw = f"HTTP {error_of(e)}"
            return f"raw HeadObject: {raw}; store.head: {store.head(key[len(self.prefix):])}"
        self.case("HEAD on a key never written", head_missing)

        def race():
            path = self.file("race.pkg", 200_000)
            sha = sha256_file(path)
            stores = [S3Store(self.bucket, self.prefix, endpoint_url=self.endpoint_url) for _ in range(4)]

            def miss_first_head(s):  # so all four write, instead of finding the key
                real, calls = s.head, []

                def head(key):
                    calls.append(key)
                    return None if len(calls) == 1 else real(key)
                s.head = head

            for s in stores:
                miss_first_head(s)
            with concurrent.futures.ThreadPoolExecutor(4) as pool:
                outcomes = list(pool.map(lambda s: s.put_if_absent("pkgs/race.pkg", path, sha), stores))
            assert outcomes.count(True) == 1, outcomes
            return f"4 concurrent create-only writes: {outcomes.count(True)} stored, {outcomes.count(False)} got 412"
        self.case("4 writers race for one key", race)

        def existing_different():
            other = self.file("other.pkg", 300_000)
            try:
                store.put_if_absent("pkgs/small.pkg", other, sha256_file(other))
            except StoreError as e:
                return f"refused: {e}"
            return "ACCEPTED different content at an existing key"
        self.case("existing key, different content", existing_different)

        def cli():
            repo = os.path.join(WORK, self.run_id, "repo")
            munki = os.path.join(repo, "munki_repo")
            os.makedirs(os.path.join(munki, "pkgs", "apps", "Test"))
            os.makedirs(os.path.join(munki, "pkgsinfo", "apps", "Test"))
            installer = os.path.join(munki, "pkgs", "apps", "Test", "Test-1.0.pkg")
            with open(installer, "wb") as f:
                f.write(os.urandom(70_000))
            sha = sha256_file(installer)
            pkginfo = os.path.join(munki, "pkgsinfo", "apps", "Test", "Test-1.0.plist")
            with open(pkginfo, "wb") as f:
                plistlib.dump({"name": "Test", "version": "1.0", "installer_item_location": "apps/Test/Test-1.0.pkg",
                               "installer_item_hash": sha}, f)
            with open(os.path.join(repo, "munki-repo-workflow.toml"), "w") as f:
                f.write('schema = "com.zentral.munki.config/v1"\n[bucket]\n'
                        f'url = "s3://{self.bucket}/{self.prefix.rstrip("/")}"\n'
                        + (f'endpoint_url = "{self.endpoint_url}"\n' if self.endpoint_url else ""))
            p = subprocess.run([sys.executable, "-m", "munki_repo_workflow", "installer", "put", "--pkginfo", pkginfo,
                                "--munki-repo", munki, "--json"], capture_output=True, text=True)
            assert p.returncode == 0, p.stderr
            result = json.loads(p.stdout)["results"][0]
            with open(pkginfo, "rb") as f:
                location = plistlib.load(f)["installer_item_location"]
            self.client.head_object(Bucket=self.bucket, Key=self.key("pkgs/" + location))
            assert not os.path.exists(installer)
            return f"{result['status']}; pkginfo now points at apps/Test/<sha256>/Test-1.0.pkg, local copy deleted"
        self.case("munki-repo-workflow installer put (CLI, config file)", cli)

    # --- clean-up ------------------------------------------------------------

    def cleanup(self):
        assert self.prefix.count("/") >= 2 and "test" in self.prefix
        deleted = 0
        for page in self.client.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=self.prefix):
            for obj in page.get("Contents") or []:
                assert obj["Key"].startswith(self.prefix)
                self.client.delete_object(Bucket=self.bucket, Key=obj["Key"])
                deleted += 1
        try:
            versioning = self.client.get_bucket_versioning(Bucket=self.bucket).get("Status")
        except ClientError:
            versioning = None  # R2 doesn't implement versioning
        if versioning:
            for page in self.client.get_paginator("list_object_versions").paginate(Bucket=self.bucket,
                                                                                   Prefix=self.prefix):
                for v in (page.get("Versions") or []) + (page.get("DeleteMarkers") or []):
                    assert v["Key"].startswith(self.prefix)
                    self.client.delete_object(Bucket=self.bucket, Key=v["Key"], VersionId=v["VersionId"])
                    deleted += 1
        aborted = 0
        uploads = self.client.list_multipart_uploads(Bucket=self.bucket, Prefix=self.prefix).get("Uploads") or []
        for u in uploads:
            assert u["Key"].startswith(self.prefix)
            self.client.abort_multipart_upload(Bucket=self.bucket, Key=u["Key"], UploadId=u["UploadId"])
            aborted += 1
        left = self.client.list_objects_v2(Bucket=self.bucket, Prefix=self.prefix).get("KeyCount", 0)
        print(f"clean-up: deleted {deleted} objects, aborted {aborted} uploads, {left} left under the run prefix")
        return {"deleted": deleted, "aborted_uploads": aborted, "left": left}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("url", help="s3://bucket/<test prefix>/ (the prefix must contain 'test')")
    ap.add_argument("--endpoint-url")
    args = ap.parse_args()
    u = urlparse(args.url)
    if u.scheme != "s3" or not u.netloc or "test" not in u.path.strip("/"):
        sys.exit("refusing: give s3://bucket/<prefix>/ with a prefix that contains 'test'")
    run = Run(args)
    print(f"run prefix: {run.prefix}")
    try:
        run.cases()
    finally:
        cleanup = run.cleanup()
    out = os.path.join(WORK, f"results-{run.run_id}.json")
    with open(out, "w") as f:
        json.dump({"run_id": run.run_id, "endpoint": "custom" if args.endpoint_url else "aws",
                   "results": run.results, "cleanup": cleanup}, f, indent=1)
    print(f"results: {out}")


if __name__ == "__main__":
    main()
