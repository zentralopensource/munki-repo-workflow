"""AutoPkg: setup, the two-pass run, seed-state and trust info.

The customer repo's layout, relative to munki-repo-workflow.toml:

    autopkg/RecipeOverrides/   overrides, run by name (Firefox.munki)
    autopkg/recipes/           the customer's own recipes (optional)
    autopkg/repos.txt          recipe repos, one per line (# comments)
    autopkg/download-state/    com.zentral.autopkg.download/v1 entries

`run`, for each recipe (docs/design.md, sections 3 and 5):

1. Restore missing downloads from the download state (sparse placeholders).
2. Check pass: `autopkg run --check`. Unchanged downloads stop here.
3. Full pass, only for changed recipes, with `--post S3Uploader`.
   Placeholders are removed first: the full pass must never read zeros.
4. On import: save the download state, commit the pkginfo, icon and state
   changes on a branch autopkg/<Name>-<version> made from main, push it,
   open (or update) its PR, and close the PR of an older version of the
   same recipe.
   On failure: discard the recipe's changes and forget its downloads.

Invariant: the AutoPkg cache never remembers a download whose full pass
didn't finish, or the next check pass would call it "unchanged" and the
update would be lost. A marker written before each full pass covers a run
that is killed mid-way.
"""

import datetime
import glob
import json
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field

from . import autopkg_recipes_dir, notify
from . import catalogs as cat
from . import downloadstate as ds
from .github import propose

POST = "com.zentral.autopkg.SharedProcessors/S3Uploader"
PENDING_MARKER = ".com.zentral.autopkg.full-pass-pending"
DEFAULT_CACHE_DIR = "~/Library/AutoPkg/Cache"
DEFAULT_REPO_DIR = "~/Library/AutoPkg/RecipeRepos"
RECIPE_EXTENSIONS = (".recipe", ".recipe.plist", ".recipe.yaml")


class AutoPkgError(Exception):
    pass


def default_prefs_path():
    if os.environ.get("RUNNER_TEMP"):
        return os.path.join(os.environ["RUNNER_TEMP"], "munki-repo-workflow-autopkg.plist")
    return os.path.expanduser("~/Library/AutoPkg/munki-repo-workflow-prefs.plist")


@dataclass
class Layout:
    root: str

    @property
    def overrides_dir(self):
        return os.path.join(self.root, "autopkg", "RecipeOverrides")

    @property
    def recipes_dir(self):
        return os.path.join(self.root, "autopkg", "recipes")

    @property
    def repos_file(self):
        return os.path.join(self.root, "autopkg", "repos.txt")

    @property
    def state_dir(self):
        return os.path.join(self.root, "autopkg", "download-state")


def read_repos(path):
    if not os.path.exists(path):
        return []
    repos = []
    with open(path) as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if line:
                repos.append(line)
    return repos


def overrides(layout):
    """{name: path}, e.g. {"Firefox.munki": ".../Firefox.munki.recipe"}."""
    found = {}
    if not os.path.isdir(layout.overrides_dir):
        return found
    for name in sorted(os.listdir(layout.overrides_dir)):
        for ext in RECIPE_EXTENSIONS:
            if name.endswith(ext) and not name.startswith("."):
                found[name[: -len(ext)]] = os.path.join(layout.overrides_dir, name)
    return found


def recipe_identifier(path):
    if path.endswith(".yaml"):
        with open(path) as f:
            for line in f:
                m = re.match(r"^Identifier:\s*['\"]?([^'\"\s#]+)", line)
                if m:
                    return m.group(1)
        raise AutoPkgError(f"{path}: no Identifier")
    with open(path, "rb") as f:
        data = plistlib.load(f)
    if not data.get("Identifier"):
        raise AutoPkgError(f"{path}: no Identifier")
    return data["Identifier"]


def branch_slug(text):
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-.") or "item"


# --- setup -------------------------------------------------------------------

