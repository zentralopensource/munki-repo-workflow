"""`autopkg run`, `seed-state` and trust info, with the real AutoPkg and Munki.

Each test gets a customer repo holding the recipes of tests/fixtures/recipes
and overrides made by `autopkg make-override`. A vendor server
(tests/macos.py) serves real installers built with pkgbuild and hdiutil.
AutoPkg downloads them with its URLDownloader, imports them with
MunkiImporter (Munki's makepkginfo), and runs the S3Uploader shim as --post.
Only GitHub is faked: the services are tested for real end to end in a
customer repo.
"""

import json
import os
import plistlib
import shutil
import signal
import subprocess
import sys
import time

import macos
import pytest
from conftest import FakeGitHub, git, read_plist, sha256, write_pkginfo

from munki_repo_workflow import autopkg, autopkg_recipes_dir
from munki_repo_workflow import downloadstate as ds
from munki_repo_workflow.git import Git

pytestmark = pytest.mark.requires("autopkg", "munki")

RECIPES = os.path.join(os.path.dirname(__file__), "fixtures", "recipes")
FILES = {"Tool.munki": "Tool.pkg", "App.munki": "App.dmg"}


class Env:
    """A customer repo, the real AutoPkg, a vendor, and a fake GitHub."""

    def __init__(self, root, config, tmp_path, vendor, installers):
        self.root, self.config, self.tmp = root, config, tmp_path
        self.vendor, self.installers = vendor, installers
        self.repo = root / "munki_repo"
        self.overrides = root / "autopkg" / "RecipeOverrides"
        self.bucket = tmp_path / "bucket"
        self.cache = tmp_path / "cache"
        self.prefs = str(tmp_path / "prefs.plist")
        self.gh = FakeGitHub()
        self.logs = []

    def setup(self):
        autopkg.setup(self.config, self.prefs, [macos.AUTOPKG], cache_dir=str(self.cache),
                      repo_dir=str(self.tmp / "repos"), log=lambda m: None)

    def autopkg(self, *keys):
        return autopkg.AutoPkg([macos.AUTOPKG], self.prefs, keys)

    def publish(self, name, version, data=None):
        """The vendor publishes `version` of Tool (a flat pkg) or App (an app in a DMG)."""
        if data is None:
            build = self.installers.pkg if name == "Tool" else self.installers.app_dmg
            data = build(name, version).read_bytes()
        self.vendor.publish(FILES[f"{name}.munki"], data)
        return data

    def add_recipe(self, name):
        """An override made by `autopkg make-override` (App's in YAML), pointed at the vendor."""
        yaml = name == "App.munki"
        rc, out = self.autopkg().command("make-override", name, *(["--format", "yaml"] if yaml else []))
        assert rc == 0, out
        url = self.vendor.url(FILES[name])
        if yaml:
            path = self.overrides / f"{name}.recipe.yaml"
            text = path.read_text()
            assert "DOWNLOAD_URL: http://127.0.0.1/App.dmg" in text, text
            path.write_text(text.replace("DOWNLOAD_URL: http://127.0.0.1/App.dmg", f"DOWNLOAD_URL: {url}"))
        else:
            path = self.overrides / f"{name}.recipe"
            data = read_plist(path)
            data["Input"]["DOWNLOAD_URL"] = url
            path.write_bytes(plistlib.dumps(data))
        self.commit(f"add {name}")

    def commit(self, message):
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", message)

    def runner(self, gh=True, keys=(), jobs=4, timeout=None, log_dir=None, log_groups=False):
        return autopkg.Runner(self.config, self.autopkg(*keys), Git(self.root), self.gh if gh else None,
                              log=self.logs.append, jobs=jobs, timeout=timeout, log_dir=log_dir,
                              log_groups=log_groups)

    def run(self, *names, keys=(), jobs=4, timeout=None, log_dir=None, log_groups=False):
        return self.runner(keys=keys, jobs=jobs, timeout=timeout, log_dir=log_dir,
                           log_groups=log_groups).run(list(names) or None)

    def downloads(self, recipe_id):
        return self.cache / recipe_id / "downloads"

    def merge(self, branch):
        git(self.root, "merge", "-q", "--ff-only", branch)

    def status(self):
        return git(self.root, "status", "--porcelain")

    def local_installers(self):
        pkgs = self.repo / "pkgs"
        return [p for p in pkgs.rglob("*") if p.is_file()] if pkgs.exists() else []

    def bucket_objects(self):
        return sorted(str(p.relative_to(self.bucket)) for p in self.bucket.rglob("*") if p.is_file())

    def show(self, ref, path):
        return git(self.root, "show", f"{ref}:{path}")


