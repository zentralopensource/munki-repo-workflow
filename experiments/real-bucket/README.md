# Experiment: the bucket store against a real bucket

Runs the library's `S3Store` and `munki-repo-workflow installer put` against
a real S3 or R2 bucket, for what a local moto server can't show: whether
`x-amz-checksum-sha256` and `Content-MD5` are verified (moto stores any
checksum it's given), the checksums and ETags returned, create-only writes
(`If-None-Match: *`) on PutObject and CompleteMultipartUpload, the status of
a HEAD on a missing key, and a race between writers. Results and context:
[docs/design.md](../../docs/design.md#experiment-real-buckets).

```bash
# R2
export AWS_ACCESS_KEY_ID=… AWS_SECRET_ACCESS_KEY=… AWS_REGION=auto
uv run python experiments/real-bucket/run_cases.py \
  s3://<bucket>/munki-repo-workflow-test/ \
  --endpoint-url https://<account>.r2.cloudflarestorage.com

# S3
AWS_PROFILE=… AWS_REGION=<bucket region> uv run python experiments/real-bucket/run_cases.py \
  s3://<bucket>/munki-repo-workflow-test/
```

On a versioned S3 bucket the clean-up also deletes the old versions under
the run prefix.

Everything is written under `<prefix>/<run id>/` (the prefix must contain
`test`) and deleted at the end, with any unfinished multipart upload. Keep
the prefix outside the Munki repo's `pkgs/`, `catalogs/` and `icons/`.
Results go to `work/results-<run id>.json`, which is git-ignored: error
messages in it can name the bucket.
