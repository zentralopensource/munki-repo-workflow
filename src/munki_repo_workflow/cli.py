"""munki-repo-workflow: one command per job.

    munki-repo-workflow config check                 # validate munki-repo-workflow.toml
    munki-repo-workflow installer put --pkginfo P    # what the S3Uploader AutoPkg processor runs
    munki-repo-workflow autopkg setup                # AutoPkg prefs + recipe repos
    munki-repo-workflow autopkg run [RECIPE…]        # two-pass run, one PR per app and version
    munki-repo-workflow autopkg seed-state [RECIPE…] # one-off: state for downloads already imported
    munki-repo-workflow autopkg trust-info update R… # trust-info PR
    munki-repo-workflow autopkg trust-info verify    # check every override's trust info
    munki-repo-workflow import FILE                  # manual / internal installer → PR
    munki-repo-workflow catalogs build               # catalogs/ from pkgsinfo (makecatalogs -s)
    munki-repo-workflow catalogs publish             # build + inventory check + upload + Zentral sync
    munki-repo-workflow check                        # PR checks (read-only)
    munki-repo-workflow lifecycle                    # promotion / pruning of pkgsinfo → PR
    munki-repo-workflow prune [--dry-run]            # delete unreferenced installers from the bucket
    munki-repo-workflow bucket init [--dry-run]      # lifecycle rule, no public access

Human-readable progress goes to stderr; --json results go to stdout.
Exit status: 0 on success, 1 on failure.
"""

# Layout: the options several commands share are argparse parent parsers,
# defined once (Parents). Each command group has a register_<group> function
# next to its handlers; build_parser calls them in the order of REGISTRARS.

import argparse
import datetime
import json
import os
import shlex
import sys

from . import __version__, autopkg_recipes_dir
from . import config as config_mod
from .installer import InstallerError, put_installers
from .store import StoreError, open_store, store_from_config


def log(msg):
    print(msg, file=sys.stderr, flush=True)


# --- shared options ---------------------------------------------------------------

class Parents:
    """Options several commands share, each defined once as a parent parser."""

    def __init__(self):
        self.config = self._parser()
        self.config.add_argument("--config", help=f"path to {config_mod.CONFIG_NAME} (default: "
                                                  f"${config_mod.CONFIG_ENV}, or found from here up)")
        self.json = self._parser()
        self.json.add_argument("--json", action="store_true", help="print the results as JSON on stdout")
        self.notify = self._parser()
        self.notify.add_argument("--no-notify", action="store_true", help="send no Slack message")
        self.pr = self._parser()
        self.pr.add_argument("--no-pr", action="store_true", help="commit on a local branch only: no push, no PR")
        self.dry_run = self._parser()
        self.dry_run.add_argument("--dry-run", action="store_true", help="report only, change nothing")
        self.autopkg = self._parser()
        self.autopkg.add_argument("--prefs", help="AutoPkg prefs plist (default: $RUNNER_TEMP/munki-repo-workflow-"
                                                  "autopkg.plist or ~/Library/AutoPkg/munki-repo-workflow-prefs.plist)")
        self.autopkg.add_argument("--autopkg", default=os.environ.get("AUTOPKG", "/usr/local/bin/autopkg"),
                                  help="the AutoPkg command (default: $AUTOPKG or /usr/local/bin/autopkg)")
        self.autopkg.add_argument("-k", "--key", action="append", metavar="KEY=VALUE",
                                  help="extra -k KEY=VALUE for every AutoPkg run")

    @staticmethod
    def _parser():
        return argparse.ArgumentParser(add_help=False)


def group(subparsers, name, help):
    """A command group (`autopkg`, `catalogs`, …): returns its own subparsers."""
    parser = subparsers.add_parser(name, help=help, description=help)
    return parser.add_subparsers(dest=f"{name}_command", required=True, metavar="COMMAND")


def command(subparsers, name, func, help, *parents):
    parser = subparsers.add_parser(name, parents=list(parents), help=help, description=help)
    parser.set_defaults(func=func)
    return parser


def load_config(args, start_dirs=None):
    return config_mod.load(getattr(args, "config", None) or config_mod.find(start_dirs))


