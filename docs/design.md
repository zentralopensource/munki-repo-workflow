# CI design: storage, runners and AutoPkg cache

Status: **draft**, 2026-11-17. Research and one experiment, nothing built yet.

## Summary

- **Git** holds the metadata: pkgsinfo, overrides, scripts, icons, and the
  wrapper's download state.
- **One bucket** holds the installers and the built catalogs. Zentral reads
  the bucket, and Munki clients download from it through signed URLs.
- **AutoPkg** runs with the community recipes, unchanged. A post-processor of
  our own (`S3Uploader`, run with `autopkg run --post`) uploads each new
  installer to the bucket **during the run**. The key includes the file's
  SHA-256, and the processor rewrites `installer_item_location` to match.
- **The PR flow stays.** The PR changes only pkgsinfo. The installer is
  already at its final key, so a merge copies nothing.
- **Git decides what is in use.** A prune job deletes every object that no
  pkginfo on `main` or on an open PR branch references, after a grace period.
  A closed, unmerged PR leaves an orphan, and the prune removes it.
- **Catalogs** are built from pkgsinfo alone (`makecatalogs -s`) and checked
  against one bucket listing. No job ever needs all the installers locally.
- **The AutoPkg cache** lives on a persistent Mac mini runner. The only hack
  is for ephemeral runners. Our wrapper keeps a small download-state file
  per recipe in git (file name, size, ETag, Last-Modified), in a format we
  own. From it, the wrapper writes AutoPkg's `.info.json` and an empty sparse
  file, so AutoPkg sees a warm cache. If that fails, the runner just
  downloads everything once.

## Problem

A customer repo holds around 50 AutoPkg overrides, plus manual imports and
internal items. Our first setup keeps installers in **git-LFS** and runs
everything on fresh GitHub-hosted runners. At this size that hurts: LFS storage and bandwidth
costs, workarounds for runner disk space, and every weekly AutoPkg run
downloads every installer again.

Goals:

1. No installers in git, not even as LFS pointers.
2. One bucket, which is also what Munki clients read. No second copy, no
   mirror bucket.
3. The bucket behaves as much as possible like the local Munki repo:
   standard tools, readable paths, AutoPkg's normal import logic.
4. AutoPkg does not download unchanged installers again.
5. Community recipes, unchanged. No fork or reimplementation of AutoPkg or
   Munki.

## Which steps need the installer files

Only two steps need the installer's bytes:

- **AutoPkg's download cache**, the input. It's needed for change detection
  and for the signature check and unpacking.
- **MunkiImporter's copy into `pkgs/`**, the output.

Everything else only needs names, sizes or hashes, and a bucket listing
provides those:

| Step | git-LFS setup today | Here |
| --- | --- | --- |
| Catalogs before the AutoPkg run, so `MunkiImporter` sees existing versions | `makecatalogs` on LFS pointer files (existence is enough) | `makecatalogs -s` from pkgsinfo |
| Duplicate detection in `MunkiImporter` | hash match against the catalogs | same |
| Storing the import | `git add munki_repo`, installer goes to LFS | `S3Uploader` puts it in the bucket |
| Publishing to clients | `aws s3 sync … --size-only --delete` from a checkout with `lfs: true` | upload catalogs and icons only |
| Clean-up | `repoclean -a --keep 2` on the files | lifecycle job on pkgsinfo + bucket prune job |

Zentral's monolith S3 backend reads `catalogs/all`, `icons/_icon_hashes.plist`
and `client_resources/` from the bucket. It serves `pkgs/` and `icons/`
through CloudFront-signed or presigned URLs (3-minute expiry), and only for
items in the catalogs.

## Options considered