@pytest.fixture
def env(customer_repo, tmp_path, vendor, installers):
    root, config = customer_repo
    shutil.copytree(RECIPES, root / "autopkg" / "recipes")
    e = Env(root, config, tmp_path, vendor, installers)
    e.commit("recipes")
    e.setup()
    e.publish("Tool", "1.0")
    e.add_recipe("Tool.munki")
    return e


def test_setup_writes_prefs(env, tmp_path):
    prefs = read_plist(env.prefs)
    assert prefs["MUNKI_REPO"] == str(env.repo)
    assert prefs["RECIPE_OVERRIDE_DIRS"] == [str(env.overrides)]
    assert prefs["RECIPE_SEARCH_DIRS"][:2] == [str(env.root / "autopkg/recipes"), autopkg_recipes_dir()]
    assert prefs["CACHE_DIR"] == str(env.cache) and prefs["FAIL_RECIPES_WITHOUT_TRUST_INFO"] is True
    assert prefs["MUNKI_REPO_WORKFLOW_CLI"].endswith("-m munki_repo_workflow")
    assert oct(os.stat(env.prefs).st_mode & 0o777) == "0o600"
    # a recipe repo in repos.txt: AutoPkg clones it (a local path, no network)
    recipes = tmp_path / "our-recipes"
    recipes.mkdir()
    shutil.copy(os.path.join(RECIPES, "Tool.download.recipe"), recipes / "Other.download.recipe")
    git(tmp_path, "init", "-q", "-b", "main", str(recipes))
    git(recipes, "add", "-A")
    git(recipes, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-q", "-m", "recipes")
    (env.root / "autopkg/repos.txt").write_text(f"{recipes}  # ours\n\n")
    env.setup()
    prefs = read_plist(env.prefs)
    [(clone, info)] = prefs["RECIPE_REPOS"].items()
    assert info["URL"] == str(recipes) and os.path.isdir(os.path.join(clone, ".git"))
    assert clone.startswith(str(env.tmp / "repos")) and clone in prefs["RECIPE_SEARCH_DIRS"]
    env.setup()  # again: our keys rewritten, the clone kept and searched
    prefs = read_plist(env.prefs)
    assert list(prefs["RECIPE_REPOS"]) == [clone] and clone in prefs["RECIPE_SEARCH_DIRS"]
    assert prefs["CACHE_DIR"] == str(env.cache)


def test_first_import_opens_a_pr(env):
    data = env.installers.pkg("Tool", "1.0").read_bytes()
    mark = env.vendor.mark()
    [r] = env.run()
    assert r.status == "imported", r
    assert (r.name, r.version, r.branch, r.pr) == ("Tool", "1.0", "autopkg/Tool-1.0", 1)
    # the check pass downloads; the full pass gets a 304 (docs/design.md)
    assert env.vendor.answers("Tool.pkg", mark) == [200, 304]
    # the working tree is back on main, clean, with no local installer
    assert env.status() == "" and git(env.root, "rev-parse", "--abbrev-ref", "HEAD").strip() == "main"
    assert env.local_installers() == []
    # the branch, pushed: MunkiImporter's pkginfo, with the bucket location, and the download state
    files = git(env.root, "ls-tree", "-r", "--name-only", "origin/autopkg/Tool-1.0").split()
    [pkginfo_path] = [f for f in files if f.startswith("munki_repo/pkgsinfo/") and not f.endswith(".keep")]
    assert pkginfo_path == "munki_repo/pkgsinfo/apps/Tool/Tool-1.0.plist"
    pkginfo = plistlib.loads(env.show("origin/autopkg/Tool-1.0", pkginfo_path).encode())
    key = f"apps/Tool/{sha256(data)}/Tool-1.0.pkg"
    assert pkginfo["installer_item_location"] == key and pkginfo["installer_item_hash"] == sha256(data)
    assert (pkginfo["name"], pkginfo["version"], pkginfo["catalogs"]) == ("Tool", "1.0", ["testing"])
    assert pkginfo["receipts"][0]["packageid"] == "com.example.tool"
    assert (env.bucket / "pkgs" / key).read_bytes() == data
    [state] = [f for f in files if f.startswith("autopkg/download-state/local.munki.Tool/")]
    entry = json.loads(env.show("origin/autopkg/Tool-1.0", state))
    assert ds.validate_entry(entry) == []
    assert (entry["file_name"], entry["sha256"], entry["file_size"]) == ("Tool.pkg", sha256(data), len(data))
    assert entry["etag"] == env.vendor.files["Tool.pkg"][1]
    pr = env.gh.pulls[1]
    assert pr["title"] == "Update Tool to 1.0"
    assert f"`pkgs/{key}` (stored)" in pr["body"]
    assert "<!-- com.zentral.munki.pr kind=autopkg key=local.munki.Tool version=1.0 -->" in pr["body"]
    assert not (env.cache / "local.munki.Tool" / autopkg.PENDING_MARKER).exists()


def test_ephemeral_rerun_restores_and_gets_a_304(env):
    env.run()
    env.merge("autopkg/Tool-1.0")
    shutil.rmtree(env.cache)  # a fresh hosted runner
    mark = env.vendor.mark()
    [r] = env.run()
    assert r.status == "unchanged" and r.restored == ["Tool.pkg"]
    # AutoPkg read the headers restored from git and downloaded nothing
    assert env.vendor.answers("Tool.pkg", mark) == [304] and env.vendor.bytes_sent(mark) == 0
    placeholder = env.downloads("local.munki.Tool") / "Tool.pkg"
    assert ds.is_placeholder(placeholder)
    assert os.path.getsize(placeholder) == len(env.installers.pkg("Tool", "1.0").read_bytes())
    assert len(env.gh.pulls) == 1


def test_ephemeral_update_records_the_new_headers(env):
    env.run()
    env.merge("autopkg/Tool-1.0")
    shutil.rmtree(env.cache)  # a fresh hosted runner: 1.0 is restored as a placeholder
    old_etag = env.vendor.files["Tool.pkg"][1]
    data = env.publish("Tool", "2.0")
    new_etag = env.vendor.files["Tool.pkg"][1]
    assert new_etag != old_etag
    [r] = env.run()
    assert (r.status, r.version, r.restored) == ("imported", "2.0", ["Tool.pkg"]), r
    env.merge("autopkg/Tool-2.0")
    entry = ds.newest_entries(env.root / "autopkg/download-state", "local.munki.Tool")["Tool.pkg"][1]
    assert (entry["sha256"], entry["etag"]) == (sha256(data), new_etag)
    assert f"ETag `{new_etag}`" in env.gh.pulls[r.pr]["body"]
    # so the next fresh runner downloads nothing
    shutil.rmtree(env.cache)
    mark = env.vendor.mark()
    [r] = env.run()
    assert r.status == "unchanged", r
    assert env.vendor.answers("Tool.pkg", mark) == [304] and env.vendor.bytes_sent(mark) == 0


def test_new_version_supersedes_the_open_pr(env):
    env.run()
    env.publish("Tool", "2.0")
    [r] = env.run()
    assert (r.status, r.version, r.pr) == ("imported", "2.0", 2), r
    assert env.gh.pulls[1]["state"] == "closed" and (1, "Superseded by #2.") in env.gh.comments
    branches = git(env.root, "ls-remote", "--heads", "origin").split()
    assert "refs/heads/autopkg/Tool-2.0" in branches and "refs/heads/autopkg/Tool-1.0" not in branches


def test_rerun_of_the_same_version_updates_its_pr(env):
    env.run()
    shutil.rmtree(env.cache)  # main has no state yet: an ephemeral runner downloads again
    mark = env.vendor.mark()
    [r] = env.run()
    assert env.vendor.answers("Tool.pkg", mark) == [200, 304]
    assert r.status == "imported" and r.pr == 1 and r.uploaded == ["already present"]
    assert len(env.gh.pulls) == 1 and env.gh.pulls[1]["state"] == "open"


def test_dmg_and_yaml_override(env):
    env.publish("App", "1.0")
    env.add_recipe("App.munki")
    override = env.overrides / "App.munki.recipe.yaml"
    assert autopkg.recipe_identifier(str(override)) == "local.munki.App"  # written by AutoPkg itself
    [r] = env.run("App.munki")
    assert (r.status, r.name, r.version) == ("imported", "App", "1.0"), r
    pkginfo = plistlib.loads(env.show("autopkg/App-1.0", "munki_repo/pkgsinfo/apps/App/App-1.0.plist").encode())
    assert pkginfo["installer_type"] == "copy_from_dmg"
    assert pkginfo["items_to_copy"][0]["source_item"] == "App.app"
    assert pkginfo["installer_item_location"].endswith("/App-1.0.dmg")


def test_extracted_icon_goes_in_the_pr(env):
    env.publish("App", "1.0", data=env.installers.app_dmg("App", "1.0", icon=True).read_bytes())
    env.add_recipe("App.munki")
    results = env.run(keys=("extract_icon=true",), jobs=2)  # Tool, a package, runs next to it
    assert [r.status for r in results] == ["imported", "imported"], results
    icons = {name: [f for f in git(env.root, "diff", "--name-only", "main", f"origin/autopkg/{name}-1.0").split()
                    if f.startswith("munki_repo/icons/")] for name in ("App", "Tool")}
    assert icons == {"App": ["munki_repo/icons/App.png"], "Tool": []}
    assert env.status() == "" and "warning: no report named" not in "\n".join(env.logs)


def test_placeholder_is_removed_before_the_full_pass(env):
    env.publish("App", "1.0")
    env.add_recipe("App.munki")
    env.run("App.munki")
    env.merge("autopkg/App-1.0")
    # main also has state for a download the recipe no longer makes: restored
    # as a placeholder, and never replaced by the check pass
    old = {"schema": ds.STATE_SCHEMA, "recorded_at": "2026-01-01T00:00:00Z", "file_name": "Old.dmg",
           "file_size": 4096, "sha256": "0" * 64, "etag": '"old"', "last_modified": ""}
    (env.root / "autopkg/download-state/local.munki.App/20260101T000000Z-000000000000.json").write_text(
        json.dumps(old))
    env.commit("old state")
    shutil.rmtree(env.cache)
    env.publish("App", "2.0")
    [r] = env.run("App.munki")
    assert (r.status, r.version) == ("imported", "2.0"), r
    assert r.restored == ["App.dmg", "Old.dmg"]
    assert "placeholder Old.dmg removed before the full pass" in r.notes
    assert not (env.downloads("local.munki.App") / "Old.dmg").exists()


@pytest.mark.parametrize("failure", ["import", "upload"])
def test_failure_discards_and_forgets(env, failure, tmp_path):
    keys = ()
    if failure == "import":  # the vendor serves something that isn't a package: makepkginfo fails
        env.publish("Tool", "1.0", data=b"<html>Service unavailable</html>")
        expected = "Processor: MunkiImporter: Error: creating pkginfo for"
    else:  # the bucket is unreachable: the S3Uploader shim fails
        bad = tmp_path / "bad.toml"
        bad.write_text('schema = "com.zentral.munki.config/v1"\n[bucket]\nurl = "file:///nonexistent-bucket"\n')
        keys = (f"MUNKI_REPO_WORKFLOW_CONFIG={bad}",)
        expected = "S3Uploader: Error: munki-repo-workflow installer put failed"
    [r] = env.run(keys=keys)
    assert r.status == "failed" and r.failed and expected in r.error, r
    assert env.status() == ""
    assert not env.downloads("local.munki.Tool").exists()
    assert env.local_installers() == []
    assert env.gh.pulls == {}
    assert "refs/heads/autopkg" not in git(env.root, "ls-remote", "--heads", "origin")
    # nothing remembered: the next run downloads again and imports
    env.publish("Tool", "1.0")
    mark = env.vendor.mark()
    [r] = env.run()
    assert r.status == "imported" and env.vendor.answers("Tool.pkg", mark)[0] == 200


def test_check_failure(env):
    env.vendor.fail("Tool.pkg", 500)
    [r] = env.run()
    assert r.status == "check failed" and "Processor: URLDownloader" in r.error and "500" in r.error, r
    assert env.status() == "" and env.gh.pulls == {}


def test_changed_but_nothing_imported(env):
    env.run()
    env.merge("autopkg/Tool-1.0")
    shutil.rmtree(env.repo / "catalogs")  # a fresh checkout: catalogs/ isn't in git
    env.vendor.touch("Tool.pkg")  # same bytes, new ETag
    mark = env.vendor.mark()
    [r] = env.run()
    assert env.vendor.answers("Tool.pkg", mark) == [200, 304]
    # MunkiImporter found the installer's hash in catalogs/all, built from main before the run
    assert r.status == "changed, nothing imported", r
    assert (env.repo / "catalogs" / "all").exists()
    assert env.status() == "" and env.local_installers() == [] and len(env.gh.pulls) == 1
    assert len(os.listdir(env.root / "autopkg/download-state/local.munki.Tool")) == 1


def test_interrupted_run_forgets_the_download(env):
    env.run()
    (env.cache / "local.munki.Tool" / autopkg.PENDING_MARKER).write_text("")  # killed mid-way
    mark = env.vendor.mark()
    [r] = env.run()
    assert "forgot the downloads of an interrupted run" in r.notes
    assert env.vendor.answers("Tool.pkg", mark) == [200, 304]  # downloaded again
    assert r.status == "imported" and r.pr == 1  # same version: its PR is updated


def test_refuses_with_local_changes(env):
    write_pkginfo(env.repo, "stray.plist", name="X", version="1")
    with pytest.raises(autopkg.AutoPkgError, match="uncommitted changes"):
        env.run()


def test_unknown_recipe(env):
    with pytest.raises(autopkg.AutoPkgError, match="no override named Nope.munki"):
        env.run("Nope.munki")


def test_no_github_commits_locally(env):
    [r] = env.runner(gh=False).run()
    assert r.status == "imported" and r.pr is None
    assert git(env.root, "rev-parse", "--verify", "autopkg/Tool-1.0").strip()
    assert "autopkg/Tool-1.0" not in git(env.root, "ls-remote", "--heads", "origin")


def test_parallel_imports_commit_only_their_own_files(env):
    env.publish("App", "1.0")
    env.add_recipe("App.munki")
    results = env.run(jobs=2)
    assert "2 recipe(s), 2 at a time" in env.logs
    assert [(r.recipe, r.status, r.pr) for r in results] == [("App.munki", "imported", 1),
                                                             ("Tool.munki", "imported", 2)], results
    # each branch: its own pkginfo and download state, nothing of the other recipe's
    for name in ("App", "Tool"):
        files = git(env.root, "diff", "--name-only", "main", f"origin/autopkg/{name}-1.0").split()
        assert len(files) == 2, files
        assert files[0].startswith(f"autopkg/download-state/local.munki.{name}/")
        assert files[1] == f"munki_repo/pkgsinfo/apps/{name}/{name}-1.0.plist"
    assert env.status() == "" and env.local_installers() == []
    assert len(env.bucket_objects()) == 2


def test_parallel_failure_leaves_the_other_alone(env):
    env.publish("App", "1.0", data=b"<html>Service unavailable</html>")  # not a disk image
    env.add_recipe("App.munki")
    app, tool = env.run(jobs=2)
    assert app.status == "failed" and "MunkiImporter" in app.error, app
    assert tool.status == "imported" and tool.pr == 1, tool
    assert list(env.gh.pulls) == [1] and env.status() == "" and env.local_installers() == []
    assert not env.downloads("local.munki.App").exists() and env.downloads("local.munki.Tool").exists()


def test_timeout_kills_the_run_and_its_files_are_discarded(env, tmp_path):
    hang = tmp_path / "hang-cli.sh"  # the uploader never returns: MunkiImporter's files are written
    hang.write_text("#!/bin/sh\nsleep 600\n")
    hang.chmod(0o755)
    start = time.time()
    [r] = env.run(keys=(f"MUNKI_REPO_WORKFLOW_CLI={hang}",), timeout=20)
    assert time.time() - start < 60
    assert r.status == "failed" and r.error == "timed out after 20 s", r
    # AutoPkg and the uploader it started were killed, as a process group
    assert subprocess.run(["pgrep", "-f", str(hang)], capture_output=True).stdout == b""
    # the killed run's report named nothing: its pkginfo went in the sweep
    assert "warning: no report named munki_repo/pkgsinfo/apps/Tool/Tool-1.0.plist" in env.logs
    assert env.status() == "" and env.local_installers() == [] and env.gh.pulls == {}
    assert not env.downloads("local.munki.Tool").exists()
    assert not (env.cache / "local.munki.Tool" / autopkg.PENDING_MARKER).exists()


def test_log_dir_keeps_each_pass(env, tmp_path):
    logs = tmp_path / "logs"
    [r] = env.run(log_dir=logs)
    assert r.status == "imported", r
    assert sorted(p.name for p in (logs / "Tool.munki").iterdir()) == ["check.log", "check.plist", "full.log",
                                                                      "full.plist"]
    check, full = (logs / "Tool.munki" / "check.log").read_text(), (logs / "Tool.munki" / "full.log").read_text()
    assert check.startswith("$ ") and "--check" in check.splitlines()[0] and check.endswith("exit status 0\n")
    assert "Copied pkginfo to" in full and "S3Uploader" in full
    report = read_plist(logs / "Tool.munki" / "full.plist")
    assert report["summary_results"]["munki_importer_summary_result"]["data_rows"][0]["name"] == "Tool"
    assert not [line for line in env.logs if line.startswith("::")], env.logs  # no groups outside GitHub Actions


def test_log_groups_hold_each_pass(env):
    [r] = env.run(log_groups=True)
    assert r.status == "imported", r
    starts = [i for i, line in enumerate(env.logs) if line.startswith("::group::")]
    assert [env.logs[i] for i in starts] == ["::group::Tool.munki: check pass", "::group::Tool.munki: full pass"]
    tokens = []
    for i in starts:
        stop, output, resume, end = env.logs[i + 1:i + 5]
        token = stop.removeprefix("::stop-commands::")
        assert len(token) == 32 and resume == f"::{token}::" and end == "::endgroup::", env.logs[i:i + 5]
        assert output.endswith("\nexit status 0"), output
        tokens.append(token)
    assert tokens[0] != tokens[1]  # a token the output can't guess, for each group
    assert "Copied pkginfo to" in env.logs[starts[1] + 2]


def test_a_failed_pass_shows_autopkg_output(env, tmp_path):
    env.vendor.fail("Tool.pkg", 500)
    [r] = env.run(log_dir=tmp_path / "logs")
    assert r.status == "check failed", r
    tail = [line for line in env.logs if line.startswith("    | ")]
    assert tail and any("500" in line for line in tail), env.logs
    assert "exit status" in (tmp_path / "logs/Tool.munki/check.log").read_text()


def test_sigterm_stops_autopkg(env, tmp_path):
    hang, pidfile = tmp_path / "hang-cli.sh", tmp_path / "uploader.pid"  # the uploader never returns
    hang.write_text(f"#!/bin/sh\nsleep 600 &\necho $! > {pidfile}\nwait\n")
    hang.chmod(0o755)
    cli = subprocess.Popen([sys.executable, "-m", "munki_repo_workflow", "autopkg", "run", "--config",
                            env.config.path, "--prefs", env.prefs, "--autopkg", macos.AUTOPKG, "--no-pr",
                            "--no-notify", "-k", f"MUNKI_REPO_WORKFLOW_CLI={hang}"],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.time() + 60
        while not (pidfile.exists() and pidfile.read_text().strip()):
            assert time.time() < deadline and cli.poll() is None, "the uploader never started"
            time.sleep(0.5)
        sleeper = int(pidfile.read_text())
        cli.send_signal(signal.SIGTERM)  # what GitHub sends a cancelled job
        _, err = cli.communicate(timeout=30)
    finally:
        if cli.poll() is None:
            cli.kill()
    assert cli.returncode == 128 + signal.SIGTERM, err
    assert "signal SIGTERM: stopping AutoPkg" in err and "stopped 1 AutoPkg run(s)" in err, err
    time.sleep(1)
    with pytest.raises(ProcessLookupError):  # the uploader's child is gone with its process group
        os.kill(sleeper, 0)
    # the marker is left: the next run starts Tool over
    assert (env.cache / "local.munki.Tool" / autopkg.PENDING_MARKER).exists()


def test_sigterm_stops_seed_state(env, tmp_path):
    # seed-state runs AutoPkg from the main thread, where the signal handler runs
    hang, pidfile = tmp_path / "hang-autopkg.sh", tmp_path / "autopkg.pid"
    hang.write_text(f"#!/bin/sh\nsleep 600 &\necho $! > {pidfile}\nwait\n")
    hang.chmod(0o755)
    cli = subprocess.Popen([sys.executable, "-m", "munki_repo_workflow", "autopkg", "seed-state", "--config",
                            env.config.path, "--prefs", env.prefs, "--autopkg", str(hang), "--no-pr"],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.time() + 60
        while not (pidfile.exists() and pidfile.read_text().strip()):
            assert time.time() < deadline and cli.poll() is None, "AutoPkg never started"
            time.sleep(0.2)
        sleeper = int(pidfile.read_text())
        cli.send_signal(signal.SIGTERM)
        _, err = cli.communicate(timeout=30)
    finally:
        if cli.poll() is None:
            cli.kill()
    assert cli.returncode == 128 + signal.SIGTERM, err
    assert "stopped 1 AutoPkg run(s)" in err, err
    time.sleep(1)
    with pytest.raises(ProcessLookupError):
        os.kill(sleeper, 0)
    assert (env.cache / "local.munki.Tool" / autopkg.PENDING_MARKER).exists()


def test_two_imports_of_one_pkginfo_both_fail(env):
    runner = env.runner()
    rel = "munki_repo/pkgsinfo/apps/Tool/Tool-1.0.plist"
    write_pkginfo(env.repo, "apps/Tool/Tool-1.0.plist", name="Tool", version="1.0")
    a, b = (autopkg._Work(n, autopkg.RecipeResult(n), recipe_id=f"local.munki.{n}", claims={rel})
            for n in ("A.munki", "B.munki"))
    runner._check_claims([a, b])
    assert (a.r.status, a.r.error) == ("failed", f"{rel} was also written by B.munki")
    assert (b.r.status, b.r.error) == ("failed", f"{rel} was also written by A.munki")


def test_summary(env):
    env.publish("App", "1.0")
    env.add_recipe("App.munki")
    env.vendor.fail("App.dmg", 503)
    results = env.run()
    message, markdown = autopkg.summarize(results)
    assert message["text"] == ":package: AutoPkg run: 1 imported, 1 failed"
    assert "Tool 1.0 (<https://github.example/pr/1|PR #1>)" in json.dumps(message)
    assert "| App.munki | check failed |" in markdown


def test_seed_state(env):
    env.run()
    env.merge("autopkg/Tool-1.0")
    # a repo migrated without download state: main has Tool's pkginfo, not its state
    git(env.root, "rm", "-q", "-r", "autopkg/download-state/local.munki.Tool")
    env.commit("no state")
    shutil.rmtree(env.cache)
    env.publish("App", "1.0")  # never imported: a real update
    env.add_recipe("App.munki")
    objects = env.bucket_objects()
    results, saved = autopkg.seed_state(env.config, env.autopkg(), Git(env.root), log=lambda m: None)
    by = {r.recipe: r for r in results}
    assert by["Tool.munki"].status == "seeded", by
    assert (by["App.munki"].status, by["App.munki"].version) == ("update available, not seeded", "1.0")
    [path] = saved
    assert path.startswith("autopkg/download-state/local.munki.Tool/")
    assert json.loads((env.root / path).read_text())["etag"] == env.vendor.files["Tool.pkg"][1]
    assert not env.downloads("local.munki.App").exists()  # the cache is never ahead of git
    assert env.bucket_objects() == objects and env.local_installers() == []  # no --post
    env.commit("seed")  # what the CLI's PR does
    results, _ = autopkg.seed_state(env.config, env.autopkg(), Git(env.root), ["Tool.munki"], log=lambda m: None)
    assert results[0].status == "has state"


def test_trust_info(env, capsys):
    from munki_repo_workflow.cli import main

    def cli(*args):
        with pytest.raises(SystemExit) as e:
            main(["autopkg", "trust-info", *args, "--config", env.config.path, "--prefs", env.prefs,
                  "--autopkg", macos.AUTOPKG])
        return e.value.code, capsys.readouterr().err

    assert cli("verify")[0] == 0
    code, err = cli("update", "Tool.munki", "--no-pr")
    assert code == 0 and "Tool.munki: trust info already current" in err, err
    # keys out of order: autopkg rewrites the file sorted, the trust info is the same
    override = env.root / "autopkg/RecipeOverrides/Tool.munki.recipe"
    data = plistlib.loads(override.read_bytes())
    data = {k: (dict(reversed(v.items())) if isinstance(v, dict) else v) for k, v in reversed(data.items())}
    override.write_bytes(plistlib.dumps(data, sort_keys=False))
    env.commit("override keys out of order")
    code, err = cli("update", "Tool.munki", "--no-pr")
    assert code == 0 and "Tool.munki: trust info already current" in err, err
    assert env.status() == ""
    # the parent recipe changes upstream
    parent = env.root / "autopkg/recipes/Tool.download.recipe"
    parent.write_text(parent.read_text().replace("Downloads Tool,", "Downloads Tool (changed),"))
    env.commit("parent changed")
    code, err = cli("verify")
    assert code == 1 and "Tool.munki: FAILED" in err, err
    code, err = cli("update", "Tool.munki", "--no-pr")
    assert code == 0, err
    assert env.status() == ""
    override = plistlib.loads(env.show("trust-info/Tool", "autopkg/RecipeOverrides/Tool.munki.recipe").encode())
    trust = override["ParentRecipeTrustInfo"]["parent_recipes"]["com.zentral.test.download.Tool"]
    assert trust["sha256_hash"] == sha256(parent.read_bytes())


def test_recipe_identifier_yaml(tmp_path):
    path = tmp_path / "X.munki.recipe.yaml"
    path.write_text("Description: x\nIdentifier: local.munki.X  # ours\nParentRecipe: com.x\n")
    assert autopkg.recipe_identifier(str(path)) == "local.munki.X"