def github(args):
    if getattr(args, "no_pr", False):
        return None
    from .github import GitHub
    return GitHub.from_env(required=False)


def emit_json(args, data):
    if getattr(args, "json", False):
        print(json.dumps(data, indent=2, default=str))


def send_slack(config, message, args):
    if getattr(args, "no_notify", False):
        return
    from . import notify
    notify.post_slack(notify.slack_webhook(config), message, log=log)


def refuse_if_changed(git, *paths):
    if git.changes(*paths):
        raise RuntimeError(f"uncommitted changes under {', '.join(paths)}; refusing to run")


# --- config -----------------------------------------------------------------------

def register_config(sub, p):
    cmds = group(sub, "config", "the repo's munki-repo-workflow.toml")
    command(cmds, "check", cmd_config_check, "validate the config and print what it says", p.config)


def cmd_config_check(args):
    config = load_config(args)
    b, lc = config.bucket, config.lifecycle
    log(f"{config.path}: OK ({config_mod.SCHEMA})")
    log(f"  munki repo   {config.munki_repo_path}")
    log(f"  bucket       {b.url}" + (f" via {b.endpoint_url}" if b.endpoint_url else "")
        + f", multipart above {b.multipart_threshold_mb} MB")
    if config.zentral:
        log(f"  zentral      {config.zentral.fqdn}, repository {config.zentral.repository_id}, "
            f"token from ${config.zentral.api_token_secret}")
    shards = (f", shards modulo {lc.shards.modulo} default {lc.shards.default} tags {lc.shards.tags}"
              if lc.shards else "")
    log(f"  lifecycle    {' → '.join(reversed(lc.catalogs))} after {lc.rollout_delay_days} days{shards}")
    log(f"  autopkg      {config.autopkg.jobs} recipe(s) at a time, "
        f"{config.autopkg.timeout_minutes} min per pass")
    log(f"  prune        grace {config.prune.grace_days} days, at most {config.prune.max_deletes} deletes")
    log(f"  notify       Slack webhook from ${config.notify.slack_webhook_secret}")
    return 0


# --- installer --------------------------------------------------------------------

def register_installer(sub, p):
    cmds = group(sub, "installer", "installers in the bucket")
    put = command(cmds, "put", cmd_installer_put,
                  "store the installers a pkginfo references under their SHA-256 key and rewrite the pkginfo "
                  "(the S3Uploader AutoPkg processor runs this); the config is found from --munki-repo",
                  p.config, p.json)
    put.add_argument("--pkginfo", required=True, help="the pkginfo file")
    put.add_argument("--munki-repo", help="local Munki repo (default: from the config)")
    put.add_argument("--bucket", help="s3://bucket[/prefix] or file:///path; overrides the config, "
                                      "and then no config is read")
    put.add_argument("--endpoint-url", help="S3 endpoint (R2, a test server); overrides the config")
    put.add_argument("--region", help="overrides the config")
    put.add_argument("--multipart-threshold-mb", type=int, help="overrides the config")


def cmd_installer_put(args):
    munki_repo = args.munki_repo
    if args.bucket:
        if not munki_repo:
            raise config_mod.ConfigError("--bucket needs --munki-repo")
        config_mod.check_bucket_url(args.bucket, "--bucket")
        url, endpoint_url, region, threshold = args.bucket, None, None, None
    else:
        config = load_config(args, [munki_repo, os.getcwd()] if munki_repo else None)
        b = config.bucket
        url, endpoint_url, region, threshold = b.url, b.endpoint_url, b.region, b.multipart_threshold_mb
        munki_repo = munki_repo or config.munki_repo_path
    store = open_store(url, args.endpoint_url or endpoint_url, args.region or region,
                       args.multipart_threshold_mb or threshold)
    results = put_installers(args.pkginfo, munki_repo, store, log=log)
    if not results:
        log(f"{args.pkginfo}: no installer_item_location / uninstaller_item_location, nothing to do")
    emit_json(args, {"pkginfo": args.pkginfo, "store": str(store), "results": [r.as_dict() for r in results]})
    return 0


# --- autopkg ----------------------------------------------------------------------

