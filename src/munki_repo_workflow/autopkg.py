"""AutoPkg: setup, the two-pass run, seed-state and trust info.

The customer repo's layout, relative to munki-repo-workflow.toml:

    autopkg/RecipeOverrides/   overrides, run by name (Firefox.munki)
    autopkg/recipes/           the customer's own recipes (optional)
    autopkg/repos.txt          recipe repos, one per line (# comments)
    autopkg/download-state/    com.zentral.autopkg.download/v1 entries

`run`, for each recipe (docs/design.md, sections 3 and 5), up to
`[autopkg] jobs` recipes at the same time in the one working tree:

1. Restore missing downloads from the download state (sparse placeholders).
2. Check pass: `autopkg run --check`. Unchanged downloads stop here.
3. Full pass, only for changed recipes, with `--post S3Uploader`.
   Placeholders are removed first: the full pass must never read zeros.
   The files a run wrote are the ones its --report-plist names
   (experiments/parallel-runs), not a diff of the working tree, which
   other recipes change at the same time.
   On failure: forget its downloads.

Then, one recipe at a time, in order: on import, save the download state,
commit the pkginfo, icon and state on a branch autopkg/<Name>-<version>
made from main, push it, open (or update) its PR, and close the PR of an
older version of the same recipe. Last, discard whatever is left in the
working tree: the files of failed recipes, and of any run that died before
its report.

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
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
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


def _killpg(pid, sig):
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def stop_on_signals(ap):
    """On SIGINT or SIGTERM (a cancelled job, or one past its timeout), stop
    every AutoPkg run and exit with 128 + the signal number. The pending
    markers make the next run start the interrupted recipes over."""
    def say(message):
        # not print: the signal can interrupt a print of the main thread, and
        # the buffered writer then refuses the handler's with a RuntimeError
        try:
            os.write(2, f"{message}\n".encode())
        except OSError:
            pass

    def handler(signum, frame):
        say(f"signal {signal.Signals(signum).name}: stopping AutoPkg")
        n = ap.stop()
        say(f"stopped {n} AutoPkg run(s)")
        os._exit(128 + signum)  # not sys.exit: the worker threads would carry on with the queue

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, handler)


def output_tail(text, lines=15):
    kept = [line for line in (text or "").splitlines() if line.strip()]
    return kept[-lines:]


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
        self._lock = threading.RLock()  # the signal handler can interrupt the main thread holding it
        self._running = {}  # pid: Popen, each in its own process group
        self.stopped = False

    def command(self, *args):
        p = subprocess.run([*self.cmd, *args, "--prefs", self.prefs_path], capture_output=True, text=True)
        return p.returncode, (p.stdout or "") + (p.stderr or "")

    def run(self, name, *extra, timeout=None, save_as=None):
        """One `autopkg run`. After `timeout` seconds, AutoPkg and everything it
        started (curl, makepkginfo, the uploader) are killed: a failure.
        With `save_as`, its output goes to <save_as>.log and its report to
        <save_as>.plist."""
        fd, report = tempfile.mkstemp(suffix=".plist", prefix="autopkg-report-")
        os.close(fd)
        os.unlink(report)
        cmd = [*self.cmd, "run", "-v", name, "--prefs", self.prefs_path, "--report-plist", report, *extra]
        for kv in self.keys:
            cmd += ["-k", kv]
        if threading.current_thread() is threading.main_thread():
            # The signal handler runs in the main thread: started from it, a run
            # could be stopped between its Popen and its registration, and outlive us.
            with ThreadPoolExecutor(1) as starter:
                p = starter.submit(self._start, cmd).result()
        else:
            p = self._start(cmd)
        timed_out = False
        try:
            stdout, stderr = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _killpg(p.pid, signal.SIGKILL)
            stdout, stderr = p.communicate()
        finally:
            with self._lock:
                self._running.pop(p.pid, None)
        if self.stopped:
            # killed by stop(): not a failure to handle. The recipe's marker stays,
            # so the next run forgets its downloads and starts it over.
            raise AutoPkgError("stopped")
        if save_as:
            self._save(save_as, cmd, p.returncode, (stdout or "") + (stderr or ""), report)
        rep = {}
        if os.path.exists(report):
            try:
                with open(report, "rb") as f:
                    rep = plistlib.load(f)
            except Exception:
                rep = {}
            os.unlink(report)
        failures = [failure_summary(f.get("message", "")) or "failed" for f in rep.get("failures") or []]
        output = (stdout or "") + (stderr or "")
        if timed_out:
            # AutoPkg writes its report at the end only: a killed run's names nothing
            limit = f"{timeout // 60:g} min" if timeout % 60 == 0 else f"{timeout:g} s"
            return RunReport(p.returncode, [f"timed out after {limit}"], [], [], [], output)
        if p.returncode != 0 and not failures:
            failures = [last_line(output) or f"exit status {p.returncode}"]
        summary = rep.get("summary_results") or {}

        def rows(key):
            return (summary.get(key) or {}).get("data_rows") or []

        return RunReport(p.returncode, failures, [r["download_path"] for r in rows("url_downloader_summary_result")],
                         rows("munki_importer_summary_result"), rows("s3_uploader_summary_result"), output)

    def _start(self, cmd):
        with self._lock:
            if self.stopped:
                raise AutoPkgError("stopped")
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                 start_new_session=True)  # its own process group, killed as a whole
            self._running[p.pid] = p
            return p

    def _save(self, save_as, cmd, rc, output, report):
        os.makedirs(os.path.dirname(save_as), exist_ok=True)
        with open(save_as + ".log", "w") as f:
            f.write(f"$ {shlex.join(cmd)}\n{output}\nexit status {rc}\n")
        if os.path.exists(report):
            shutil.copyfile(report, save_as + ".plist")

    def stop(self, grace=3):
        """Stop every AutoPkg run, now and to come: each process group gets a
        SIGTERM, then a SIGKILL after `grace` seconds. AutoPkg's children run
        in their own groups (for the timeout), so a signal sent to ours never
        reaches them: without this, a cancelled job would leave them running."""
        with self._lock:
            self.stopped = True
            running = list(self._running.values())
        for p in running:
            _killpg(p.pid, signal.SIGTERM)
        deadline = time.monotonic() + grace
        for p in running:
            try:
                p.wait(max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                pass
            _killpg(p.pid, signal.SIGKILL)
        return len(running)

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


@dataclass
class _Work:
    """A recipe between its passes, run in parallel, and its PR, opened in turn."""
    name: str
    r: RecipeResult
    recipe_id: str = ""
    check: RunReport | None = None
    full: RunReport | None = None
    claims: set = field(default_factory=set)  # what the full pass's report names, relative to the repo root


class Runner:
    def __init__(self, config, autopkg, git, gh=None, base=None, log=print, jobs=None, timeout=None,
                 log_dir=None, log_groups=False):
        self.config = config
        self.layout = Layout(config.root)
        self.autopkg = autopkg
        self.git = git
        self.gh = gh
        self.log = log
        self.base = base or git.current_branch()
        self.jobs = jobs or config.autopkg.jobs
        self.timeout = timeout or config.autopkg.timeout_minutes * 60  # seconds
        self.log_dir = log_dir  # each pass's output and report, per recipe
        self.log_groups = log_groups  # each pass's output, in collapsed groups of the GitHub job log
        self.munki_rel = git.rel(config.munki_repo_path)
        self.tracked = [os.path.join(self.munki_rel, "pkgsinfo"), os.path.join(self.munki_rel, "icons"),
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
        # MunkiImporter matches against catalogs/all, built once: the same for every recipe
        cat.build(self.config.munki_repo_path, log=lambda m: None, icons=False)
        # AutoPkg 2.9 makes CACHE_DIR without exist_ok: runs starting together on
        # a fresh runner race for it, and the losers fail with FileExistsError.
        os.makedirs(self.autopkg.cache_dir, exist_ok=True)
        works = [_Work(name, RecipeResult(name)) for name in names]
        jobs = max(1, min(self.jobs, len(works)))
        self.log(f"{len(works)} recipe(s), {jobs} at a time")
        with ThreadPoolExecutor(jobs) as pool:
            done = {pool.submit(self._passes, w): w for w in works}
            for future in as_completed(done):
                w = done[future]
                self.log(f"  {w.name}: {w.r.status or 'imported'}" + (f": {w.r.error}" if w.r.error else ""))
                failed = w.full if w.full and w.full.failures else w.check if w.check and w.check.failures else None
                if failed:  # AutoPkg's own words, under the recipe's name: the runs overlap
                    for line in output_tail(failed.output):
                        self.log(f"    | {line}")
                if self.log_groups:
                    self._log_groups(w)
        self._check_claims(works)
        for w in works:
            r = w.r
            self.log(f"--- {w.name}")
            if not r.status:
                try:
                    self._propose(w)
                except Exception as e:  # keep going with the other recipes
                    r.status, r.error = "wrapper error", str(e)
                    if self.git.current_branch() != self.base:
                        self.git.run("checkout", "-q", "-f", self.base, check=False)
            self.log(f"    {r.status}" + (f": {r.error}" if r.error else "")
                     + (f" ({r.name} {r.version}, PR #{r.pr})" if r.pr else ""))
        self._sweep(works)
        return [w.r for w in works]

    def _passes(self, w):
        """Both AutoPkg passes of one recipe; in a worker thread, so: no git, no
        GitHub, only this recipe's cache folder and what AutoPkg writes."""
        try:
            self._run_passes(w)
        except Exception as e:  # keep going with the other recipes
            w.r.status, w.r.error = "wrapper error", str(e)

    def _run_passes(self, w):
        ap, name, r = self.autopkg, w.name, w.r
        recipe_id = w.recipe_id = recipe_identifier(self.overrides[name])
        if os.path.exists(ap.marker(recipe_id)):
            ap.forget_downloads(recipe_id)
            ap.clear_marker(recipe_id)
            r.notes.append("forgot the downloads of an interrupted run")
        r.restored = ds.restore(self.layout.state_dir, recipe_id, ap.downloads_dir(recipe_id))

        # DOWNLOAD_MISSING_FILE is an AutoPkg 3.0 setting; 2.9 ignores it, with
        # the same results (docs/design.md, "Experiment: two-pass wrapper").
        check = w.check = ap.run(name, "--check", "-k", "DOWNLOAD_MISSING_FILE=false", timeout=self.timeout,
                                 save_as=self._save_as(name, "check"))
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

        ap.set_marker(recipe_id)
        full = w.full = ap.run(name, "--post", POST, timeout=self.timeout, save_as=self._save_as(name, "full"))
        w.claims = self._claims(full)
        if full.failures:
            ap.forget_downloads(recipe_id)
            ap.clear_marker(recipe_id)
            r.status, r.error = "failed", full.failures[0]
            r.notes.append("changes discarded, downloads forgotten")
            return
        if not full.imported:
            ap.clear_marker(recipe_id)
            r.status = "changed, nothing imported"  # state left as is: docs/design.md, section 5
            return
        r.uploaded = [u.get("status", "") for u in full.uploaded]
        if not full.uploaded:
            # MunkiImporter imported, but the uploader didn't report: never commit a
            # pkginfo that may point at a local file.
            self._fail(w, f"imported, but {POST} reported nothing")
        # else: imported, its PR comes next (status still empty)

    def _log_groups(self, w):
        """Each pass's output, in a collapsed group of the job log, where the
        runner masks the secrets (an artifact isn't masked). Workflow commands
        are stopped inside: the output holds text from the vendors' servers."""
        for kind, rep in (("check", w.check), ("full", w.full)):
            if rep:
                token = secrets.token_hex(16)
                self.log(f"::group::{w.name}: {kind} pass")
                self.log(f"::stop-commands::{token}")
                self.log(f"{rep.output.rstrip()}\nexit status {rep.rc}")
                self.log(f"::{token}::")
                self.log("::endgroup::")

    def _save_as(self, name, kind):
        return os.path.join(self.log_dir, name, kind) if self.log_dir else None

    def _fail(self, w, error):
        """A recipe failed after its full pass: forget its downloads, so the next
        run sees the update again. Its files go in the sweep."""
        self.autopkg.forget_downloads(w.recipe_id)
        self.autopkg.clear_marker(w.recipe_id)
        w.r.status, w.r.error = "failed", error

    def _claims(self, full):
        """The files MunkiImporter's report names, relative to the repo root. An
        icon it found already in the repo is named too, unchanged."""
        claims = set()
        for row in full.imported:
            for key, folder in (("pkginfo_path", "pkgsinfo"), ("pkg_repo_path", "pkgs"),
                                ("icon_repo_path", "icons")):
                if row.get(key):
                    claims.add(os.path.normpath(os.path.join(self.munki_rel, folder, row[key])))
        return claims

    def _check_claims(self, works):
        """Two imports that name the same new pkginfo raced for it (MunkiImporter
        picks a free name, then writes): neither can be trusted. A new icon
        named twice is the same app's icon (recipes of one app): it goes in
        the first PR."""
        pkgsinfo = os.path.join(self.munki_rel, "pkgsinfo") + os.sep
        new = {p for p in self.changes() if p.startswith(pkgsinfo)}
        owners = {}
        for w in works:
            if not w.r.status:
                for path in w.claims & new:
                    owners.setdefault(path, []).append(w)
        for path, ws in owners.items():
            if len(ws) > 1:
                for w in ws:
                    if not w.r.status:
                        others = ", ".join(o.name for o in ws if o is not w)
                        self._fail(w, f"{path} was also written by {others}")

    def _propose(self, w):
        ap, name, r, full = self.autopkg, w.name, w.r, w.full
        downloads = w.check.downloads + [p for p in ap.download_files(w.recipe_id) if p not in w.check.downloads]
        state = {self.git.rel(p) for p in ds.save(self.layout.state_dir, w.recipe_id, downloads)}
        imported = full.imported[0]
        r.name, r.version = str(imported.get("name", "")), str(imported.get("version", ""))
        r.paths = sorted((w.claims & self.changes()) | state)
        r.branch = f"autopkg/{branch_slug(name.removesuffix('.munki'))}-{branch_slug(r.version)}"
        pkginfo = self._read_pkginfo(imported)
        try:
            pr = propose(self.git, self.gh, branch=r.branch, base=self.base, paths=r.paths,
                         title=f"Update {r.name or name} to {r.version}",
                         body=pr_body(name, w.recipe_id, imported, pkginfo, full.uploaded, downloads, r.paths),
                         kind="autopkg", key=w.recipe_id, version=r.version, log=self.log)
        except Exception as e:
            # The branch may not exist remotely: next run starts over (marker kept clear,
            # downloads forgotten, so the update is seen again).
            self._fail(w, str(e))
            r.status = "push failed"
            return
        if pr:
            r.pr, r.pr_url = pr["number"], pr.get("html_url", "")
        r.status = "imported"
        # Only now is the import safely recorded (on a branch); until here a crash
        # leaves the marker and the next run starts this recipe over.
        ap.clear_marker(w.recipe_id)

    def _sweep(self, works):
        """Discard what the run leaves in the working tree. Each imported
        recipe's files went to its branch; what's left belongs to failed
        recipes, or to a run that died before its report named anything."""
        left = self.changes()
        unnamed = sorted(left - set().union(*(w.claims for w in works)))
        if left:
            self.log(f"discarded {len(left)} file(s) of failed recipes")
        if unnamed:
            self.log(f"warning: no report named {', '.join(unnamed)}")
        self.discard(set())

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
