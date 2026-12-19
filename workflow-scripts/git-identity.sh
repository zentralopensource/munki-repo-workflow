#!/bin/bash
# Commit as the GitHub App's bot user: <slug>[bot] and its noreply address.
#
#   GH_TOKEN=<app token> APP_SLUG=<slug> git-identity.sh
set -euo pipefail
id=$(curl -fsS -H "Authorization: Bearer $GH_TOKEN" -H "Accept: application/vnd.github+json" \
       "${GITHUB_API_URL:-https://api.github.com}/users/${APP_SLUG}%5Bbot%5D" \
     | python -c 'import json, sys; print(json.load(sys.stdin)["id"])')
{
  echo "GIT_AUTHOR_NAME=${APP_SLUG}[bot]"
  echo "GIT_AUTHOR_EMAIL=${id}+${APP_SLUG}[bot]@users.noreply.github.com"
} >> "$GITHUB_ENV"