def register_autopkg(sub, p):
    cmds = group(sub, "autopkg", "AutoPkg runs")
    setup = command(cmds, "setup", cmd_autopkg_setup, "write the AutoPkg prefs and add or update the recipe repos",
                    p.config, p.autopkg)
    setup.add_argument("--cache-dir", help="AutoPkg cache (default: kept from the prefs, or ~/Library/AutoPkg/Cache)")
    setup.add_argument("--repo-dir", help="recipe repos (default: kept from the prefs, or "
                                          "~/Library/AutoPkg/RecipeRepos)")

    run = command(cmds, "run", cmd_autopkg_run, "two-pass run; one PR per app and version",
                  p.config, p.autopkg, p.pr, p.notify, p.json)
    run.add_argument("recipes", nargs="*", help="override names, e.g. Firefox.munki (default: every override)")
    run.add_argument("--report", help="write the results as JSON here")
    run.add_argument("--log-dir", help="keep AutoPkg's output and report of each pass here, unmasked: "
                                       "<recipe>/check.log, check.plist, full.log, full.plist")

    seed = command(cmds, "seed-state", cmd_autopkg_seed_state,
                   "one-off: record the download state of recipes whose download is already imported",
                   p.config, p.autopkg, p.pr, p.json)
    seed.add_argument("recipes", nargs="*", help="override names (default: every override)")
    seed.add_argument("--force", action="store_true", help="also recipes that already have state")

    trust = group(cmds, "trust-info", "recipe trust info")
    update = command(trust, "update", cmd_trust_info_update, "update the trust info of overrides, one PR each",
                     p.config, p.autopkg, p.pr)
    update.add_argument("recipes", nargs="+", help="override names, e.g. Firefox.munki")
    verify = command(trust, "verify", cmd_trust_info_verify, "verify the trust info of overrides (default: all)",
                     p.config, p.autopkg)
    verify.add_argument("recipes", nargs="*", help="override names (default: every override)")


def open_autopkg(args):
    from .autopkg import AutoPkg, default_prefs_path
    prefs = args.prefs or default_prefs_path()
    if not os.path.exists(prefs):
        raise RuntimeError(f"{prefs}: no AutoPkg prefs; run `munki-repo-workflow autopkg setup` first")
    return AutoPkg(shlex.split(args.autopkg), prefs, keys=args.key or [])


def cmd_autopkg_setup(args):
    from . import autopkg
    autopkg.setup(load_config(args), args.prefs or autopkg.default_prefs_path(), shlex.split(args.autopkg),
                  args.cache_dir, args.repo_dir, log=log)
    return 0


def cmd_autopkg_run(args):
    from . import autopkg, notify
    from .git import Git
    config = load_config(args)
    ap = open_autopkg(args)
    autopkg.stop_on_signals(ap)
    runner = autopkg.Runner(config, ap, Git(config.root), github(args), log=log, log_dir=args.log_dir,
                            log_groups=os.environ.get("GITHUB_ACTIONS") == "true")
    results = runner.run(args.recipes or None)
    message, markdown = autopkg.summarize(results)
    notify.job_summary(markdown)
    send_slack(config, message, args)
    if args.report:
        with open(args.report, "w") as f:
            f.write(autopkg.run_results_json(results))
    emit_json(args, [r.as_dict() for r in results])
    return 1 if any(r.failed for r in results) else 0


def cmd_autopkg_seed_state(args):
    from . import autopkg, notify
    from .git import Git
    from .github import propose
    config = load_config(args)
    git = Git(config.root)
    ap = open_autopkg(args)
    autopkg.stop_on_signals(ap)
    results, saved = autopkg.seed_state(config, ap, git, args.recipes or None, force=args.force, log=log)
    md = "### Seed download state\n\n" + notify.md_table(
        ["Recipe", "Status", "Detail"], [(r.recipe, r.status, r.error or r.version) for r in results])
    notify.job_summary(md)
    if saved:
        propose(git, github(args), branch="autopkg/seed-download-state", base=git.current_branch(), paths=saved,
                title="Seed the AutoPkg download state",
                body=md + "\n\nOne entry per download already imported, so hosted runners stop downloading "
                          "them on every run.",
                kind="seed-state", key="all", log=log)
    emit_json(args, [r.as_dict() for r in results])
    return 1 if any(r.status == "failed" for r in results) else 0


