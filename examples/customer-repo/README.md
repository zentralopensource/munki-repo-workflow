# Example customer repo

What a repo that uses munki-repo-workflow holds: configuration, overrides,
pkgsinfo and download state. No code. Copy this folder to start a new repo;
it's the seed of the template repo.

```
munki-repo-workflow.toml           # schema com.zentral.munki.config/v1
autopkg/RecipeOverrides/           # local.munki.<Name> overrides
autopkg/repos.txt                  # AutoPkg recipe repos
autopkg/recipes/                   # the repo's own recipes (optional)
autopkg/download-state/            # com.zentral.autopkg.download/v1, add-only
munki_repo/pkgsinfo/  icons/  client_resources/
.github/workflows/                 # callers of the reusable workflows
.github/dependabot.yml             # proposes the library bumps
```

`munki_repo/pkgs/` and `catalogs/` are never in git (`.gitignore`).

## Setting it up

1. **Pin the workflows.** In every file of `.github/workflows/`, replace
   `RELEASE_COMMIT_SHA # vX.Y.Z` with the commit of a release and its tag.
   Pinning the workflow also pins the library: each reusable workflow
   installs the library from its own commit. `.github/dependabot.yml`
   then proposes each new release as one PR that moves every caller.
2. **The bucket.** Fill in `[bucket]` in `munki-repo-workflow.toml`, then,
   with admin credentials:

   ```bash
   munki-repo-workflow bucket init --dry-run
   munki-repo-workflow bucket init
   ```

   One set of credentials per job, as in `docs/design.md` §1a. With R2,
   API tokens scoped to the bucket; with S3, pass `aws_role_arn` to the
   workflows instead of keys, an OIDC role per job.

   | Secret | Job | Access |
   | --- | --- | --- |
   | `BUCKET_PKGS_*` | autopkg, import | write `pkgs/`, list |
   | `BUCKET_PUBLISH_*` | publish | write `catalogs/`, `icons/`, `client_resources/`, list |
   | `BUCKET_READ_*` | check | read, list |
   | `BUCKET_PRUNE_*` | prune | delete `pkgs/`, list |

3. **This repo's own GitHub App,** never one shared with another customer:
   - Contents and Pull requests read & write;
   - installed on this repo only ("Only select repositories");
   - its client ID in the `MUNKI_APP_CLIENT_ID` variable, its private key
     in the `MUNKI_APP_PRIVATE_KEY` secret.

   PRs it opens start the `check` workflow; PRs opened with `GITHUB_TOKEN`
   would not. Its key can make tokens for every repo the App is installed
   on, hence one App per customer.
4. **Zentral and Slack:** `ZENTRAL_API_TOKEN` (sync permission on the
   repository) and `SLACK_WEBHOOK_URL` secrets.
5. **Branch protection** on `main`: require the `check` workflow.

## First runs

- `munki-repo-workflow config check` locally.
- Dispatch **AutoPkg** with `seed_state` on, once, after migrating an
  existing repo: it records the download state of what's already imported,
  so hosted runners don't download everything on every run.
- Dispatch **Prune**: it's a dry run until you set `dry_run: false` in the
  scheduled call; read a few weekly reports first.
