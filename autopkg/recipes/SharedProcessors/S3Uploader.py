#!/usr/local/autopkg/python
"""S3Uploader: move the installer MunkiImporter just imported into the bucket.

Run as a post-processor after any .munki recipe:

    autopkg run --post com.zentral.autopkg.SharedProcessors/S3Uploader Firefox.munki

After MunkiImporter has copied an installer into the local repo, this:

1. checks the file's SHA-256 against the pkginfo's installer_item_hash,
2. stores it in the bucket under pkgs/<dir>/<sha256>/<basename> with a
   create-only write (an existing object at that key is the same content, so
   it counts as success),
3. rewrites installer_item_location (and uninstaller_item_location) in the
   pkginfo to that key,
4. deletes the local copy, so the local pkgs/ folder stays empty.

Any failure raises ProcessorError, so the recipe fails and no PR is made.

Settings come from AutoPkg prefs or -k (a --post step gets no Arguments):

- MUNKI_S3_URL: s3://bucket[/prefix] (prefix = the Munki repo root in the
  bucket), or file:///path for tests. Required.
- MUNKI_S3_ENDPOINT_URL: optional, e.g. the R2 endpoint.
- MUNKI_S3_AWS_CLI: optional path to the aws CLI (default: aws in PATH).
- MUNKI_S3_MULTIPART_THRESHOLD_MB: optional, default 256. Larger files go
  up as multipart uploads.
"""

import base64
import hashlib
import json
import os
import plistlib
import shutil
import subprocess
import tempfile
from urllib.parse import urlparse

from autopkglib import Processor, ProcessorError

__all__ = ["S3Uploader"]

# Above this size, upload as multipart (parallel parts, per-part retries).
# A single PutObject is capped at 5 GiB anyway.
MULTIPART_THRESHOLD = 256 * 1024**2
LOCATION_KEYS = (
    ("installer_item_location", "installer_item_hash"),
    ("uninstaller_item_location", "uninstaller_item_hash"),
)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def hashed_location(location, sha256):
    """apps/Firefox/Firefox-146.0.dmg -> apps/Firefox/<sha256>/Firefox-146.0.dmg

    Idempotent: a location that already has its hash folder is returned as is.
    """
    head, base = os.path.split(location)
    if os.path.basename(head) == sha256:
        return location
    return os.path.join(head, sha256, base)


class FileStore:
    """A local directory standing in for the bucket (tests, dry runs)."""

    def __init__(self, root):
        self.root = root

    def describe(self, key):
        return f"file://{os.path.join(self.root, key)}"

    def put_if_absent(self, key, path, sha256):
        """Returns True if stored, False if the key already existed."""
        dest = os.path.join(self.root, key)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dest), prefix=".upload-")
        os.close(fd)
        try:
            shutil.copyfile(path, tmp)
            try:
                os.link(tmp, dest)  # atomic, fails if dest exists
            except FileExistsError:
                if sha256_file(dest) != sha256:
                    raise ProcessorError(
                        f"{self.describe(key)} exists with different content"
                    )
                return False
            return True
        finally:
            os.unlink(tmp)