def cmd_trust_info_update(args):
    from . import autopkg
    from .git import Git
    from .github import propose
    config = load_config(args)
    ap, git = open_autopkg(args), Git(config.root)
    overrides_rel = git.rel(autopkg.Layout(config.root).overrides_dir)
    refuse_if_changed(git, overrides_rel)
    status = 0
    for name in args.recipes:
        _ok, verify_output = autopkg.verify_trust_info(ap, name)
        autopkg.update_trust_info(ap, name)
        paths = sorted(git.changes(overrides_rel))
        if paths and all(autopkg.same_recipe_data(git, p) for p in paths):
            git.discard(paths)  # only reformatted, e.g. keys sorted
            paths = []
        if not paths:
            log(f"{name}: trust info already current")
            continue
        try:
            propose(git, github(args), branch=f"trust-info/{autopkg.branch_slug(name.removesuffix('.munki'))}",
                    base=git.current_branch(), paths=paths, title=f"Update trust info of {name}",
                    body=autopkg.trust_info_body(name, verify_output), kind="trust-info", key=name, log=log)
        except Exception as e:
            git.discard(paths)
            log(f"error: {name}: {e}")
            status = 1
    return status


def cmd_trust_info_verify(args):
    from . import autopkg, notify
    config = load_config(args)
    ap = open_autopkg(args)
    names = args.recipes or list(autopkg.overrides(autopkg.Layout(config.root)))
    failed = []
    for name in names:
        ok, output = autopkg.verify_trust_info(ap, name)
        log(f"{name}: {'OK' if ok else 'FAILED'}")
        if not ok:
            failed.append(name)
            log(output)
    notify.job_summary("### Trust info\n\n" + (
        "\n".join(f"- :x: {n}: run the trust-info workflow, audit the parent recipe changes" for n in failed)
        or f"All {len(names)} overrides verified."))
    return 1 if failed else 0


# --- import -----------------------------------------------------------------------

def register_import(sub, p):
    imp = command(sub, "import", cmd_import, "import an installer by hand: makepkginfo, bucket, PR",
                  p.config, p.pr, p.json)
    imp.add_argument("file", help="the installer (.pkg, .dmg)")
    imp.add_argument("--name", help="item name (default: from makepkginfo)")
    imp.add_argument("--version", help="item version (default: from makepkginfo)")
    imp.add_argument("--subdir", help="folder under pkgs/ and pkgsinfo/ (default: apps/<name>)")
    imp.add_argument("--catalog", help="catalog (default: the config's newest, e.g. testing)")
    imp.add_argument("--team-id", help="require a .pkg signed by this Apple Developer team ID")
    imp.add_argument("--makepkginfo", default=os.environ.get("MAKEPKGINFO", "/usr/local/munki/makepkginfo"),
                     help="makepkginfo command (default: $MAKEPKGINFO or /usr/local/munki/makepkginfo)")
    imp.add_argument("--makepkginfo-arg", action="append", metavar="ARG", help="an option for makepkginfo "
                                                                              "(repeatable)")


def cmd_import(args):
    from . import importer, notify
    from .git import Git
    from .github import propose
    config = load_config(args)
    git = Git(config.root)
    refuse_if_changed(git, os.path.join(git.rel(config.munki_repo_path), "pkgsinfo"))
    if args.team_id:
        importer.check_pkg_signature(args.file, args.team_id)
        log(f"signature: Developer ID team {args.team_id}")
    path, data, results = importer.import_installer(
        config, store_from_config(config.bucket), args.file, name=args.name, version=args.version,
        subdir=args.subdir, catalog=args.catalog, extra_args=args.makepkginfo_arg or [],
        makepkginfo=args.makepkginfo, log=log)
    name, version = data["name"], str(data["version"])
    rows = [("Catalogs", ", ".join(data["catalogs"]))]
    rows += [("Installer", f"`pkgs/{r.location}` ({r.status})") for r in results]
    rows += [("SHA-256", f"`{data.get('installer_item_hash', '')}`")]
    if args.team_id:
        rows.append(("Signed by", f"Developer ID team `{args.team_id}`"))
    body = f"**{name} {version}**, imported from `{os.path.basename(args.file)}`.\n\n" + notify.md_table(["", ""], rows)
    pr = propose(git, github(args), branch=f"import/{name}-{version}".replace(" ", "-"), base=git.current_branch(),
                 paths=[git.rel(path)], title=f"Import {name} {version}", body=body, kind="import", key=name,
                 version=version, log=log)
    notify.job_summary("### Import\n\n" + body)
    emit_json(args, {"pkginfo": git.rel(path), "name": name, "version": version,
                     "pr": pr["number"] if pr else None, "results": [r.as_dict() for r in results]})
    return 0


