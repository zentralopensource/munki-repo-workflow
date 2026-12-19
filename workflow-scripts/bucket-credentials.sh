#!/bin/bash
# Static bucket keys (R2, or S3 without OIDC) for the next steps of the job.
# With an S3 role (OIDC), configure-aws-credentials does this instead.
#
#   KEY_ID=… SECRET=… bucket-credentials.sh
set -euo pipefail
if [ -z "${KEY_ID:-}" ] || [ -z "${SECRET:-}" ]; then
  echo "no bucket credentials: pass aws_role_arn, or the BUCKET_ACCESS_KEY_ID / BUCKET_SECRET_ACCESS_KEY secrets" >&2
  exit 1
fi
{
  echo "AWS_ACCESS_KEY_ID=$KEY_ID"
  echo "AWS_SECRET_ACCESS_KEY=$SECRET"
} >> "$GITHUB_ENV"
