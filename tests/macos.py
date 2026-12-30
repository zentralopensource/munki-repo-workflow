"""The real macOS tools the tests run, and what they need around them.

- which tools are installed (tests mark what they need with
  `@pytest.mark.requires("autopkg", "munki")`; see conftest.py)
- `Vendor`: a vendor's download server on 127.0.0.1, with ETags,
  Last-Modified and 304s, like the web servers AutoPkg downloads from
- `Installers`: real installers, built with pkgbuild and hdiutil
- `autopkg_python`: a script run in AutoPkg's own Python, with the real
  autopkglib importable
"""

import email.utils
import hashlib
import http.server
import os
import plistlib
import shutil
import subprocess
import sys
import threading
import time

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


# --- the vendor ------------------------------------------------------------------

class Vendor:
    """Serves the files a test publishes, as a vendor's web server would:
    ETag and Last-Modified on every answer, 304 to a matching If-None-Match
    (or, without one, If-Modified-Since). Every request is logged."""

    def __init__(self):
        self.files = {}  # name: (data, etag, last_modified)
        self.forced = {}  # name: status
        self.requests = []  # (method, name, status, bytes sent)
        self._published = 0
        vendor = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                vendor._answer(self, body=True)

            def do_HEAD(self):
                vendor._answer(self, body=False)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def url(self, name):
        return f"http://127.0.0.1:{self.server.server_port}/{name}"

    def publish(self, name, data):
        self._published += 1
        etag = f'"{hashlib.sha256(data).hexdigest()[:12]}-{self._published}"'
        # an hour ago, one second later on each publish: Last-Modified always moves forward
        last_modified = email.utils.formatdate(time.time() - 3600 + self._published, usegmt=True)
        self.files[name] = (data, etag, last_modified)
        self.forced.pop(name, None)

    def touch(self, name):
        """The vendor republishes the same bytes: new ETag, new Last-Modified."""
        self.publish(name, self.files[name][0])

    def fail(self, name, status=500):
        self.forced[name] = status

    def mark(self):
        """A position in the request log, for `downloads(since=…)`."""
        return len(self.requests)

    def answers(self, name, since=0):
        """The statuses of the GETs for `name`, e.g. [200, 304]."""
        return [r[2] for r in self.requests[since:] if r[0] == "GET" and r[1] == name]

    def bytes_sent(self, since=0):
        return sum(r[3] for r in self.requests[since:])

    def _answer(self, h, body):
        name = h.path.split("?", 1)[0].lstrip("/")
        status, data, headers = 200, b"", {}
        if name in self.forced:
            status = self.forced[name]
        elif name not in self.files:
            status = 404
        else:
            data, etag, last_modified = self.files[name]
            headers = {"ETag": etag, "Last-Modified": last_modified}
            if self._not_modified(h.headers, etag, last_modified):
                status, data = 304, b""
        h.send_response(status)
        for key, value in headers.items():
            h.send_header(key, value)
        if status != 304:
            h.send_header("Content-Type", "application/octet-stream")
            h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        sent = len(data) if body and status == 200 else 0
        if sent:
            h.wfile.write(data)
        self.requests.append((h.command, name, status, sent))

    @staticmethod
    def _not_modified(headers, etag, last_modified):
        if headers.get("If-None-Match") is not None:  # takes precedence (RFC 9110)
            tags = [t.strip().removeprefix("W/") for t in headers["If-None-Match"].split(",")]
            return etag in tags or "*" in tags
        if headers.get("If-Modified-Since"):
            try:
                since = email.utils.parsedate_to_datetime(headers["If-Modified-Since"])
            except (TypeError, ValueError):
                return False
            return email.utils.parsedate_to_datetime(last_modified) <= since
        return False

    def close(self):
        self.server.shutdown()
        self.server.server_close()


# --- real installers -----------------------------------------------------------------

def _run(cmd, attempts=1):
    for attempt in range(attempts):
        p = subprocess.run([str(c) for c in cmd], capture_output=True, text=True)
        if p.returncode == 0:
            return p
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"{cmd[0]} failed: {(p.stderr or p.stdout).strip()}")


class Installers:
    """Installers built once per test session, so the same name and version
    is always the same bytes."""

    def __init__(self, folder):
        self.folder = folder
        self.built = {}

    def pkg(self, name, version):
        """A flat package (pkgbuild) installing one small file."""
        key = ("pkg", name, version)
        if key not in self.built:
            root = self.folder / f"root-{name}-{version}"
            payload = root / "usr" / "local" / name.lower()
            payload.mkdir(parents=True)
            (payload / "VERSION").write_text(version + "\n")
            out = self.folder / f"{name}-{version}.pkg"
            _run(["pkgbuild", "--quiet", "--root", root, "--identifier", f"com.example.{name.lower()}",
                  "--version", version, "--install-location", "/", out])
            self.built[key] = out
        return self.built[key]

    def app_dmg(self, name, version, icon=False):
        """A disk image (hdiutil) holding a minimal application bundle, with
        an icon (Calculator's) for MunkiImporter's extract_icon if asked."""
        key = ("dmg", name, version, icon)
        if key not in self.built:
            stem = f"{name}-{version}{'-icon' if icon else ''}"
            src = self.folder / f"src-{stem}"
            contents = src / f"{name}.app" / "Contents"
            (contents / "MacOS").mkdir(parents=True)
            executable = contents / "MacOS" / name
            executable.write_text("#!/bin/sh\nexit 0\n")
            executable.chmod(0o755)
            info = {
                "CFBundleExecutable": name, "CFBundleIdentifier": f"com.example.{name.lower()}",
                "CFBundleName": name, "CFBundlePackageType": "APPL",
                "CFBundleShortVersionString": version, "CFBundleVersion": version,
                "LSMinimumSystemVersion": "13.0"}
            if icon:
                (contents / "Resources").mkdir()
                shutil.copy("/System/Applications/Calculator.app/Contents/Resources/AppIcon.icns",
                            contents / "Resources" / "AppIcon.icns")
                info["CFBundleIconFile"] = "AppIcon"
            (contents / "Info.plist").write_bytes(plistlib.dumps(info))
            out = self.folder / f"{stem}.dmg"
            # hosted runners sometimes answer "Resource busy" on the first try
            _run(["hdiutil", "create", "-quiet", "-srcfolder", src, "-volname", name, "-format", "UDZO", "-ov",
                  out], attempts=3)
            self.built[key] = out
        return self.built[key]


# --- AutoPkg's own Python ------------------------------------------------------------------

def autopkg_python(script, *args):
    """Run `script` in AutoPkg's Python, where `import autopkglib` finds the
    installed AutoPkg's own module."""
    autopkg_dir = os.path.dirname(os.path.realpath(AUTOPKG))
    prelude = f"import sys; sys.path.insert(0, {autopkg_dir!r})\n"
    return subprocess.run([AUTOPKG_PYTHON, "-c", prelude + script, *map(str, args)], capture_output=True, text=True)