# --- catalogs ---------------------------------------------------------------------

def register_catalogs(sub, p):
    cmds = group(sub, "catalogs", "catalogs")
    command(cmds, "build", cmd_catalogs_build, "build catalogs/ from pkgsinfo, like makecatalogs -s", p.config)
    publish = command(cmds, "publish", cmd_catalogs_publish,
                      "build, check every installer against the bucket, upload catalogs/, icons/ and "
                      "client_resources/, sync Zentral", p.config, p.dry_run, p.notify, p.json)
    publish.add_argument("--no-sync", action="store_true", help="don't ask Zentral to sync")
    publish.add_argument("--no-inventory-check", action="store_true", help="publish even if installers are missing")


def cmd_catalogs_build(args):
    from . import catalogs
    catalogs.build(load_config(args).munki_repo_path, log=log)
    return 0


def cmd_catalogs_publish(args):
    from . import catalogs, notify
    from . import pkginfo as pi
    config = load_config(args)
    store = store_from_config(config.bucket)
    warnings = catalogs.build(config.munki_repo_path, log=log)
    if not args.no_inventory_check:
        items = list(pi.iter_pkgsinfo(config.munki_repo_path))
        problems = [str(p) for p in catalogs.check_inventory(items, store.objects("pkgs/"))]
        for problem in problems:
            log(f"error: {problem}")
        if problems:
            send_slack(config, notify.slack_message(":x: Munki repo not published",
                                                    [f"{len(problems)} installer problems"], ok=False,
                                                    sections=[("Problems", problems[:20])]), args)
            notify.job_summary("### Publish\n\nNot published:\n\n" + "\n".join(f"- {p}" for p in problems))
            return 1
        log(f"inventory: {len(items)} pkginfo checked against the bucket")
    result = catalogs.upload_tree(config.munki_repo_path, store, dry_run=args.dry_run, log=log)
    log(f"uploaded {len(result.uploaded)}, unchanged {result.unchanged}")
    for key in result.stale:
        log(f"note: {key} is only in the bucket (not deleted)")
    sync = None
    if config.zentral and not args.no_sync and not args.dry_run:
        token = os.environ.get(config.zentral.api_token_secret)
        if token:
            sync = catalogs.zentral_sync(config.zentral.fqdn, config.zentral.repository_id, token, log=log)
        else:
            sync = {"status": "FAILURE", "summary": f"${config.zentral.api_token_secret} is not set"}
        log(f"Zentral sync: {sync['status']}: {sync['summary']}")
    ok = sync is None or sync["status"] in ("SUCCESS", "SKIPPED")
    lines = [f"{len(result.uploaded)} files uploaded, {result.unchanged} unchanged"]
    if result.emptied:
        lines.append(f"{len(result.emptied)} catalogs emptied: {', '.join(result.emptied)}")
    if sync:
        lines += [f"Zentral sync: {sync['status']}", sync["summary"]]
    if not args.dry_run:
        send_slack(config, notify.slack_message(f"{':white_check_mark:' if ok else ':x:'} Munki repo published",
                                                lines, ok=ok, sections=[("Warnings", warnings[:20])]), args)
    notify.job_summary("### Publish\n\n" + "\n".join(f"- {line}" for line in lines))
    emit_json(args, {"uploaded": result.uploaded, "unchanged": result.unchanged, "emptied": result.emptied,
                     "stale": result.stale, "sync": sync, "warnings": warnings})
    return 0 if ok else 1


