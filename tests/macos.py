"""The real macOS tools the tests run, and what they need around them.

- which tools are installed (tests mark what they need with
  `@pytest.mark.requires("autopkg", "munki")`; see conftest.py)
- `autopkg_python`: a script run in AutoPkg's own Python, with the real
  autopkglib importable
"""

import os
import subprocess
import sys

AUTOPKG = "/usr/local/bin/autopkg"
AUTOPKG_PYTHON = "/usr/local/autopkg/python"
MAKEPKGINFO = "/usr/local/munki/makepkginfo"
MAKECATALOGS = "/usr/local/munki/makecatalogs"
REQUIRE_ENV = "MUNKI_REPO_WORKFLOW_REQUIRE_TOOLS"  # set in CI: a missing tool fails, never skips

TOOL_PATHS = {"macos": [], "autopkg": [AUTOPKG, AUTOPKG_PYTHON], "munki": [MAKEPKGINFO, MAKECATALOGS]}


def missing(tool):
    """Why `tool` can't run here, or ""."""
    if sys.platform != "darwin":
        return "macOS only"
    absent = [p for p in TOOL_PATHS[tool] if not os.path.exists(p)]
    return f"{', '.join(absent)} not installed" if absent else ""


# --- AutoPkg's own Python ------------------------------------------------------------------

def autopkg_python(script, *args):
    """Run `script` in AutoPkg's Python, where `import autopkglib` finds the
    installed AutoPkg's own module."""
    autopkg_dir = os.path.dirname(os.path.realpath(AUTOPKG))
    prelude = f"import sys; sys.path.insert(0, {autopkg_dir!r})\n"
    return subprocess.run([AUTOPKG_PYTHON, "-c", prelude + script, *map(str, args)], capture_output=True, text=True)
