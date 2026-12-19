"""The GitHub REST API, just what the jobs need: pull requests and comments.

The token comes from GITHUB_TOKEN (in the workflows, a GitHub App token, so
the PRs it opens start the check workflow), the repo from
GITHUB_REPOSITORY, the API from GITHUB_API_URL.

Every PR a job opens carries a marker in its body, an HTML comment:

    <!-- com.zentral.munki.pr kind=autopkg key=local.munki.Firefox version=146.0 -->

Jobs find their own open PRs by kind and key (the recipe identifier, the
item name), never by branch name.
"""

import json
import os
import re
import urllib.error
import urllib.request

MARKER = "com.zentral.munki.pr"
_MARKER = re.compile(r"<!-- " + re.escape(MARKER) + r" ([^>]*?) -->")


class GitHubError(Exception):
    pass


def marker(**fields):
    return f"<!-- {MARKER} " + " ".join(f"{k}={v}" for k, v in fields.items()) + " -->"


def parse_marker(body):
    m = _MARKER.search(body or "")
    if not m:
        return None
    return dict(f.split("=", 1) for f in m.group(1).split() if "=" in f)


class GitHub:
    def __init__(self, repo, token, api_url="https://api.github.com", opener=None):
        self.repo = repo
        self.token = token
        self.api_url = api_url.rstrip("/")
        self.opener = opener or urllib.request.urlopen

    @classmethod
    def from_env(cls, required=True):
        token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
        if not (token and repo):
            if required:
                raise GitHubError("GITHUB_TOKEN and GITHUB_REPOSITORY must be set")
            return None
        return cls(repo, token, os.environ.get("GITHUB_API_URL", "https://api.github.com"))

    def request(self, method, path, body=None):
        url = path if path.startswith("https://") else f"{self.api_url}/repos/{self.repo}{path}"
        req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None)
        req.add_header("Authorization", f"Bearer {self.token}")
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        if body is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with self.opener(req, timeout=60) as r:
                data = r.read()
                link = r.headers.get("Link", "") if r.headers else ""
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:500]
            raise GitHubError(f"{method} {path}: HTTP {e.code} {detail}") from None
        except urllib.error.URLError as e:
            raise GitHubError(f"{method} {path}: {e.reason}") from None
        return (json.loads(data) if data else None), link

    def _pages(self, path):
        sep = "&" if "?" in path else "?"
        url, items = f"{path}{sep}per_page=100", []
        while url:
            page, link = self.request("GET", url)
            items.extend(page)
            m = re.search(r'<([^>]+)>;\s*rel="next"', link or "")
            url = m.group(1) if m else None
        return items

    def open_pulls(self):
        return self._pages("/pulls?state=open")

    def find_pulls(self, kind, key=None):
        """Open PRs whose marker has this kind (and key)."""
        found = []
        for pr in self.open_pulls():
            fields = parse_marker(pr.get("body"))
            if fields and fields.get("kind") == kind and (key is None or fields.get("key") == key):
                found.append((pr, fields))
        return found

    def create_pull(self, head, base, title, body):
        pr, _ = self.request("POST", "/pulls", {"head": head, "base": base, "title": title, "body": body,
                                                "maintainer_can_modify": True})
        return pr

    def update_pull(self, number, **fields):
        pr, _ = self.request("PATCH", f"/pulls/{number}", fields)
        return pr

    def comment(self, number, body):
        self.request("POST", f"/issues/{number}/comments", {"body": body})

    def close_pull(self, number, comment=None):
        if comment:
            self.comment(number, comment)
        return self.update_pull(number, state="closed")


def propose(git, gh, *, branch, base, paths, title, body, kind, key, version="", supersede=True, log=print):
    """Commit `paths` on `branch` from `base`, push it, and open or update its PR.

    With supersede, older open PRs of the same kind and key (another version
    of the same app) are closed with a comment pointing at the new one, and
    their branches deleted. Returns the PR (None without GitHub).
    """
    full_body = body.rstrip() + "\n\n" + marker(kind=kind, key=key, **({"version": version} if version else {}))
    git.commit_on_branch(branch, paths, title, base=base)
    if gh is None:
        log(f"  committed on {branch} (no GitHub token: not pushed)")
        return None
    git.push(branch)
    existing = {pr["head"]["ref"]: pr for pr, _ in gh.find_pulls(kind, key)}
    pr = existing.pop(branch, None)
    if pr:
        pr = gh.update_pull(pr["number"], title=title, body=full_body)
        log(f"  updated PR #{pr['number']} ({branch})")
    else:
        pr = gh.create_pull(branch, base, title, full_body)
        log(f"  opened PR #{pr['number']} ({branch})")
    if supersede:
        for old in existing.values():
            gh.close_pull(old["number"], f"Superseded by #{pr['number']}.")
            git.delete_remote_branch(old["head"]["ref"])
            log(f"  closed PR #{old['number']} ({old['head']['ref']}), superseded")
    return pr