# --- check ------------------------------------------------------------------------

def register_check(sub, p):
    check = command(sub, "check", cmd_check, "PR checks: pkginfo, catalogs, shards, installers in the bucket, "
                                            "download state", p.config, p.json)
    check.add_argument("--no-bucket", action="store_true", help="skip the bucket checks (no credentials)")


def cmd_check(args):
    from . import autopkg, check, notify
    config = load_config(args)
    store = None if args.no_bucket else store_from_config(config.bucket)
    problems, warnings = check.check_repo(config, store, autopkg.Layout(config.root).state_dir, log=log)
    for w in warnings:
        log(f"warning: {w}")
    for problem in problems:
        log(f"error: {problem}")
    log(f"check: {len(problems)} problems, {len(warnings)} warnings")
    md = "### Check\n\n" + ("\n".join(f"- :x: {p}" for p in problems) or "No problems.")
    if warnings:
        md += "\n\n" + "\n".join(f"- {w}" for w in warnings)
    notify.job_summary(md)
    emit_json(args, {"problems": problems, "warnings": warnings})
    return 1 if problems else 0


# --- lifecycle --------------------------------------------------------------------

def register_lifecycle(sub, p):
    lc = command(sub, "lifecycle", cmd_lifecycle, "promote, roll out and prune pkgsinfo; clean the download state",
                 p.config, p.dry_run, p.pr, p.notify, p.json)
    lc.add_argument("--pr", action="store_true", help="commit the changes on lifecycle/<date> and open a PR")
    lc.add_argument("--now", help="ISO date-time to run as (tests, replays)")


def cmd_lifecycle(args):
    from . import autopkg, lifecycle, notify
    from .git import Git
    from .github import propose
    config = load_config(args)
    now = datetime.datetime.fromisoformat(args.now) if args.now else datetime.datetime.now(datetime.UTC)
    if now.utcoffset() is None:
        now = now.replace(tzinfo=datetime.UTC)
    if args.pr:
        git = Git(config.root)
        areas = [os.path.join(git.rel(config.munki_repo_path), "pkgsinfo"),
                 git.rel(autopkg.Layout(config.root).state_dir)]
        refuse_if_changed(git, *areas)
    result = lifecycle.run(config, now=now, dry_run=args.dry_run, log=log)
    for w in result.warnings:
        log(f"warning: {w}")
    body = lifecycle.pr_body(result, config.root)
    notify.job_summary("### Lifecycle\n\n" + body)
    emit_json(args, {"changes": [c.__dict__ for c in result.changes], "warnings": result.warnings,
                     "state_deleted": result.state_deleted})
    if not args.pr or args.dry_run:
        return 0
    paths = sorted(git.changes(*areas))
    if not paths:
        log("nothing to change")
        return 0
    day = now.strftime("%Y-%m-%d")
    pr = propose(git, github(args), branch=f"lifecycle/{day}", base=git.current_branch(), paths=paths,
                 title=f"Lifecycle {day}", body=body, kind="lifecycle", key="lifecycle", log=log)
    if pr:
        send_slack(config, notify.slack_message(
            f":recycle: Lifecycle PR #{pr['number']}",
            [f"{len(result.edited)} pkginfo changes, {len(result.state_deleted)} download-state entries removed",
             pr.get("html_url", "")]), args)
    return 0


# --- prune ------------------------------------------------------------------------

def register_prune(sub, p):
    prune = command(sub, "prune", cmd_prune, "delete installers no pkginfo on main or an open PR references",
                    p.config, p.dry_run, p.notify, p.json)
    prune.add_argument("--ref", action="append", help="git refs to read instead of origin/main + open PRs "
                                                      "(the first is the default branch)")
    prune.add_argument("--default-branch", default="main", help="default: main")
    prune.add_argument("--no-open-prs", action="store_true", help="only the default branch (no GitHub token)")
    prune.add_argument("--grace-days", type=at_least_1, help="overrides the config")
    prune.add_argument("--max-deletes", type=at_least_1, help="overrides the config")
    prune.add_argument("--now", type=utc_datetime, help="ISO date-time to run as (tests, replays, rehearsals)")


def at_least_1(value):
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, not {n}")
    return n


