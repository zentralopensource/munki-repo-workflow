"""git, run as a command in the customer repo's checkout."""

import os
import subprocess


class GitError(Exception):
    pass


class Git:
    def __init__(self, path):
        self.path = os.fspath(path)
        self.root = self.run("rev-parse", "--show-toplevel").strip()

    def run(self, *args, check=True, input=None):
        p = subprocess.run(["git", "-C", self.path, *args], capture_output=True, text=True, input=input)
        if check and p.returncode != 0:
            raise GitError(f"git {' '.join(args)}: {(p.stderr or p.stdout).strip()}")
        return p.stdout

    def ok(self, *args):
        return subprocess.run(["git", "-C", self.path, *args], capture_output=True).returncode == 0

    def rel(self, path):
        """A path relative to the repo root."""
        return os.path.relpath(os.path.realpath(path), os.path.realpath(self.root))

    def current_branch(self):
        return self.run("rev-parse", "--abbrev-ref", "HEAD").strip()

    def head(self):
        return self.run("rev-parse", "HEAD").strip()

    def changes(self, *paths):
        """Paths (relative to the root) that differ from HEAD, untracked included."""
        out = self.run("status", "--porcelain", "-z", "-uall", "--", *paths)
        found, entries = set(), out.split("\0")
        i = 0
        while i < len(entries):
            entry = entries[i]
            if len(entry) > 3:
                found.add(entry[3:])
                if entry[0] in "RC":  # a rename is followed by its source
                    i += 1
            i += 1
        return found

    def is_tracked(self, rel):
        return self.ok("ls-files", "--error-unmatch", "--", rel)

    def discard(self, rels):
        """Undo changes to these paths: tracked files back to HEAD, new files deleted."""
        for rel in sorted(rels):
            if self.is_tracked(rel):
                self.run("checkout", "HEAD", "--", rel)
            else:
                path = os.path.join(self.root, rel)
                if os.path.isfile(path) or os.path.islink(path):
                    os.unlink(path)

    def commit_on_branch(self, branch, paths, message, base=None):
        """Commit these paths on `branch`, made (or remade) from `base` (default:
        the current HEAD), then switch back. The working tree keeps nothing."""
        back = self.current_branch()
        start = base or "HEAD"
        self.run("checkout", "-q", "-B", branch, start)
        try:
            self.run("add", "-A", "--", *paths)
            self.run("-c", "user.name=" + self.author_name(), "-c", "user.email=" + self.author_email(),
                     "commit", "-q", "-m", message)
        finally:
            self.run("checkout", "-q", back)
        return self.run("rev-parse", branch).strip()

    def author_name(self):
        return os.environ.get("GIT_AUTHOR_NAME") or self._config("user.name") or "munki-repo-workflow"

    def author_email(self):
        return (os.environ.get("GIT_AUTHOR_EMAIL") or self._config("user.email")
                or "munki-repo-workflow@users.noreply.github.com")

    def _config(self, key):
        p = subprocess.run(["git", "-C", self.path, "config", "--get", key], capture_output=True, text=True)
        return p.stdout.strip()

    def push(self, branch, remote="origin"):
        # A branch is ours alone (one per app and version): a re-run replaces it.
        self.run("push", "--force", remote, f"refs/heads/{branch}:refs/heads/{branch}")

    def delete_remote_branch(self, branch, remote="origin"):
        self.run("push", remote, "--delete", branch, check=False)

    def fetch(self, *refs, remote="origin"):
        self.run("fetch", "-q", "--no-tags", remote, *refs)

    def ls_tree(self, ref, path):
        """Blob ids and paths of the files under path at ref."""
        out = self.run("ls-tree", "-r", "-z", ref, "--", path)
        found = []
        for line in out.split("\0"):
            if line:
                meta, name = line.split("\t", 1)
                _mode, kind, blob = meta.split()
                if kind == "blob":
                    found.append((blob, name))
        return found

    def read_blobs(self, blobs):
        """{blob id: bytes} through one `git cat-file --batch`."""
        blobs = list(dict.fromkeys(blobs))
        if not blobs:
            return {}
        p = subprocess.run(["git", "-C", self.path, "cat-file", "--batch"], capture_output=True,
                           input="".join(b + "\n" for b in blobs).encode())
        if p.returncode != 0:
            raise GitError(f"git cat-file --batch: {p.stderr.decode().strip()}")
        out, pos, found = p.stdout, 0, {}
        for blob in blobs:
            end = out.index(b"\n", pos)
            header = out[pos:end].decode().split()
            if header[-1] == "missing":
                raise GitError(f"git object {blob} is missing")
            size = int(header[2])
            found[blob] = out[end + 1:end + 1 + size]
            pos = end + 1 + size + 1
        return found
