#!/usr/local/autopkg/python
"""S3Uploader: store the installer MunkiImporter just imported in the bucket.

Run as a post-processor after any .munki recipe:

    autopkg run --post com.zentral.autopkg.SharedProcessors/S3Uploader Firefox.munki

A shim: it runs `munki-repo-workflow installer put` (the library's CLI, in
its own venv, so AutoPkg's Python needs no boto3). That command stores the
installer under pkgs/<dir>/<sha256>/<file> with a create-only write,
rewrites the pkginfo's location and deletes the local copy. A non-zero exit
raises ProcessorError, so the recipe fails and no PR is opened.

Settings, from AutoPkg prefs or -k (a --post step gets no Arguments):

- MUNKI_REPO_WORKFLOW_CLI: the command, default `munki-repo-workflow`.
  Split like a shell command line, e.g. "/path/to/python -m munki_repo_workflow".
- MUNKI_REPO_WORKFLOW_CONFIG: path to munki-repo-workflow.toml. Default: the
  CLI looks for it from MUNKI_REPO and the current folder up.
"""

import json
import shlex
import subprocess

from autopkglib import Processor, ProcessorError

__all__ = ["S3Uploader"]


class S3Uploader(Processor):
    """Stores the installer MunkiImporter just imported in the bucket under a
    SHA-256 key, rewrites the pkginfo location, and deletes the local copy."""

    description = __doc__
    input_variables = {
        "MUNKI_REPO_WORKFLOW_CLI": {
            "required": False,
            "default": "munki-repo-workflow",
            "description": "The munki-repo-workflow command (split like a shell command line).",
        },
        "MUNKI_REPO_WORKFLOW_CONFIG": {
            "required": False,
            "description": "Path to munki-repo-workflow.toml. Default: found by the CLI.",
        },
        "MUNKI_REPO": {"required": True, "description": "Local Munki repo."},
        "munki_repo_changed": {
            "required": False,
            "description": "Set by MunkiImporter. Nothing to do unless true.",
        },
        "pkginfo_repo_path": {
            "required": False,
            "description": "Set by MunkiImporter: the pkginfo it wrote.",
        },
    }
    output_variables = {
        "s3_uploader_summary_result": {"description": "What was stored where."},
    }

    def main(self):
        if not self.env.get("munki_repo_changed"):
            self.output("Nothing imported, nothing to upload.")
            return
        pkginfo_path = self.env.get("pkginfo_repo_path")
        if not pkginfo_path:
            raise ProcessorError("munki_repo_changed is set but pkginfo_repo_path is not")
        cmd = shlex.split(self.env.get("MUNKI_REPO_WORKFLOW_CLI") or "munki-repo-workflow")
        cmd += ["installer", "put", "--pkginfo", pkginfo_path, "--munki-repo", self.env["MUNKI_REPO"], "--json"]
        if self.env.get("MUNKI_REPO_WORKFLOW_CONFIG"):
            cmd += ["--config", self.env["MUNKI_REPO_WORKFLOW_CONFIG"]]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True)
        except OSError as e:
            raise ProcessorError(f"cannot run {cmd[0]}: {e}") from e
        for line in p.stderr.splitlines():
            self.output(line)
        if p.returncode != 0:
            last = p.stderr.strip().splitlines()[-1:] or [f"exit status {p.returncode}"]
            raise ProcessorError(f"munki-repo-workflow installer put failed: {last[0]}")
        try:
            results = json.loads(p.stdout)["results"]
        except (ValueError, KeyError) as e:
            raise ProcessorError(f"unexpected output from munki-repo-workflow: {e}") from e

        handled = {r["location_key"]: r for r in results if r["status"] != "no local file"}
        if not handled:
            return
        if isinstance(self.env.get("munki_info"), dict):
            for location_key, r in handled.items():
                self.env["munki_info"][location_key] = r["location"]
        main = handled.get("installer_item_location") or next(iter(handled.values()))
        row = {
            "name": self.env.get("munki_info", {}).get("name", ""),
            "version": self.env.get("munki_info", {}).get("version", ""),
            "location": main["location"],
            "status": main["status"],
        }
        if "uninstaller_item_location" in handled:
            row["uninstaller_location"] = handled["uninstaller_item_location"]["location"]
        self.env["s3_uploader_summary_result"] = {
            "summary_text": "The following installers were stored in the bucket:",
            "report_fields": list(row),
            "data": row,
        }


if __name__ == "__main__":
    PROCESSOR = S3Uploader()
    PROCESSOR.execute_shell()