def setup(config, prefs_path, autopkg_cmd, cache_dir=None, repo_dir=None, log=print):
    """Write the AutoPkg prefs and add or update the recipe repos.

    Keys we don't own (RECIPE_REPOS, …) are kept, so a persistent runner
    keeps its recipe repos between runs.
    """
    layout = Layout(config.root)
    prefs = {}
    if os.path.exists(prefs_path):
        with open(prefs_path, "rb") as f:
            prefs = plistlib.load(f)
    search = [d for d in (layout.recipes_dir,) if os.path.isdir(d)] + [autopkg_recipes_dir()]
    search += [p for p in (prefs.get("RECIPE_REPOS") or {}) if p not in search]
    prefs.update({
        "MUNKI_REPO": config.munki_repo_path,
        "RECIPE_OVERRIDE_DIRS": [layout.overrides_dir],
        "RECIPE_SEARCH_DIRS": search,
        "RECIPE_REPO_DIR": os.path.expanduser(repo_dir or prefs.get("RECIPE_REPO_DIR") or DEFAULT_REPO_DIR),
        "CACHE_DIR": os.path.expanduser(cache_dir or prefs.get("CACHE_DIR") or DEFAULT_CACHE_DIR),
        "FAIL_RECIPES_WITHOUT_TRUST_INFO": True,
        "MUNKI_REPO_WORKFLOW_CLI": shlex.join([sys.executable, "-m", "munki_repo_workflow"]),
        "MUNKI_REPO_WORKFLOW_CONFIG": os.path.abspath(config.path),
    })
    if os.environ.get("AUTOPKG_GITHUB_TOKEN"):  # AutoPkg's own GitHub API calls (rate limits)
        prefs["GITHUB_TOKEN"] = os.environ["AUTOPKG_GITHUB_TOKEN"]
    os.makedirs(os.path.dirname(os.path.abspath(prefs_path)), exist_ok=True)
    fd = os.open(prefs_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        plistlib.dump(prefs, f)
    log(f"AutoPkg prefs: {prefs_path}")
    repos = read_repos(layout.repos_file)
    if repos:
        p = subprocess.run([*autopkg_cmd, "repo-add", *repos, "--prefs", prefs_path], capture_output=True,
                           text=True)
        if p.returncode != 0:
            raise AutoPkgError(f"autopkg repo-add failed: {(p.stderr or p.stdout).strip()[-2000:]}")
        log(f"recipe repos: {len(repos)} added or updated")
    return prefs


# --- running AutoPkg -----------------------------------------------------------

@dataclass
class RunReport:
    rc: int
    failures: list
    downloads: list
    imported: list
    uploaded: list
    output: str = ""


def last_line(text):
    lines = [line for line in (text or "").strip().splitlines() if line.strip()]
    return lines[-1].strip() if lines else ""


def failure_summary(message, limit=600):
    """One line from an AutoPkg failure message. Its first line names the
    recipe and the processor ("Error in local.munki.X: Processor:
    MunkiImporter: Error: …"); a tool's own output can follow, with the
    cause usually last."""
    lines = [line.strip() for line in (message or "").splitlines() if line.strip()]
    if not lines:
        return ""
    summary = lines[0] if len(lines) == 1 else f"{lines[0]} … {lines[-1]}"
    return summary if len(summary) <= limit else summary[: limit - 1] + "…"


class AutoPkg:
    def __init__(self, cmd, prefs_path, keys=()):
        self.cmd = list(cmd)
        self.prefs_path = prefs_path
        self.keys = list(keys)
        with open(prefs_path, "rb") as f:
            self.prefs = plistlib.load(f)
        self.cache_dir = os.path.expanduser(self.prefs.get("CACHE_DIR") or DEFAULT_CACHE_DIR)

    def command(self, *args):
        p = subprocess.run([*self.cmd, *args, "--prefs", self.prefs_path], capture_output=True, text=True)
        return p.returncode, (p.stdout or "") + (p.stderr or "")

    def run(self, name, *extra):
        fd, report = tempfile.mkstemp(suffix=".plist", prefix="autopkg-report-")
        os.close(fd)
        os.unlink(report)
        cmd = [*self.cmd, "run", "-v", name, "--prefs", self.prefs_path, "--report-plist", report, *extra]
        for kv in self.keys:
            cmd += ["-k", kv]
        p = subprocess.run(cmd, capture_output=True, text=True)
        rep = {}
        if os.path.exists(report):
            try:
                with open(report, "rb") as f:
                    rep = plistlib.load(f)
            except Exception:
                rep = {}
            os.unlink(report)
        failures = [failure_summary(f.get("message", "")) or "failed" for f in rep.get("failures") or []]
        output = (p.stdout or "") + (p.stderr or "")
        if p.returncode != 0 and not failures:
            failures = [last_line(output) or f"exit status {p.returncode}"]
        summary = rep.get("summary_results") or {}

        def rows(key):
            return (summary.get(key) or {}).get("data_rows") or []

        return RunReport(p.returncode, failures, [r["download_path"] for r in rows("url_downloader_summary_result")],
                         rows("munki_importer_summary_result"), rows("s3_uploader_summary_result"), output)

    # the cache, by recipe identifier
    def downloads_dir(self, recipe_id):
        return os.path.join(self.cache_dir, recipe_id, "downloads")

    def download_files(self, recipe_id):
        return sorted(p for p in glob.glob(os.path.join(self.downloads_dir(recipe_id), "*"))
                      if os.path.isfile(p) and not p.endswith(".info.json")
                      and not os.path.basename(p).startswith(("tmp", ".")))

    def forget_downloads(self, recipe_id):
        shutil.rmtree(self.downloads_dir(recipe_id), ignore_errors=True)

    def marker(self, recipe_id):
        return os.path.join(self.cache_dir, recipe_id, PENDING_MARKER)

    def set_marker(self, recipe_id):
        os.makedirs(os.path.dirname(self.marker(recipe_id)), exist_ok=True)
        with open(self.marker(recipe_id), "w"):
            pass

    def clear_marker(self, recipe_id):
        if os.path.exists(self.marker(recipe_id)):
            os.unlink(self.marker(recipe_id))


# --- the two-pass run ------------------------------------------------------------

@dataclass
class RecipeResult:
    recipe: str
    status: str = ""
    error: str = ""
    version: str = ""
    name: str = ""
    branch: str = ""
    pr: int | None = None
    pr_url: str = ""
    restored: list = field(default_factory=list)
    changed_downloads: list = field(default_factory=list)
    uploaded: list = field(default_factory=list)
    paths: list = field(default_factory=list)
    notes: list = field(default_factory=list)

    @property
    def failed(self):
        return self.status in ("check failed", "failed", "wrapper error", "push failed")

    def as_dict(self):
        return {k: v for k, v in self.__dict__.items() if v not in ("", [], None)}


class Runner:
    def __init__(self, config, autopkg, git, gh=None, base=None, log=print):
        self.config = config
        self.layout = Layout(config.root)
        self.autopkg = autopkg
        self.git = git
        self.gh = gh
        self.log = log
        self.base = base or git.current_branch()
        munki_rel = git.rel(config.munki_repo_path)
        self.tracked = [os.path.join(munki_rel, "pkgsinfo"), os.path.join(munki_rel, "icons"),
                        git.rel(self.layout.state_dir)]
        self.overrides = overrides(self.layout)

    def changes(self):
        return self.git.changes(*self.tracked)

    def discard(self, before):
        self.git.discard(self.changes() - before)
        pkgs = os.path.join(self.config.munki_repo_path, "pkgs")
        for path in glob.glob(os.path.join(pkgs, "**", "*"), recursive=True):
            if os.path.isfile(path) and os.path.basename(path) != ".keep":
                os.unlink(path)

    def run(self, names=None):
        names = list(names or self.overrides)
        unknown = [n for n in names if n not in self.overrides]
        if unknown:
            raise AutoPkgError(f"no override named {', '.join(unknown)} in {self.layout.overrides_dir}")
        if self.changes():
            raise AutoPkgError(f"uncommitted changes under {', '.join(self.tracked)}; refusing to run")
        # MunkiImporter matches against catalogs/all
        cat.build(self.config.munki_repo_path, log=lambda m: None, icons=False)
        results = []
        for name in names:
            self.log(f"--- {name}")
            r = RecipeResult(name)
            results.append(r)
            try:
                self.run_recipe(name, r)
            except Exception as e:  # keep going with the other recipes
                r.status, r.error = "wrapper error", str(e)
                if self.git.current_branch() != self.base:
                    self.git.run("checkout", "-q", "-f", self.base, check=False)
            self.log(f"    {r.status}" + (f": {r.error}" if r.error else "")
                     + (f" ({r.name} {r.version}, PR #{r.pr})" if r.pr else ""))
        return results

    def run_recipe(self, name, r):
        ap = self.autopkg
        recipe_id = recipe_identifier(self.overrides[name])
        if os.path.exists(ap.marker(recipe_id)):
            ap.forget_downloads(recipe_id)
            ap.clear_marker(recipe_id)
            r.notes.append("forgot the downloads of an interrupted run")
        r.restored = ds.restore(self.layout.state_dir, recipe_id, ap.downloads_dir(recipe_id))

        # DOWNLOAD_MISSING_FILE is an AutoPkg 3.0 setting; 2.9 ignores it, with
        # the same results (docs/design.md, "Experiment: two-pass wrapper").
        check = ap.run(name, "--check", "-k", "DOWNLOAD_MISSING_FILE=false")
        if check.failures:
            r.status, r.error = "check failed", check.failures[0]
            return
        if not check.downloads:
            r.status = "unchanged"
            return
        r.changed_downloads = [os.path.basename(p) for p in check.downloads]

        # Guard: the full pass must never read a placeholder.
        for path in ap.download_files(recipe_id):
            if ds.is_placeholder(path):
                for p in (path, path + ".info.json"):
                    if os.path.exists(p):
                        os.unlink(p)
                r.notes.append(f"placeholder {os.path.basename(path)} removed before the full pass")

        before = self.changes()
        ap.set_marker(recipe_id)
        full = ap.run(name, "--post", POST)
        if full.failures:
            self.discard(before)
            ap.forget_downloads(recipe_id)
            ap.clear_marker(recipe_id)
            r.status, r.error = "failed", full.failures[0]
            r.notes.append("changes discarded, downloads forgotten")
            return
        if not full.imported:
            self.discard(before)
            ap.clear_marker(recipe_id)
            r.status = "changed, nothing imported"  # state left as is: docs/design.md, section 5
            return

        r.uploaded = [u.get("status", "") for u in full.uploaded]
        if not full.uploaded:
            # MunkiImporter imported, but the uploader didn't report: never commit a
            # pkginfo that may point at a local file.
            self.discard(before)
            ap.forget_downloads(recipe_id)
            ap.clear_marker(recipe_id)
            r.status, r.error = "failed", f"imported, but {POST} reported nothing"
            return
        downloads = check.downloads + [p for p in ap.download_files(recipe_id) if p not in check.downloads]
        ds.save(self.layout.state_dir, recipe_id, downloads)
        imported = full.imported[0]
        r.name, r.version = str(imported.get("name", "")), str(imported.get("version", ""))
        r.paths = sorted(self.changes() - before)
        r.branch = f"autopkg/{branch_slug(name.removesuffix('.munki'))}-{branch_slug(r.version)}"
        pkginfo = self._read_pkginfo(imported)
        try:
            pr = propose(self.git, self.gh, branch=r.branch, base=self.base, paths=r.paths,
                         title=f"Update {r.name or name} to {r.version}",
                         body=pr_body(name, recipe_id, imported, pkginfo, full.uploaded, downloads, r.paths),
                         kind="autopkg", key=recipe_id, version=r.version, log=self.log)
        except Exception as e:
            # The branch may not exist remotely: next run starts over (marker kept clear,
            # downloads forgotten, so the update is seen again).
            self.discard(before)
            ap.forget_downloads(recipe_id)
            ap.clear_marker(recipe_id)
            r.status, r.error = "push failed", str(e)
            return
        if pr:
            r.pr, r.pr_url = pr["number"], pr.get("html_url", "")
        r.status = "imported"
        # Only now is the import safely recorded (on a branch); until here a crash
        # leaves the marker and the next run starts this recipe over.
        ap.clear_marker(recipe_id)

    def _read_pkginfo(self, imported):
        rel = imported.get("pkginfo_path")
        if not rel:
            return {}
        path = os.path.join(self.config.munki_repo_path, "pkgsinfo", rel)
        if not os.path.exists(path):
            # committed on the branch already? read it from there later; the body works without it
            return {}
        with open(path, "rb") as f:
            return plistlib.load(f)


def _size(n):
    if not isinstance(n, int):
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1000 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000
    return ""


def pr_body(name, recipe_id, imported, pkginfo, uploaded, downloads, paths):
    rows = [("Recipe", f"`{name}` (`{recipe_id}`)"),
            ("Catalogs", ", ".join(pkginfo.get("catalogs") or []) or imported.get("catalogs", ""))]
    for u in uploaded:
        rows.append(("Installer", f"`pkgs/{u.get('location', '')}` ({u.get('status', '')})"))
        if u.get("uninstaller_location"):
            rows.append(("Uninstaller", f"`pkgs/{u['uninstaller_location']}`"))
    if pkginfo.get("installer_item_hash"):
        rows.append(("SHA-256", f"`{pkginfo['installer_item_hash']}`"))
    if isinstance(pkginfo.get("installer_item_size"), int):
        rows.append(("Size", _size(pkginfo["installer_item_size"] * 1024)))
    if pkginfo.get("minimum_os_version"):
        rows.append(("Minimum macOS", pkginfo["minimum_os_version"]))
    for path in downloads:
        if os.path.isfile(path) and not ds.is_placeholder(path):
            etag, last_modified = ds.read_headers(path)
            rows.append(("Download", f"`{os.path.basename(path)}`, {_size(os.path.getsize(path))}"
                                     + (f", ETag `{etag}`" if etag else "")
                                     + (f", Last-Modified {last_modified}" if last_modified else "")))
    lines = [f"**{imported.get('name', name)} {imported.get('version', '')}**, imported by AutoPkg.", "",
             notify.md_table(["", ""], rows), "", "Files:", ""]
    lines += [f"- `{p}`" for p in paths]
    return "\n".join(lines)


def summarize(results, title="AutoPkg run"):
    imported = [r for r in results if r.status == "imported"]
    failed = [r for r in results if r.failed]
    lines = [f"• {r.name or r.recipe} {r.version}" + (f" (<{r.pr_url}|PR #{r.pr}>)" if r.pr_url else "")
             for r in imported] or ["No new items."]
    message = notify.slack_message(f":package: {title}: {len(imported)} imported, {len(failed)} failed", lines,
                                   ok=not failed, sections=[("Failed", [f"{r.recipe}: `{r.error}`" for r in failed])])
    markdown = f"### {title}\n\n" + notify.md_table(
        ["Recipe", "Status", "Version", "PR", "Detail"],
        [(r.recipe, r.status, r.version, f"#{r.pr}" if r.pr else "", r.error or "; ".join(r.notes))
         for r in results])
    return message, markdown


# --- seed-state ------------------------------------------------------------------

def seed_state(config, autopkg, git, names=None, force=False, log=print):
    """Record the download state of recipes whose current download is already
    imported, so ephemeral runners stop downloading them every week.

    Each recipe gets a full run without the uploader. Its state is recorded
    only if nothing was imported: the download is then the one main already
    has. A recipe that imports something has a real update: its changes are
    discarded, its downloads forgotten, and the next AutoPkg run proposes it.
    Returns (results, new state paths relative to the repo root).
    """
    layout = Layout(config.root)
    runner = Runner(config, autopkg, git, log=log)
    names = list(names or runner.overrides)
    if runner.changes():
        raise AutoPkgError(f"uncommitted changes under {', '.join(runner.tracked)}; refusing to run")
    cat.build(config.munki_repo_path, log=lambda m: None, icons=False)
    results, saved = [], []
    for name in names:
        r = RecipeResult(name)
        results.append(r)
        recipe_id = recipe_identifier(runner.overrides[name])
        if ds.newest_entries(layout.state_dir, recipe_id) and not force:
            r.status = "has state"
            continue
        before = runner.changes()
        autopkg.set_marker(recipe_id)
        rep = autopkg.run(name)
        if rep.failures:
            runner.discard(before)
            autopkg.forget_downloads(recipe_id)
            r.status, r.error = "failed", rep.failures[0]
        elif rep.imported:
            runner.discard(before)
            autopkg.forget_downloads(recipe_id)
            r.status = "update available, not seeded"
            r.version = str(rep.imported[0].get("version", ""))
        else:
            paths = ds.save(layout.state_dir, recipe_id, autopkg.download_files(recipe_id))
            r.status = "seeded" if paths else "no headers to record"
            r.paths = [git.rel(p) for p in paths]
            saved += r.paths
        autopkg.clear_marker(recipe_id)
        log(f"{name}: {r.status}" + (f": {r.error}" if r.error else ""))
    return results, saved


# --- trust info --------------------------------------------------------------------

def verify_trust_info(autopkg, name):
    rc, output = autopkg.command("verify-trust-info", "-vv", name)
    return rc == 0, output.strip()


def update_trust_info(autopkg, name):
    rc, output = autopkg.command("update-trust-info", name)
    if rc != 0:
        raise AutoPkgError(f"autopkg update-trust-info {name} failed: {last_line(output)}")
    return output.strip()


def same_recipe_data(git, rel):
    """True when the recipe file at rel parses to the same data as at HEAD.
    `autopkg update-trust-info` rewrites a plist override with its keys
    sorted even when its trust info is current: that's no change."""
    if not git.is_tracked(rel):
        return False
    try:
        before = git.run("show", f"HEAD:{rel}").encode()
        with open(os.path.join(git.root, rel), "rb") as f:
            after = f.read()
        if rel.endswith(".yaml"):
            import yaml
            return yaml.safe_load(before) == yaml.safe_load(after)
        return plistlib.loads(before) == plistlib.loads(after)
    except Exception:  # unreadable: let a human look at the diff
        return False


def trust_info_body(name, verify_output, max_chars=60000):
    if len(verify_output) > max_chars:
        verify_output = verify_output[:max_chars] + "\n… (truncated)"
    return (f"Trust info of `{name}`, updated by `autopkg update-trust-info`.\n\n"
            "Output of `autopkg verify-trust-info -vv` before the update:\n\n"
            f"```\n{verify_output.replace('```', '` ` `')}\n```\n\n"
            "**Audit the changes in the parent recipes before merging.**")


def run_results_json(results):
    return json.dumps({"recorded_at": datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                       "results": [r.as_dict() for r in results]}, indent=2)
