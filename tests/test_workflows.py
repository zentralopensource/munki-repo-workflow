"""The GitHub workflows: pinned actions, the library from the workflow's own
commit, one concurrency group for every job that writes to the bucket."""

import os
import re
import subprocess

import pytest
import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKFLOWS = os.path.join(ROOT, ".github", "workflows")
REUSABLE = ["autopkg", "check", "import", "lifecycle", "prune", "publish", "trust-info"]
WRITES_BUCKET = {"autopkg", "import", "prune", "publish"}


def load(name):
    with open(os.path.join(WORKFLOWS, f"{name}.yml")) as f:
        return yaml.safe_load(f)


def steps(workflow):
    for job in workflow["jobs"].values():
        yield from job.get("steps", [])


@pytest.mark.parametrize("name", sorted(f[:-4] for f in os.listdir(WORKFLOWS) if f.endswith(".yml")))
def test_actions_are_pinned(name):
    for step in steps(load(name)):
        if "uses" in step:
            assert re.match(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$", step["uses"]), step["uses"]
    with open(os.path.join(WORKFLOWS, f"{name}.yml")) as f:
        for line in f:
            if "uses:" in line:
                assert re.search(r"@[0-9a-f]{40}\s+# v\d", line), line  # the tag, as a comment


@pytest.mark.parametrize("name", REUSABLE)
def test_reusable_workflow(name):
    wf = load(name)
    on = wf[True] if True in wf else wf["on"]  # YAML 1.1 reads `on` as true
    assert list(on) == ["workflow_call"]
    assert wf["permissions"] == {"contents": "read"}
    [job] = wf["jobs"].values()
    lib = [s for s in job["steps"] if s.get("name") == "Check out munki-repo-workflow"]
    assert lib and lib[0]["with"] == {"repository": "${{ job.workflow_repository }}", "ref": "${{ job.workflow_sha }}",
                                      "path": "munki-repo-workflow", "persist-credentials": False}
    install = [s for s in job["steps"] if s.get("name") == "Install munki-repo-workflow"]
    assert "uv sync --locked --no-dev --no-editable" in install[0]["run"]
    if name in WRITES_BUCKET:
        assert job["concurrency"] == {"group": "munki-repo-workflow-${{ github.repository }}",
                                      "cancel-in-progress": False}
    for step in job["steps"]:
        for value in (step.get("run") or "",):
            # inputs reach scripts through env, never pasted into the script
            assert "${{ inputs." not in value and "${{ secrets." not in value, step


def test_scripts_are_executable_and_parse():
    scripts = os.path.join(ROOT, "workflow-scripts")
    for name in os.listdir(scripts):
        path = os.path.join(scripts, name)
        assert os.access(path, os.X_OK), name
        subprocess.run(["bash", "-n", path], check=True)