class S3Store:
    """The bucket, through the aws CLI (keeps boto3 out of AutoPkg's Python).

    Small files: one PutObject with If-None-Match: * and the full SHA-256 as
    checksum, so S3 itself checks the stored bytes against installer_item_hash.

    Large files: `aws s3 cp --no-overwrite`, i.e. a multipart upload (parallel
    parts, each with its own checksum and retries) completed with
    If-None-Match: *. S3 can't verify a full-object SHA-256 for multipart, so
    integrity rests on the per-part checksums plus a size check afterwards.

    Both paths HEAD the key first. `s3 cp --no-overwrite` on an existing key
    uploads every part, then aborts and exits 0 without a message.
    """

    def __init__(self, bucket, prefix, endpoint_url=None, aws_cli=None,
                 multipart_threshold=MULTIPART_THRESHOLD):
        self.bucket = bucket
        self.prefix = prefix.strip("/")
        self.endpoint_url = endpoint_url
        self.aws_cli = aws_cli or shutil.which("aws") or "aws"
        self.multipart_threshold = multipart_threshold

    def _key(self, key):
        return f"{self.prefix}/{key}" if self.prefix else key

    def describe(self, key):
        return f"s3://{self.bucket}/{self._key(key)}"

    def _run(self, cmd):
        if self.endpoint_url:
            cmd += ["--endpoint-url", self.endpoint_url]
        return subprocess.run(cmd, capture_output=True, text=True)

    def _s3api(self, *args):
        return self._run(
            [self.aws_cli, "s3api", *args, "--bucket", self.bucket, "--output", "json"]
        )

    def _head(self, key):
        p = self._s3api("head-object", "--key", self._key(key))
        if p.returncode == 0:
            return json.loads(p.stdout)
        if "Not Found" in p.stderr or "404" in p.stderr:
            return None
        raise ProcessorError(f"HEAD {self.describe(key)} failed: {p.stderr.strip()}")

    def _check_existing(self, key, head, path, sha256):
        if head.get("ContentLength") != os.path.getsize(path):
            raise ProcessorError(f"{self.describe(key)} exists with a different size")
        stored_sha = head.get("Metadata", {}).get("sha256")
        if stored_sha and stored_sha != sha256:
            raise ProcessorError(f"{self.describe(key)} exists with sha256 {stored_sha}")

    def _put_single(self, key, path, sha256):
        checksum = base64.b64encode(bytes.fromhex(sha256)).decode()
        for attempt in range(3):
            p = self._s3api(
                "put-object",
                "--key", self._key(key),
                "--body", path,
                "--if-none-match", "*",
                "--checksum-sha256", checksum,
                "--metadata", f"sha256={sha256}",
            )
            if p.returncode == 0:
                return True
            if "PreconditionFailed" in p.stderr:
                return False  # someone else stored it meanwhile; checked below
            if "ConditionalRequestConflict" in p.stderr and attempt < 2:
                continue  # concurrent write to the same key
            raise ProcessorError(f"Upload to {self.describe(key)} failed: {p.stderr.strip()}")
        raise ProcessorError(f"Upload to {self.describe(key)} failed")

    def _put_multipart(self, key, path, sha256):
        p = self._run([
            self.aws_cli, "s3", "cp", path, self.describe(key),
            "--no-overwrite",
            "--checksum-algorithm", "CRC64NVME",
            "--metadata", f"sha256={sha256}",
            "--only-show-errors",
        ])
        if p.returncode != 0:
            raise ProcessorError(f"Upload to {self.describe(key)} failed: {p.stderr.strip()}")
        return None  # stored or skipped: the CLI doesn't say, the HEAD below does

    def put_if_absent(self, key, path, sha256):
        head = self._head(key)
        if head is not None:
            self._check_existing(key, head, path, sha256)
            return False
        if os.path.getsize(path) <= self.multipart_threshold:
            stored = self._put_single(key, path, sha256)
        else:
            stored = self._put_multipart(key, path, sha256)
        head = self._head(key)
        if head is None:
            raise ProcessorError(f"{self.describe(key)} missing after upload")
        self._check_existing(key, head, path, sha256)
        return True if stored is None else stored


def make_store(url, endpoint_url=None, aws_cli=None, multipart_threshold_mb=None):
    u = urlparse(url)
    if u.scheme == "file":
        return FileStore(os.path.join(u.path, "pkgs"))
    if u.scheme == "s3" and u.netloc:
        prefix = u.path.strip("/")
        return S3Store(
            u.netloc,
            f"{prefix}/pkgs" if prefix else "pkgs",
            endpoint_url,
            aws_cli,
            int(multipart_threshold_mb) * 1024**2 if multipart_threshold_mb else MULTIPART_THRESHOLD,
        )
    raise ProcessorError(f"MUNKI_S3_URL must be s3://bucket[/prefix] or file:///path, not {url!r}")