def utc_datetime(value):
    """An ISO date-time; UTC when it has no offset (bucket times are UTC)."""
    t = datetime.datetime.fromisoformat(value)
    return t if t.tzinfo else t.replace(tzinfo=datetime.UTC)


def cmd_prune(args):
    from . import notify, prune
    from .git import Git
    from .github import GitHub
    config = load_config(args)
    git = Git(config.root)
    refs = list(args.ref or [])
    if not refs:
        branch = args.default_branch
        git.fetch(f"+refs/heads/{branch}:refs/remotes/origin/{branch}")
        refs = [f"refs/remotes/origin/{branch}"]
        if not args.no_open_prs:
            shas = [pr["head"]["sha"] for pr in GitHub.from_env(required=True).open_pulls()]
            if shas:
                git.fetch(*shas)
            refs += shas
    pkgsinfo_path = os.path.join(git.rel(config.munki_repo_path), "pkgsinfo")
    result = prune.prune(git, store_from_config(config.bucket), pkgsinfo_path, refs,
                         config.prune.grace_days if args.grace_days is None else args.grace_days,
                         config.prune.max_deletes if args.max_deletes is None else args.max_deletes,
                         dry_run=args.dry_run, now=args.now, log=log)
    notify.job_summary(prune.report(result, args.dry_run))
    if not args.dry_run and (result.deleted or result.errors):
        send_slack(config, notify.slack_message(
            ":wastebasket: Munki bucket pruned", [f"{len(result.deleted)} installers deleted"],
            ok=not result.errors, sections=[("Not deleted", [f"{k}: {e}" for k, e in result.errors.items()])]), args)
    emit_json(args, {"refs": result.refs, "candidates": [o.key for o in result.candidates],
                     "in_grace": [o.key for o in result.in_grace], "missing": result.missing,
                     "deleted": result.deleted, "errors": result.errors})
    return 1 if result.errors else 0


# --- bucket -----------------------------------------------------------------------

def register_bucket(sub, p):
    cmds = group(sub, "bucket", "the bucket's own settings (admins)")
    init = command(cmds, "init", cmd_bucket_init,
                   "abort unfinished uploads under pkgs/, block public access, report versioning",
                   p.config, p.dry_run)
    init.add_argument("--abort-days", type=int, default=7, help="days before an unfinished upload is aborted")


def cmd_bucket_init(args):
    from . import bucket
    from .store import S3Store
    store = store_from_config(load_config(args).bucket)
    if not isinstance(store, S3Store):
        log(f"{store}: a folder, nothing to set up")
        return 0
    for line in bucket.init(store, abort_days=args.abort_days, dry_run=args.dry_run).lines:
        log(line)
    return 0


# --- paths ------------------------------------------------------------------------

def register_paths(sub, p):
    command(sub, "paths", cmd_paths, "print the paths this install ships, as JSON")


def cmd_paths(args):
    print(json.dumps({"autopkg_recipes": autopkg_recipes_dir()}, indent=2))
    return 0


# --- the parser -------------------------------------------------------------------

REGISTRARS = (register_config, register_installer, register_autopkg, register_import, register_catalogs,
              register_check, register_lifecycle, register_prune, register_bucket, register_paths)


def build_parser():
    parser = argparse.ArgumentParser(prog="munki-repo-workflow", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    parents = Parents()
    for register in REGISTRARS:
        register(sub, parents)
    return parser


def main(argv=None):
    from .autopkg import AutoPkgError
    from .catalogs import CatalogError
    from .git import GitError
    from .github import GitHubError
    from .importer import ImporterError
    from .prune import PruneError

    args = build_parser().parse_args(argv)
    try:
        status = args.func(args)
    except (config_mod.ConfigError, InstallerError, StoreError, AutoPkgError, CatalogError, GitError, GitHubError,
            ImporterError, PruneError, RuntimeError) as e:
        log(f"error: {e}")
        status = 1
    except Exception as e:
        # botocore's own errors (no credentials, endpoint unreachable, …): no traceback
        if not type(e).__module__.startswith("botocore"):
            raise
        log(f"error: {e}")
        status = 1
    sys.exit(status)
