"""munki-repo-workflow: one command per job.

    munki-repo-workflow config check                 # validate munki-repo-workflow.toml
    munki-repo-workflow installer put --pkginfo P    # what the S3Uploader AutoPkg processor runs

Human-readable progress goes to stderr; --json results go to stdout.
Exit status: 0 on success, 1 on failure.
"""

# Layout: the options several commands share are argparse parent parsers,
# defined once (Parents). Each command group has a register_<group> function
# next to its handlers; build_parser calls them in the order of REGISTRARS.

import argparse
import json
import os
import sys

from . import __version__, autopkg_recipes_dir
from . import config as config_mod
from .installer import InstallerError, put_installers
from .store import StoreError, open_store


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


# --- paths ------------------------------------------------------------------------

def register_paths(sub, p):
    command(sub, "paths", cmd_paths, "print the paths this install ships, as JSON")


def cmd_paths(args):
    print(json.dumps({"autopkg_recipes": autopkg_recipes_dir()}, indent=2))
    return 0


# --- the parser -------------------------------------------------------------------

REGISTRARS = (register_config, register_installer, register_paths)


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
    args = build_parser().parse_args(argv)
    try:
        status = args.func(args)
    except (config_mod.ConfigError, InstallerError, StoreError, RuntimeError) as e:
        log(f"error: {e}")
        status = 1
    except Exception as e:
        # botocore's own errors (no credentials, endpoint unreachable, …): no traceback
        if not type(e).__module__.startswith("botocore"):
            raise
        log(f"error: {e}")
        status = 1
    sys.exit(status)