class S3Uploader(Processor):
    """Stores the installer MunkiImporter just imported in the bucket under a
    SHA-256 key, rewrites the pkginfo location, and deletes the local copy."""

    description = __doc__
    input_variables = {
        "MUNKI_S3_URL": {
            "required": True,
            "description": "s3://bucket[/prefix] of the Munki repo root, or file:///path for tests.",
        },
        "MUNKI_S3_ENDPOINT_URL": {
            "required": False,
            "description": "S3 endpoint override (R2, local test server).",
        },
        "MUNKI_S3_AWS_CLI": {
            "required": False,
            "description": "Path to the aws CLI. Default: aws in PATH.",
        },
        "MUNKI_S3_MULTIPART_THRESHOLD_MB": {
            "required": False,
            "description": "Files above this size are uploaded as multipart. Default 256.",
        },
        "MUNKI_REPO": {"required": True, "description": "Local Munki repo."},
        "munki_repo_changed": {
            "required": False,
            "description": "Set by MunkiImporter. Nothing to do unless true.",
        },
        "pkginfo_repo_path": {
            "required": False,
            "description": "Set by MunkiImporter: the pkginfo it wrote.",
        },
    }
    output_variables = {
        "s3_uploader_summary_result": {"description": "What was stored where."},
    }

    def main(self):
        if not self.env.get("munki_repo_changed"):
            self.output("Nothing imported, nothing to upload.")
            return
        pkginfo_path = self.env.get("pkginfo_repo_path")
        if not pkginfo_path or not os.path.isfile(pkginfo_path):
            raise ProcessorError(f"pkginfo not found: {pkginfo_path!r}")
        with open(pkginfo_path, "rb") as f:
            pkginfo = plistlib.load(f)

        store = make_store(
            self.env["MUNKI_S3_URL"],
            self.env.get("MUNKI_S3_ENDPOINT_URL"),
            self.env.get("MUNKI_S3_AWS_CLI"),
            self.env.get("MUNKI_S3_MULTIPART_THRESHOLD_MB"),
        )
        pkgs_dir = os.path.join(self.env["MUNKI_REPO"], "pkgs")

        stored_locations = {}
        uploaded_local_paths = []
        for location_key, hash_key in LOCATION_KEYS:
            location = pkginfo.get(location_key)
            if not location:
                continue
            local_path = os.path.join(pkgs_dir, location)
            if not os.path.isfile(local_path):
                # Already in the bucket, e.g. a pkginfo the processor already handled.
                self.output(f"{location_key}: no local file at {location}, skipping")
                continue
            sha256 = sha256_file(local_path)
            expected = pkginfo.get(hash_key)
            if expected and expected != sha256:
                raise ProcessorError(
                    f"{location}: SHA-256 {sha256} does not match {hash_key} {expected}"
                )
            key = hashed_location(location, sha256)
            stored = store.put_if_absent(key, local_path, sha256)
            self.output(
                f"{'Stored' if stored else 'Already present'}: {store.describe(key)}"
            )
            pkginfo[location_key] = key
            pkginfo.setdefault(hash_key, sha256)
            stored_locations[location_key] = (key, "stored" if stored else "already present")
            uploaded_local_paths.append(local_path)

        if not stored_locations:
            return

        # Write the pkginfo first, then delete the local files: a crash in
        # between leaves a stray local file, never a pkginfo pointing nowhere.
        tmp = pkginfo_path + ".s3uploader"
        with open(tmp, "wb") as f:
            plistlib.dump(pkginfo, f)
        os.replace(tmp, pkginfo_path)
        if isinstance(self.env.get("munki_info"), dict):
            for location_key, (key, _) in stored_locations.items():
                self.env["munki_info"][location_key] = key

        for local_path in uploaded_local_paths:
            os.unlink(local_path)
            self._prune_empty_dirs(os.path.dirname(local_path), pkgs_dir)

        key, status = stored_locations.get(
            "installer_item_location", next(iter(stored_locations.values()))
        )
        row = {
            "name": pkginfo.get("name", ""),
            "version": pkginfo.get("version", ""),
            "location": key,
            "status": status,
        }
        if "uninstaller_item_location" in stored_locations:
            row["uninstaller_location"] = stored_locations["uninstaller_item_location"][0]
        self.env["s3_uploader_summary_result"] = {
            "summary_text": "The following installers were stored in the bucket:",
            "report_fields": list(row),
            "data": row,
        }

    @staticmethod
    def _prune_empty_dirs(path, stop):
        stop = os.path.abspath(stop)
        path = os.path.abspath(path)
        while path.startswith(stop + os.sep):
            try:
                os.rmdir(path)
            except OSError:
                return
            path = os.path.dirname(path)


if __name__ == "__main__":
    PROCESSOR = S3Uploader()
    PROCESSOR.execute_shell()