| Option | How | Verdict |
| --- | --- | --- |
| git-LFS (current setup) | installers in LFS, sync of a checkout to the bucket | rejected: LFS cost and runner disk space at this size |
| [munki-s3-sync](https://github.com/fuzzylogiq/munki-s3-sync) | content-addressed store bucket + git hooks + sync into a second, normal-layout bucket | rejected: two buckets, no garbage collection, no hash check after multipart uploads, AutoPkg still downloads everything. Borrowed: pkginfo as the index. |
| Mount the bucket ([rclone `nfsmount`](https://rclone.org/commands/rclone_nfsmount/), no macFUSE or kernel extension) | `pkgs/` is the bucket; every tool unchanged | rejected for writes: uploads are asynchronous (written about 5 s after close, retried in the background), so AutoPkg reports success before the upload. Also: a daemon to look after, empty folders disappear, `repoclean` deletes straight from the production bucket, and `git clean -ffdx` deletes through a mount inside the checkout. Possible later as a read-only browsing mount. |
| Munki repo plugin ([Munki-s3Repo-Plugin](https://github.com/clburlison/Munki-s3Repo-Plugin), or our own split plugin) | `MUNKI_REPO_PLUGIN` for `MunkiImporter` | works, but ties AutoPkg to Munki's Python libs (`munkitools_pythonlibs` on Munki 7), and Munki 7's Swift tools can't load Python plugins. The post-processor does the same with less coupling. |
| git-annex `exporttree` / DVC | pointer files in git, export to S3 | rejected: pointer files in git and a tool nobody on the team runs |
| **AutoPkg post-processor + hash-based keys** | see below | **chosen** |

## Design

### 1. Bucket layout

```
pkgs/apps/Firefox/<sha256>/Firefox-146.0.dmg   installers, never overwritten
catalogs/all, catalogs/testing, …               built from pkgsinfo on main
icons/…, icons/_icon_hashes.plist               from git
client_resources/…                              from git (if used)
```

Nothing else goes in the bucket: AutoPkg's download state lives in git
(section 5).

`installer_item_location` (relative to `pkgs/`) becomes
`apps/Firefox/<sha256>/Firefox-146.0.dmg`:

- **Readable:** the app folder and file name stay as `MunkiImporter` chose
  them (`MUNKI_REPO_SUBDIR`). The extension is kept, since Munki uses `.dmg`
  to decide whether to mount.
- **No name collisions:** if a vendor rebuilds the same version, the new file
  gets a new key. No `__1` naming and no overwrite of a file clients may have
  cached.
- **Idempotent upload:** with a conditional put (`If-None-Match: *`), a 412
  means "this exact content is already there".
- **Identical files stored once,** even when they are imported under two
  names.
- **Simple pruning:** delete what is in the bucket listing but no longer
  referenced.

The bucket is private (Zentral signs every download).

**No versioning, no trash, no backup: an accepted risk.** Because keys are
content-addressed and writes are create-only, overwrites can't happen. The
only way to lose an installer is a wrong delete by the prune job: a bug, a
stolen prune credential, or a change of mind after the grace period. The
recovery is to re-run the recipe, or re-import the file:

- **AutoPkg apps:** the vendor serves the current version again, and that's
  what the catalogs point to.
- **Manual downloads and internal builds:** re-imported from their source
  (the vendor portal, the internal project's release artifacts).
- **Older versions** that a vendor no longer serves may be gone for good.
  We accept that.

The prune's own safeguards (referenced set from git, grace period,
dry-run report, sanity checks) keep the risk small. This keeps the setup
identical on S3 and R2, without bucket features or a trash prefix.

### 1a. Access: who can write where

**Requirement: only `S3Uploader`, run by CI, writes to `pkgs/`.** The rest
of the integrity story depends on it:

- the hash in the key
- the create-only write
- treating "key exists" as "same content"

Nothing re-checks the content of an existing key. The Munki client's
`installer_item_hash` check is the last line of defense, and it only turns
a bad object into a failed install.

| Who | Credentials | Allowed | Not allowed |
| --- | --- | --- | --- |
| Zentral (monolith) | its own key or role | `GetObject`, `ListBucket`, `GetBucketLocation` (as in Zentral's backend README) | any write |
| AutoPkg run, manual import, internal items (Mac mini) | OIDC role, scheduled/dispatched workflows on `main` only | `PutObject` on `pkgs/*`; `GetObject` on `pkgs/*` (needed for HEAD); `ListBucket`; `AbortMultipartUpload` (the store aborts a multipart upload that fails or gets a 412) | `DeleteObject`; any write to `catalogs/`, `icons/` |
| Build (push to `main`) | OIDC role, `main` only | `PutObject` on `catalogs/*`, `icons/*`, `client_resources/*`; `ListBucket` for the inventory check | any write to `pkgs/` |
| Prune (weekly) | OIDC role, `main` only | `ListBucket`, `DeleteObject` on `pkgs/*` | `PutObject` |
| Humans | console/admin, break-glass | everything, logged | routine use |

Further rules:

- **Every role gets `ListBucket`** (on R2, `ListObjectsV2` on its
  prefixes), whether or not it lists anything. Without it, S3 answers a
  HEAD on a missing key with 403 instead of 404, so "not uploaded yet"
  looks like "access denied". The store doesn't guess: a 403 on HEAD stops
  it with an error that names `ListBucket`, so a role missing it fails its
  first run instead of misbehaving. Listing only shows key names (hashes
  and file names), which the pkgsinfo in git already hold.
- **No CI role can change the bucket's configuration** (lifecycle rules,
  policy, CORS). Only the prune can delete, and only under `pkgs/`.
- **No PR-triggered workflow gets a writing role.** The OIDC trust policy
  matches the `sub` claim on `ref:refs/heads/main` (or a GitHub
  environment). PR checks only read pkgsinfo from git.
- **The uploader can't delete,** so it can't destroy anything. The prune
  can't upload, so it can't plant anything.

The table uses S3 IAM terms. R2 gets the same split differently (section 1b).

### 1b. S3 or R2

Our current setup serves from R2, which has no egress fees. From the R2 documentation
(checked 2026-11-17: [S3 API compatibility](https://developers.cloudflare.com/r2/api/s3/api/),
[conditional operations](https://developers.cloudflare.com/r2/api/s3/conditional-operations/),
[consistency](https://developers.cloudflare.com/r2/reference/consistency/),
[temporary credentials](https://developers.cloudflare.com/r2/api/s3/temporary-credentials/),
[lifecycles](https://developers.cloudflare.com/r2/buckets/object-lifecycles/)):

| Need | S3 | R2 |
| --- | --- | --- |
| Create-only write (`If-None-Match: *`) | PutObject, CompleteMultipartUpload | **same**, evaluated atomically; concurrent writers to one key are serialized and all but one get 412 |
| Server-checked content on upload | `Content-MD5`; `x-amz-checksum-sha256` on PutObject and UploadPart | `Content-MD5` documented. `x-amz-checksum-sha256` undocumented, but **verified on PutObject**; 501 NotImplemented on UploadPart; only one checksum per request (tested, see "Experiment: real buckets"). **The library sends the SHA-256 on single PUTs, `Content-MD5` on parts** (section 2a) |
| ETag | MD5 of the object (single PUT, no SSE-KMS); MD5 of the part MD5s + `-<parts>` (multipart) | **same** ([upload objects](https://developers.cloudflare.com/r2/objects/upload-objects/)) |
| Full-object checksum on multipart | CRC64NVME | **CRC64NVME** (the only full-object type) |
| Undo window for deletes | object versioning (not used) | no versioning (PutBucketVersioning not implemented). Not needed: wrong deletes are an accepted risk (section 1) |
| Clean up abandoned multipart uploads | lifecycle `AbortIncompleteMultipartUpload` | **same**; buckets also have a default rule that expires multipart uploads 7 days after they start |
| Bucket policy | yes | **no** (PutBucketPolicy not implemented); access is by token only |
| Per-prefix, per-action permissions | IAM policies | **temporary credentials:** bound to one bucket, limited to prefixes/objects, and to S3 actions (e.g. `PutObject` without `DeleteObject`) with a TTL. Limiting to actions currently works only when the credential is signed locally (a JWT signed with the parent token's secret), not through the API |
| Short-lived CI credentials | GitHub OIDC → IAM role | **no OIDC.** A parent API token has to mint the temporary credentials |

**What changes on R2**

- **Per-job credentials.** Each job gets a temporary credential limited to
  its own actions and prefixes, with a short TTL. For example, the AutoPkg
  run gets:
  - `HeadObject`, `GetObject`, `ListObjectsV2` (every credential lists,
    section 1a)
  - `PutObject`, `CreateMultipartUpload`, `UploadPart`,
    `CompleteMultipartUpload`, `AbortMultipartUpload`
  - on `pkgs/` only
- **Where the parent token lives.** Two choices:
  - **A GitHub environment secret, limited to `main`.** Simple, but the
    parent token sits in the job that mints the credential.
  - **A small Cloudflare Worker as broker.** It checks the job's GitHub OIDC
    token (repository, `ref`, workflow) and returns a credential limited to
    that job. The parent token never leaves Cloudflare. This is the R2
    equivalent of OIDC → IAM role.
- **An unclear failure means "failed".** R2 warns that a 404 on HEAD doesn't
  prove that an earlier, interrupted write failed. The processor already
  handles this: any upload error fails the recipe, and the next run's
  create-only write gets a 412 if the earlier write did commit.

**Verdict.** R2 meets every requirement, with temporary credentials
instead of IAM. The only extra piece of our own is minting those
credentials (a GitHub secret, or a credential broker). S3 + CloudFront
needs no extra piece but has egress costs. Zentral supports both, and the
design is the same on either.

### 2. `S3Uploader` post-processor

**How AutoPkg runs a processor.** Every recipe step is a processor: a
subclass of `autopkglib.Processor` with `input_variables`,
`output_variables` and `main()`. All steps share one dictionary of variables
(the env), which holds:

- AutoPkg prefs (`MUNKI_REPO`, `CACHE_DIR`, …)
- recipe and `-k` inputs
- everything the earlier steps wrote

`autopkg run --post <processor>` adds a step after the recipe's last step,
so it runs after `MunkiImporter`. Such a step gets no `Arguments`, so its
settings come from prefs or `-k`.

**Inputs**

- From `MunkiImporter`:
  - `munki_repo_changed`
  - `pkg_repo_path`, the full local path of the copied installer
  - `pkginfo_repo_path`
  - `munki_info`, which includes `installer_item_location` and
    `installer_item_hash`
- From the repo's `munki-repo-workflow.toml`: the bucket URL, endpoint
  (R2) and multipart threshold

**Steps**

1. If `munki_repo_changed` is false, do nothing. If an earlier step set
   `stop_processing_recipe` (`StopProcessingIf`, `EndOfCheckPhase` in
   `--check` runs), AutoPkg never reaches this processor.
2. Hash the local file and compare the result with `installer_item_hash`.
3. Put it at `pkgs/<dir>/<sha256>/<basename>` with `If-None-Match: *`. Treat
   a 412 as success.
4. Rewrite `installer_item_location` in the pkginfo file. Do the same for
   `uninstaller_item_location` when it is present.
5. Delete the local installer, so `pkgs/` stays empty on the runner.
6. Write `s3_uploader_summary_result`, which appears in the run summary and
   in `--report-plist`.

Any failure raises `ProcessorError`, so the recipe fails visibly and no PR is
opened for it.

**Where it lives.** A shim in the library,
[`src/munki_repo_workflow/autopkg_recipes/SharedProcessors/S3Uploader.py`](../src/munki_repo_workflow/autopkg_recipes/SharedProcessors/S3Uploader.py),
next to a stub recipe, called as the shared processor
`com.zentral.autopkg.SharedProcessors/S3Uploader`. It runs
`munki-repo-workflow installer put`, the library's CLI in its own venv, which
does steps 2–5 with boto3. AutoPkg's bundled Python needs nothing extra.
Parent trust info covers the community recipes, not this processor: it's our
code, reviewed as such.

**Settings** (from prefs or `-k`):

- `MUNKI_REPO_WORKFLOW_CLI`: the command, default `munki-repo-workflow`
- `MUNKI_REPO_WORKFLOW_CONFIG`: optional path to `munki-repo-workflow.toml`;
  by default the CLI looks for it from `MUNKI_REPO` up

### 2a. Uploading large installers: single PUT vs multipart

Installers range from a few MB to roughly 1–2 GB (Office apps, Acrobat,
Parallels). The library (`store.S3Store`, boto3) uses both modes, split at
`multipart_threshold_mb` (default 256), with 64 MiB parts:

| | Single PUT (PutObject) | Multipart |
| --- | --- | --- |
| Size limit | 5 GiB | 5 TiB |
| Retry on failure | whole request (boto3's standard retries) | per part |
| Create-only write | `If-None-Match: *`; a 412 is "already there" | `If-None-Match: *` on CompleteMultipartUpload; on a 412 the upload is aborted |
| Integrity in transit | `x-amz-checksum-sha256`: the file's SHA-256, the hash in the key | `Content-MD5` of each part; the whole file hashed again locally, and must match the key's SHA-256 before the upload is completed |
| Integrity after the upload | HEAD returns the same SHA-256 checksum | ETag = MD5 of the part MD5s + `-<parts>` |
| Leftovers | none | a failed upload is aborted; a killed process leaves billed parts, so the bucket needs an `AbortIncompleteMultipartUpload` rule (R2 has one by default: 7 days) |

Why the SHA-256 checksum on a single PUT: the server then checks the
exact hash that is in the key and in `installer_item_hash`, not a hash we
computed alongside it. S3 documents it; R2 doesn't, but verifies it on
PutObject and returns it on HEAD, as tested on both. R2 takes one checksum
per request, so no `Content-MD5` goes with it. If R2 ever stopped honoring
the header, the HEAD after the upload would return no checksum and the
upload would fail, not pass unchecked.

Why `Content-MD5` on multipart: R2 answers 501 NotImplemented to
`x-amz-checksum-sha256` on UploadPart. And on S3, a SHA-256 on multipart is
per part only: no server checks a whole file's SHA-256 on multipart. Per
part, `Content-MD5` catches the same transfer errors, and the local
re-hash ties the parts to the key's SHA-256. On S3 with SSE-KMS a
multipart ETag isn't an MD5, so the check fails: use SSE-S3, or raise
`multipart_threshold_mb` (up to 5120) to upload everything as single PUTs.

boto3's own default checksums (CRC32, since 1.36) are turned off: we send
only what we compute. The file's SHA-256 is also stored as `sha256`
metadata. Both servers also add a full-object CRC64NVME to multipart
objects on their own; it's not used.

How the store uses them:

1. HEAD the key first. If it exists, check its size and `sha256` metadata
   (or, without metadata, a full-object SHA-256 checksum, or a single-part
   ETag) and stop.
2. If it doesn't exist, upload in the mode that fits the size.
3. HEAD again: the size, and the SHA-256 checksum (single PUT) or the ETag
   (multipart), must match what was computed locally. After a 412 (another
   writer stored the key first), check it as in 1.

**Resumable uploads across runs: not worth it.** boto3 already retries
failed requests within a run. Resuming after a crash would mean keeping the
`UploadId` and the uploaded parts between runs. A failed upload fails the recipe, and the next run
imports and uploads again from the start. On the Mac mini's line, a 2 GB
upload takes minutes. Reconsider only if uploads fail often in practice.

**Same version, different file.** On the next run, `MunkiImporter` looks for
a matching pkginfo in this order: hash, then the installed app's path and
version, then receipts, then file checksums and paths. A rebuilt installer
with the same version usually matches on version, so nothing is imported, as
in the current setup. If it is imported, its new hash gives it a new key.

### 3. Run and PR flow

1. Rebuild the AutoPkg cache from the download state in git, only for
   downloads missing from the cache (section 5).
2. `makecatalogs -s` from the pkgsinfo on `main`.
3. `autopkg run --post …/S3Uploader` for each override, up to
   `[autopkg] jobs` at the same time in the one working tree. New
   installers are in the bucket as soon as their recipe finishes. Each
   recipe's files are the ones its `--report-plist` names, not a diff of
   the working tree, which the other recipes change at the same time
   ("Experiment: parallel runs").
4. Then one recipe at a time: commit its pkgsinfo **and its download-state
   file**, and open one PR per app.
5. After a merge, the build job publishes the catalogs (section 4).

A rejected PR costs nothing. The next run starts from `main`, imports the
same file again, finds it already in the bucket (no upload), and opens a new
PR.

**A failed recipe leaves local changes behind.** If the upload fails,
`MunkiImporter` has already written a pkginfo pointing at the local, unhashed
path, and the installer is still in the local `pkgs/` folder. The run
wrapper must discard a failed recipe's changes (`git checkout` / `git clean`
of its pkginfo and of `pkgs/`) and never commit them. It does so once every
recipe is done: each imported recipe's files are on its branch by then, so
whatever is left in the working tree belongs to a failed recipe, or to a
run killed before its report named anything. If one slips through anyway,
the build's inventory check catches it (experiment case 6).

**AutoPkg's own output is kept, in the job log.** The job log shows one
status line per recipe, plus the last lines of AutoPkg's output when a pass
fails. In GitHub Actions, the full output of each pass follows, in a
collapsed group, with workflow commands stopped inside it: the output holds
text from the vendors' servers. It is not uploaded as an artifact: the
runner masks the secrets in the job log only, and a filter can't know every
secret that AutoPkg's output can hold. Outside GitHub Actions, `--log-dir`
keeps each pass's output and report (`<recipe>/check.log`, `check.plist`,
`full.log`, `full.plist`), unmasked.

**A cancelled job stops AutoPkg.** Each AutoPkg run is its own process
group, so that a timeout kills it with everything it started (curl,
makepkginfo, the uploader). A signal sent to the CLI's group therefore
doesn't reach them. On SIGINT or SIGTERM, the CLI stops every AutoPkg run
(SIGTERM, then SIGKILL after 3 s) and exits with 128 plus the signal
number. The interrupted recipes keep their pending marker, so the next run
starts them over. The workflow `exec`s the CLI: a cancelled job signals the
step's shell, which doesn't pass the signal on to its child. Without the
handler, a SIGTERM to the CLI left the uploader running (tested).

Installers from unmerged PRs are in the bucket, but no catalog references
them, so Zentral never serves them to clients.

### 4. Catalog build and prune

**Build** (on push to `main`):

1. `makecatalogs -s`.
2. List `pkgs/` in the bucket once. Fail if any `installer_item_location` is
   missing, or if an object's size doesn't match `installer_item_size`.
   Nothing is downloaded.
3. Upload `catalogs/` and `icons/` (including `_icon_hashes.plist`).

**Prune** (weekly, dry-run report first):

- *Referenced* = every `installer_item_location` /
  `uninstaller_item_location` in the pkgsinfo on `main` **and on every open
  PR branch**. Read them with `git ls-tree` / `git show` per ref, with no
  checkout. A pkginfo that is in no catalog but still exists counts as
  referenced.
- Delete objects under `pkgs/` that are unreferenced **and** older than a
  grace period (about 7 days, by `LastModified`). The grace period covers
  runs still in progress, before their PR exists.
- Refuse to run if the referenced set is suspiciously small (failed fetch,
  empty pkgsinfo).
- If a pruned object turns out to be needed (a closed PR reopened weeks
  later), the build's inventory check fails. Re-run the recipe or re-import
  the file (section 1, accepted risk).

Retiring an item means deleting its pkginfo (by hand or with the lifecycle
job); the prune then removes the installer. `repoclean` is not used.

### 5. Runners and the AutoPkg cache

**Primary: a self-hosted Mac mini.** Persistent state is kept outside the
job workspace, because `actions/checkout` cleans with `git clean -ffdx`,
which deletes ignored files:

- the **AutoPkg cache**, so vendors answer 304 for unchanged downloads
- the recipe repos (`repo-update`, not `repo-add`)
- the manual-download intake folder
- extras such as a browser driver for scraper recipes (Canon)

Rules:

- Munki and AutoPkg installed once, at pinned versions. The Mac mini is
  itself managed by Munki/Zentral.
- One GitHub `concurrency` group for every job that writes to the bucket or
  the cache.
- Private repo only. Non-admin runner user. OIDC or GitHub App tokens rather
  than long-lived keys.
- Disposable: a setup script plus the cache rebuild below gets a new Mac to
  the same state.

**Fallback: GitHub-hosted macOS runners.** These start with an empty cache.
The fix is the one hack in this design: the wrapper rebuilds the cache from
a download state it keeps in git.

**Download state: our format, in git, add-only.** One small file per
successful download, never edited. Its path contains the recipe identifier
and a sortable timestamp:

```
autopkg/download-state/local.munki.Shottr/20261117T151700Z-8f41226e6c81.json
```

```json
{
  "schema": "com.zentral.autopkg.download/v1",
  "recorded_at": "2026-11-17T15:17:00Z",
  "file_name": "Shottr.dmg",
  "file_size": 2586936,
  "sha256": "8f41226e6c813ab7e1c30eeb50f60449c0b0886171d05e496ab0739d8d9feeb5",
  "etag": "\"277938-65fe459f9f6c0\"",
  "last_modified": "Tue, 10 Nov 2026 04:17:07 GMT"
}
```

- **Only what we need and like.** No download URL: for GitHub releases
  that's a signed URL that expires within the hour, changes on every
  download, and would look like a token to secret scanning. No AutoPkg
  internals.
- **`schema` names the format:** `com.zentral.autopkg.download/v1`. The
  wrapper ignores entries with a schema it doesn't know. A future v2 can be
  added next to v1 entries (add-only) and read by newer wrappers, with no
  migration step.
- **Add-only, so any set of PRs merges in any order.** Each PR adds its own
  file and never edits or deletes one, so there are no git conflicts. This
  includes two open PRs for the same app (last week's version still waiting
  while this week's arrives), and two PRs for the same download (a
  re-proposed PR). The timestamp in the name keeps those apart even when the
  bytes are identical. It's the same pattern as pkgsinfo: one new file per
  version.
- **The newest entry wins.** On restore, for each recipe and `file_name`,
  the wrapper uses the entry with the latest `recorded_at`, whatever order
  the PRs were merged in. If that isn't what the vendor serves today, AutoPkg
  downloads it again and reports a change, which is harmless.
- **`sha256` of the download,** computed by the wrapper from the real file
  after the full pass (AutoPkg's `COMPUTE_HASHES` stays off, see below). It
  goes in the file name prefix and lets us:
  - tell a real change from a CDN that only rotates its ETag (same SHA-256)
  - see in the PR exactly which bytes were downloaded
  - match the download to the installer: when a recipe imports the download
    as is (most `.dmg`/`.pkg` recipes), `sha256` equals the pkginfo's
    `installer_item_hash` and the bucket key
- **Clean-up on `main`:** the lifecycle job's PR deletes every entry except
  the newest per recipe and `file_name`, plus entries of removed recipes.
  The deletions are only in that one PR, so they never conflict with the
  app PRs.
- **AutoPkg's `.info.json` is never stored.** The wrapper writes it from our
  file when restoring, and reads it back when saving. That conversion is the
  only code that knows AutoPkg's format. An AutoPkg upgrade that changes the
  format touches one function, and until then the wrapper skips the restore
  for unknown AutoPkg versions.

Steps:

1. **Restore:** for each recipe and `file_name`, take the newest entry. If
   that file is missing from the cache:
   - create the download as an APFS **sparse file** of `file_size` bytes
     (`truncate -s`): full logical size, zero allocated blocks. The size
     check uses this file's size, so the metadata doesn't need to repeat it.
   - write only the two headers AutoPkg compares, ETag and Last-Modified,
     twice: as a minimal `.info.json` (`{"http_headers": {…}}`, read by
     AutoPkg 3.x) and as the `com.github.autopkg.etag` /
     `com.github.autopkg.last-modified` xattrs (read by 2.9, and by 3.0 as
     a fallback when `.info.json` is missing). The same restore then works
     on either version (experiment R1–R5).

   Never replace a real file. On the Mac mini this step does nothing.
2. **Check pass:** `autopkg run --check -k DOWNLOAD_MISSING_FILE=false`.
   Because the placeholder exists, AutoPkg sends `If-None-Match` /
   `If-Modified-Since`. An unchanged download gets a 304 and no bytes. The
   size matches, so the Content-Length comparison passes too.
3. **Full pass** only for recipes whose download changed; their placeholder
   has been replaced by the real file. **Guard:** refuse a full pass on any
   download with 0 allocated blocks (`st_blocks == 0`). After a 304, the
   later steps would read zeros.
4. **Save:** after a recipe's full pass succeeded, read ETag and
   Last-Modified (from the xattrs, which 2.9 and 3.0 both write on each new
   file, else from `.info.json`; 3.0 rewrites that one too, but 2.9 leaves the
   placeholder's, with the previous version's headers), hash
   the downloaded file, and add a new state file **in the app's PR**,
   next to the pkginfo. Saving after the check pass would make a failed import look
   "unchanged" next week, the one ordering mistake that silently loses
   updates. Tying the state to the PR rules it out: if the PR isn't merged,
   `main` keeps the old state. The next ephemeral run then sees the download
   as changed, and the re-import finds the installer already in the bucket.

**The cache must never be ahead of git.** The same mistake exists on the
cache side, and the wrapper prototype ran into it (experiment, case S6/S7).
If the full pass fails after the check pass has fetched a new download,
AutoPkg's cache already holds that download with its new ETag. The next
check pass answers 304, calls it "unchanged", and the update is never
imported, silently. So:

- **On failure,** the wrapper discards the recipe's changes **and deletes
  the recipe's downloads** from the cache. The next run downloads again and
  retries.
- **Against a crash or a killed job,** the wrapper writes a marker in the
  recipe's cache folder before the full pass, and removes it only once the
  import is committed. A run that finds a leftover marker first deletes the
  recipe's downloads.

This only bites a persistent cache (the Mac mini). A fresh runner always
starts from git.

**One difference between runners remains.** When an app's PR is closed
without merging, the Mac mini doesn't propose that version again: its cache
already has the download. An ephemeral runner does propose it again, because
`main` has the old state. A closed PR usually means "not this version", so
the Mac mini's behaviour is the useful one. To get the version proposed
again on the Mac mini, delete the recipe's downloads with `autopkg
clear-cache` or `rm`.

Guard rails:

- **The wrapper depends on very little of AutoPkg:** two header values, in
  two places it can check (the `http_headers` key of `.info.json`, and the
  two xattrs). If neither is found when saving, it saves nothing, and the
  worst case is downloading that file again next time.
- **Metadata is what makes it work.** A sparse file with no metadata
  (experiment R4) gets no conditional request, so the full file is
  downloaded every time. It's still reported as unchanged, because the size
  matches, and the placeholder stays sparse.
- **A download that changed without an import** (a same-version rebuild, a
  CDN that rotates ETags) has no PR to carry its state. Leave the old state:
  an ephemeral runner downloads that file again next time.
- Keep `COMPUTE_HASHES` off (the default). On a cache hit, AutoPkg 3.0
  hashes the cached file when it exists, so on a placeholder it would hash
  zeros. The wrapper hashes the real file itself, after the full pass.
- **Versioned filenames** (GitHub releases, Sparkle): a new version has a new
  filename, so it has no placeholder. AutoPkg downloads it and reports a
  change, which is correct.
- Vendors without ETag/Last-Modified get a full GET every time, correctly
  reported as unchanged.
- **Upstream PR to remove the hack:** have `URLDownloader` send the
  conditional headers whenever `.info.json` exists and
  `DOWNLOAD_MISSING_FILE` is false. Today `produce_etag_headers` requires the
  file to exist (case D below). With that change, step 1 no longer needs
  the sparse file.

The same two-pass wrapper runs everywhere. On the Mac mini, steps 1–2 are a
no-op.

**Prior art.** [cloud-autopkg-runner](https://github.com/MScottBlake/cloud-autopkg-runner),
by Scott Blake, solved this before us: a `--check` pass, then a full run only
for recipes with a new download, and each earlier download recreated as a
sparse file with AutoPkg's ETag and Last-Modified xattrs, so that AutoPkg gets
a 304 instead of the installer. It keeps that metadata in a pluggable cache
(JSON, SQLite, S3, GCS, Azure Blob) and runs recipes concurrently. Our
difference is where the state lives: in git, added through the app's PR, so it
never gets ahead of what is merged.

### 6. Jobs

| Job | Runner | What it does |
| --- | --- | --- |
| AutoPkg run (weekly + dispatch) | Mac mini | rebuild missing cache entries from the download state → `makecatalogs -s` → check pass → full pass on changed recipes with `--post S3Uploader` → one PR per app (pkginfo + download state) |
| Manual import (dispatch) | Mac mini | intake file → our own recipe with `--pkg`, signature pinned to the vendor team ID, `--post S3Uploader` → same PR flow |
| Internal items | any | nopkg items rendered from scripts in git; munkipkg builds uploaded with the same uploader |
| Build (push to `main`) | any | `makecatalogs -s` → inventory check against the bucket listing → upload catalogs and icons |
| Lifecycle (weekly) | any | the lifecycle script: promotion and pruning of pkgsinfo; deletes download-state entries except the newest per recipe and file |
| Prune (weekly) | any | unreferenced objects (`main` + open PRs) older than the grace period; `autopkg clear-cache` of stale downloads on the Mac mini |

## Experiment: sparse placeholders

2026-11-17, on a train connection. AutoPkg **3.0.0 run from source**
(Python 3.12 venv; the release bundles 3.11.9), with the fixture overrides, a
scratch cache and a scratch Munki repo. A curl wrapper (`CURL_PATH`) logged
the HTTP status, bytes transferred, and whether a conditional request was
sent. Harness: [experiments/autopkg-sparse-cache](../experiments/autopkg-sparse-cache/).

Recipes:

- `dockutil.munki`: GitHub release, 0.98 MB
- `AppCleaner.munki`: Sparkle feed → GitHub release asset, 4.1 MB
- `Shottr.munki`: vendor web server shottr.cc, 2.6 MB

All runs `--check` unless noted.

| Case | Setup | dockutil | AppCleaner | Shottr |
| --- | --- | --- | --- | --- |
| A cold | empty cache | 200, 980 423 B, changed | 200, 4 148 798 B, changed | 200, 2 586 936 B, changed |
| B warm | real file + sidecar | **304, 0 B**, unchanged | **304, 0 B** | **304, 0 B** |
| C sparse | sparse file + sidecar | **304, 0 B**, unchanged, file stays sparse | **304, 0 B**, stays sparse | **304, 0 B**, stays sparse |
| D sidecar only | no file, `DOWNLOAD_MISSING_FILE=false` | 200, 980 423 B (no conditional header sent), unchanged, file not kept | 200, 4 148 798 B, same | 200, 2 586 936 B, same |
| E vendor update | sparse file, stale ETag/Last-Modified in sidecar | conditional sent → 200, full download, **changed**, real file replaces placeholder | same | same |
| F full run | sparse file, no `--check` | 304, then **CodeSignatureVerifier fails**, nothing imported | 304, then **Unarchiver fails** | not run (no signature check in chain) |

Conclusions:

- **A sparse placeholder plus its sidecar behaves exactly like a warm cache**
  (C = B): no installer bytes and a correct "unchanged", on GitHub's CDN and
  on a plain vendor server. Shottr's version page (about 11.5 KB) is still
  fetched every run, as it would be with a real cache.
- **A sidecar alone is correct but saves nothing** (D). AutoPkg 3.0 only
  sends the conditional headers when the file exists. That's the upstream PR
  above.
- **Changes are detected** (E), and the real download replaces the
  placeholder.
- **A full run on a placeholder fails loudly** where the chain verifies or
  unpacks (F). Recipes without either (Shottr, jq) would carry zeros into
  `MunkiImporter`, hence the zero-blocks guard before the full pass.
- Trust info written by AutoPkg 2.9 verified fine under 3.0.

## Experiment: S3Uploader

2026-11-17. The prototype processor, run end to end with no downloads:

- packages built with `pkgbuild`
- imported by a local test recipe with `autopkg run --pkg … --post …/S3Uploader`
- `makecatalogs -s` before each run

Run with AutoPkg 2.9.0 against a local folder as the "bucket", and with
AutoPkg 3.0.0 against a local S3 server ([moto](https://github.com/getmoto/moto)
5.2.5) through aws CLI 2.36. Harness:
[experiments/s3-uploader](../experiments/s3-uploader/). Both runs gave the
same results:

| Case | Imported | Uploader | Result |
| --- | --- | --- | --- |
| 1 new version, 6 KB (single PUT) | yes | stored | key `apps/S3UploaderTest/<sha256>/S3UploaderTest-1.0.pkg`, pkginfo rewritten, local `pkgs/` empty |
| 2 same file again | no (hash match in catalogs) | not reached | nothing changes |
| 3 new version, 20 MB (multipart) | yes | stored | multipart seen in the server log, CRC64NVME checksum and `sha256` metadata on the object |
| 4 re-import after a rejected PR (pkginfo deleted) | yes | **already present** | no upload; the pkginfo points at the same key again |
| 5 same version, rebuilt (different bytes) | no (receipt version match) | not reached | as in the current setup |
| 6 bucket unavailable | yes | **error** | recipe fails (exit 70); pkginfo left with the local path, installer left in local `pkgs/`; the inventory check reports it missing |

Every stored object, downloaded again, hashed to the SHA-256 in its key.

Rerun on 2026-12-19 with the library instead of the prototype (the
`S3Uploader` shim calling `munki-repo-workflow installer put`, boto3), on
AutoPkg 2.9.0, against a folder and a local moto server: the same results
for all six cases.

Gotchas found:

- `aws s3 cp --no-overwrite` on an existing key re-uploads all parts before
  aborting, and exits 0 silently. Hence the HEAD before and after.
- moto accepts a wrong `--checksum-sha256`, so S3's checksum check has to be
  tested against real S3 or R2.
- With **no** pkginfo left, Munki 7's `makecatalogs -s` keeps the old
  `catalogs/all`. This only matters in an empty test repo.

## Experiment: real buckets

2026-12-19. The library's store (`S3Store`, boto3 1.45, the settings in
section 2a) against the production R2 bucket and an AWS S3 bucket
(eu-central-1, SSE-S3, no versioning), both with full-access credentials.
Everything under a throwaway prefix outside the Munki repo
(`munki-repo-workflow-test/<run id>/`), deleted at the end; both prefixes
checked empty afterwards. Parts of 5 MiB, to get a multipart upload from a
12 MiB file. Harness:
[experiments/real-bucket](../experiments/real-bucket/run_cases.py).

| Case | R2 | S3 |
| --- | --- | --- |
| Single PUT through the store (SHA-256 checksum, `If-None-Match: *`) | stored; HEAD returns the file's SHA-256 | same, type FULL_OBJECT |
| The same, with a SHA-256 that isn't the file's | 400 BadDigest, nothing stored | same |
| Same key again | HEAD finds it: already present, no upload | same |
| PutObject `If-None-Match: *` on an existing key | 412 PreconditionFailed | same |
| PutObject with a wrong `Content-MD5` | 400 BadDigest | same |
| PutObject with a wrong `x-amz-checksum-sha256` | 400 BadDigest: **verified, though undocumented** | 400 BadDigest |
| PutObject with `Content-MD5` **and** `x-amz-checksum-sha256` | 400 InvalidRequest: one non-default checksum per request | accepted |
| PutObject with boto3's default CRC32 | accepted, bytes intact | same |
| Multipart through the store, 3 parts, `Content-MD5` on each | stored; ETag = MD5 of the part MD5s + `-3`, as computed; downloaded SHA-256 matches; the server adds a CRC64NVME | same |
| UploadPart with `x-amz-checksum-sha256` (not used by the store) | **501 NotImplemented** | wrong value: 400 BadDigest |
| UploadPart with a wrong `Content-MD5` | 400 BadDigest | same |
| CompleteMultipartUpload `If-None-Match: *` on an existing key | 412; the abort afterwards works; the object is unchanged | same |
| HEAD on a key never written | HTTP 404 | HTTP 404 |
| 4 writers race for one key (all skip the HEAD) | 1 stored, 3 got 412 and found the same content | same |
| Existing key, different content | refused with an error naming the key | same |
| `munki-repo-workflow installer put` with a config file | stored; pkginfo rewritten; local copy deleted | same |

What this changed in the store: single PUTs now send the SHA-256 checksum
instead of `Content-MD5`. Sending both fails on R2, and SHA-256 on parts
fails on R2, so multipart keeps `Content-MD5`.

### Restoring from our own download state

Same harness (`restore_cases.py`), `dockutil.munki` (GitHub release asset,
980 423 B). After one real download, the script records the wrapper's state
entry (file name, size, SHA-256, ETag, Last-Modified). It then wipes the
recipe's cache, restores it from that entry in five ways, and runs
`--check`:

| Case | Restored | AutoPkg | Result |
| --- | --- | --- | --- |
| R1 | sparse file + `.info.json` as the wrapper first planned it (file name, size, headers; **no `download_url`**) | 3.0 | conditional sent, **304, 0 B**, unchanged |
| R2 | sparse file + minimal `.info.json`: only `http_headers` {ETag, Last-Modified} | 3.0 | **304, 0 B**, unchanged |
| R3 | sparse file + `com.github.autopkg.*` xattrs only, no `.info.json` | 3.0 | **304, 0 B**, unchanged (pre-3.0 fallback) |
| R4 | sparse file, no metadata (control) | 3.0 | no conditional header, **200, 980 423 B**, still "unchanged" (size match); placeholder stays sparse |
| R5 | sparse file + xattrs only | 2.9 | **304, 0 B**, unchanged |

Conclusions:

- `download_url`, `file_name` and `file_size` in `.info.json` are not
  needed. Two headers plus a sparse file of the right size are enough.
- Writing both the minimal `.info.json` and the xattrs gives one restore
  that works on AutoPkg 2.9 and 3.0.
- Without metadata (R4) there is no saving, only correctness. The metadata
  is the part that matters.

## Experiment: two-pass wrapper

2026-11-17, with a prototype wrapper, since ported to the library as
`munki-repo-workflow autopkg run`
([`autopkg.py`](../src/munki_repo_workflow/autopkg.py)). For each recipe, it:

1. restores missing downloads from the newest download-state entry
2. runs the check pass
3. for changed recipes only, runs the full pass with `--post S3Uploader`
4. on import, adds a state entry and commits pkginfo + state on
   `autopkg/<Name>-<version>`
5. on failure, discards the changes and deletes the recipe's downloads

Harness: [experiments/autopkg-wrapper](../experiments/autopkg-wrapper/).
Setup: a throwaway git repo, AutoPkg 3.0.0, the real `dockutil.munki`
(GitHub release) and `Shottr.munki` (vendor server) overrides, and a local
folder as the bucket.

| Case | Setup | Result | Installer bytes downloaded |
| --- | --- | --- | --- |
| S1 cold runner | no cache, no state | both imported and uploaded; branches `autopkg/dockutil-3.1.3`, `autopkg/Shottr-1.10.0` with pkginfo + state; worktree clean, local `pkgs/` empty | 3 567 359 (each file once: the full pass gets a 304) |
| S2 merge | both branches merged into `main`, in reverse order | no conflicts | – |
| S3 Mac mini | real cache kept | both unchanged (304); no full pass, no branch | 0 |
| S4 ephemeral | cache deleted, rebuilt from git | both restored as placeholders, unchanged (304) | 0 |
| S5 stale state | newer state entry with a wrong ETag on `main` | download changed, full pass, MunkiImporter finds it already in the repo: nothing imported, nothing committed, state left as is | 980 423 |
| S6 upload fails | Shottr pkginfo and state removed from `main`, bucket unreachable | imported, then S3Uploader fails: changes discarded, downloads deleted, worktree clean, no branch | 2 586 936 |
| S7 re-run | normal bucket | download seen as new again, imported, installer **already present** in the bucket, branch created | 2 586 936 |
| S8 interrupted run | real cache + leftover marker | downloads deleted first, then imported again, branch rebuilt | 2 586 936 |

**Before the fix**, S7 reported Shottr as "unchanged" and imported nothing:
the cache-ahead-of-git problem described in section 5.

In S1, dockutil's full pass re-checked the GitHub release with a 304: each
changed file is downloaded exactly once. Shottr's version page (about 11 KB)
is fetched on every pass, as with any cache.

**Rerun on AutoPkg 2.9.0** (the installed release), 2026-12-19, with the
library's `S3Uploader` shim and CLI: the same result in all eight cases,
and the same downloads. The only difference in bytes is Shottr's DMG, now
2 587 276 B (the vendor republished 1.10.0b). On 2.9:

- the cache is restored from the `com.github.autopkg.*` xattrs alone; 2.9
  doesn't read the `.info.json` sidecar. S4 still gets a 304 and downloads
  nothing.
- `-k DOWNLOAD_MISSING_FILE=false` on the check pass is ignored, with no
  visible effect: in every changed case (S5–S8) the check pass downloads
  the file once and the full pass gets a 304, as on 3.0.

**Rerun with the library's `autopkg run`** (AutoPkg 2.9.0), 2026-12-19, the
prototype removed: the same status in all eight cases, the same downloads
(S1 3 567 699 B, S3/S4 0, S5 980 423, S6–S8 2 587 276 each), a clean
working tree and an empty local `pkgs/` after each run.

## Experiment: parallel runs

2026-12-21, AutoPkg 2.9.0. Can full passes run at the same time in one
Munki repo, if each recipe's files come from its `--report-plist` instead of
from `git status` around it? Harness:
[experiments/parallel-runs](../experiments/parallel-runs/), with the tests'
vendor server, installers and fixture recipes: 8 overrides (6 flat
packages, an app in a disk image, and the same with `extract_icon`).

| Case | Result |
| --- | --- |
| one after the other | 9 new files (8 pkginfo, 1 icon), each named by its run's report |
| 8 at once, uploads slowed by 2 s, 8 rounds | the same every round; no file named by two reports; each pkginfo at its hash key, in the bucket |
| 8 at once, with failures | bad download: MunkiImporter writes nothing. Upload fails: the report still names the pkginfo and installer. Run killed after MunkiImporter: AutoPkg writes an empty report at the start and the full one at the end, so its 2 files are named by no report |

MunkiImporter only creates files, and S3Uploader rewrites only the pkginfo
MunkiImporter just created: no existing file changed in any case. So
`autopkg run` runs the passes of `[autopkg] jobs` recipes at a time, then
opens the PRs one by one, then discards what is left (section 3).

Two more things the library's tests found with several runs at once:

- AutoPkg 2.9 creates `CACHE_DIR` with `os.makedirs` and no `exist_ok`. On
  a fresh runner, runs that start together race for it and the losers fail
  with `FileExistsError`. The runner creates it before starting AutoPkg.
- Every run writes `autopkg_results.plist` in `CACHE_DIR`; with several at
  once, the last one wins. Nothing reads it: the runner reads each run's
  own `--report-plist`.

Not covered: two recipes importing the same `name` and version at once.
MunkiImporter picks a free pkginfo name (`__1`, …) by checking the disk,
then writes, so they could race. The runner fails both if their reports
name the same pkginfo; one recipe per app avoids it.

## AutoPkg 3.0 adoption

**Not planned.** Customer repos stay on AutoPkg 2.9, and the pipeline is
tested on 2.9.0 (`S3Uploader`, the two-pass wrapper, the cache restore).
This section is the checklist for a repo that moves to 3.0 later.

[AutoPkg 3.0.0](https://github.com/autopkg/autopkg/releases/tag/v3.0.0)
(2026-09-29) changes that matter here:

- `URLDownloader` metadata in a `.info.json` sidecar, and
  `DOWNLOAD_MISSING_FILE`
- stricter CodeSignatureVerifier: `requirement` (apps) /
  `expected_authority_names` (pkgs) are mandatory
- pkg build scripts in trust info (a warning in 3.0, an error in 3.1)
- recipe map (`generate-recipe-map`), `clear-cache`, `--pkg` copied into
  the cache, `audit --json --fail-on`

What to check in each customer repo before switching:

- **Recipes whose chain has no signature check:** the zero-blocks guard
  (section 5) is their only protection against a placeholder.
- **Overrides of recipes with pkg build scripts:** run `update-trust-info`
  with 3.0 before 3.1 turns the warning into an error.
- **Processors that touch the repo:** the pipeline assumes no processor
  needs the installers already in `pkgs/`. `MunkiImporter`,
  `MunkiPkginfoMerger` and `MunkiInstallsItemsCreator` don't;
  `MunkiCatalogBuilder` (deprecated) would need checking.
- **CI:** pin the AutoPkg version; run `autopkg generate-recipe-map` after
  `repo-add`.

## Open questions / next steps

1. **S3 or R2** (section 1b). Checksums, ETags, create-only writes and
   404s are settled on both (see "Experiment: real buckets"). Still to test:
   - If per-job R2 credentials are built, rerun the harness with one, to confirm that a credential with `ListObjectsV2` on its
     prefix gets 404 on a missing key, as S3 documents for `ListBucket`.
   - A prototype of the credential broker (Cloudflare Worker that checks
     GitHub OIDC tokens).
2. **Munki client cache:** two keys with the same basename (a same-version
   rebuild that does get imported). Confirm the client re-downloads when the
   cached file's hash doesn't match `installer_item_hash`.
3. **Upstream PR:** conditional headers from `.info.json` when the file is
   absent.
4. **Mac mini:** where it runs (office, colo), who maintains it, monitoring
   (runner offline, disk space).

## Links

- [AutoPkg 3.0.0 release notes](https://github.com/autopkg/autopkg/releases/tag/v3.0.0)
- [AutoPkg URLDownloader source (v3.0.0)](https://github.com/autopkg/autopkg/blob/v3.0.0/Code/autopkglib/URLDownloader.py)
- [AutoPkg MunkiImporter source (v3.0.0)](https://github.com/autopkg/autopkg/blob/v3.0.0/Code/autopkglib/MunkiImporter.py)
- [AutoPkg processors](https://github.com/autopkg/autopkg/wiki/Processors)
- [AutoPkg recipe parent trust info](https://github.com/autopkg/autopkg/wiki/AutoPkg-and-recipe-parent-trust-info)
- [fuzzylogiq/munki-s3-sync](https://github.com/fuzzylogiq/munki-s3-sync)
- [clburlison/Munki-s3Repo-Plugin](https://github.com/clburlison/Munki-s3Repo-Plugin)
- [Munki repo plugins](https://github.com/munki/munki/wiki/Repo-Plugins)
- [rclone nfsmount](https://rclone.org/commands/rclone_nfsmount/)
- [AutoPkgWeb recipe search](https://autopkgweb.com/)
- [Amazon S3 conditional writes](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html)
