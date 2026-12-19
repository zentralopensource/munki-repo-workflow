"""catalogs publish, the Zentral sync, GitHub and Slack clients, the store's
listing / overwrite / delete."""

import io
import json
import plistlib
import urllib.error

import pytest
from conftest import BUCKET, read_plist, sha256, write_pkginfo

from munki_repo_workflow import catalogs, github, notify
from munki_repo_workflow.cli import main
from munki_repo_workflow.store import FolderStore, S3Store, file_md5_etag


class Response(io.BytesIO):
    def __init__(self, body=b"", status=200, headers=None):
        super().__init__(body if isinstance(body, bytes) else json.dumps(body).encode())
        self.status = status
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Opener:
    """urlopen, scripted: a list of (status, body) answers; records the requests."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []

    def __call__(self, req, timeout=None):
        self.requests.append((req.get_method(), req.full_url, dict(req.header_items()),
                              json.loads(req.data) if req.data else None))
        status, body, *headers = self.answers.pop(0)
        if status >= 400:
            raise urllib.error.HTTPError(req.full_url, status, "error", {},
                                         io.BytesIO(json.dumps(body).encode()))
        return Response(body, status, headers[0] if headers else None)


# --- Zentral sync ------------------------------------------------------------------

def test_zentral_sync_task():
    opener = Opener((201, {"task_result_url": "/api/task_result/1/"}),
                    (200, {"status": "PENDING", "unready": True}),
                    (200, {"status": "SUCCESS", "unready": False,
                           "result": {"operations": {"catalogs": {"updated": 2}, "pkginfos": {"created": 1}}}}))
    result = catalogs.zentral_sync("z.example.com", 3, "tok", opener=opener, sleep=lambda s: None,
                                   log=lambda m: None)
    assert result["status"] == "SUCCESS"
    assert result["summary"] == "catalogs: 2 updated\npkginfos: 1 created"
    method, url, headers, _ = opener.requests[0]
    assert (method, url) == ("POST", "https://z.example.com/api/monolith/repositories/3/sync/")
    assert headers["Authorization"] == "Token tok"
    assert opener.requests[1][1] == "https://z.example.com/api/task_result/1/"


@pytest.mark.parametrize("answers, status, summary", [
    ([(200, {})], "SUCCESS", "Repository synced (the server gave no task result)."),
    ([(400, {"error": "boom"})], "FAILURE", "Sync failed: boom"),
    ([(201, {"task_result_url": "/t/"}), (200, {"status": "SUCCESS", "unready": False,
                                               "result": {"status": "SKIPPED"}})], "SKIPPED", "Sync skipped"),
    ([(201, {"task_result_url": "/t/"}), (200, {"status": "FAILURE", "unready": False})], "FAILURE",
     "ended with status FAILURE"),
    ([(201, {"task_result_url": "/t/"}), (200, {"status": "SUCCESS", "unready": False, "result": {}})],
     "SUCCESS", "No changes."),
    ([(201, {"task_result_url": "/t/"})] + [(200, {"status": "STARTED", "unready": True})] * 3, "TIMEOUT",
     "not done"),
])
def test_zentral_sync_outcomes(answers, status, summary):
    result = catalogs.zentral_sync("z.example.com", 1, "t", opener=Opener(*answers), sleep=lambda s: None,
                                   max_polls=3, log=lambda m: None)
    assert result["status"] == status and summary in result["summary"]


# --- publish (CLI) -----------------------------------------------------------------

def run(capsys, *argv):
    with pytest.raises(SystemExit) as e:
        main(list(argv))
    out, err = capsys.readouterr()
    return e.value.code, out, err


def test_publish(customer_repo, tmp_path, capsys, monkeypatch):
    root, config = customer_repo
    repo = root / "munki_repo"
    store = FolderStore(tmp_path / "bucket")
    data = b"y" * 5000
    h = sha256(data)
    store.put_bytes(f"pkgs/apps/A/{h}/A.pkg", data)
    write_pkginfo(repo, "A.plist", name="A", version="1", catalogs=["testing"],
                  installer_item_location=f"apps/A/{h}/A.pkg", installer_item_hash=h, installer_item_size=4)
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    status, out, err = run(capsys, "catalogs", "publish", "--config", config.path, "--json")
    assert status == 0, err
    result = json.loads(out)
    assert result["uploaded"] == ["catalogs/all", "catalogs/testing"] and result["sync"] is None
    assert read_plist(tmp_path / "bucket/catalogs/testing")[0]["name"] == "A"
    assert "2 files uploaded, 0 unchanged" in summary.read_text()

    # a pkginfo whose installer isn't in the bucket: nothing is published
    write_pkginfo(repo, "B.plist", name="B", version="1", catalogs=["testing"], installer_item_location="apps/B.pkg")
    status, _, err = run(capsys, "catalogs", "publish", "--config", config.path)
    assert status == 1 and "apps/B.pkg is not in the bucket" in err
    assert len(read_plist(tmp_path / "bucket/catalogs/all")) == 1


def test_publish_syncs_zentral(customer_repo, tmp_path, capsys, monkeypatch):
    root, config = customer_repo
    with open(config.path, "a") as f:
        f.write('[zentral]\nfqdn = "z.example.com"\nrepository_id = 2\n')
    monkeypatch.delenv("ZENTRAL_API_TOKEN", raising=False)
    status, _, err = run(capsys, "catalogs", "publish", "--config", config.path)
    assert status == 1 and "$ZENTRAL_API_TOKEN is not set" in err
    calls = []
    monkeypatch.setenv("ZENTRAL_API_TOKEN", "tok")
    monkeypatch.setattr(catalogs, "zentral_sync", lambda *a, **k: calls.append(a) or
                        {"status": "SUCCESS", "summary": "No changes."})
    status, _, err = run(capsys, "catalogs", "publish", "--config", config.path)
    assert status == 0, err
    assert calls == [("z.example.com", 2, "tok")]


# --- GitHub ------------------------------------------------------------------------

def test_marker_round_trip():
    body = "text\n\n" + github.marker(kind="autopkg", key="local.munki.Foo", version="1.0")
    assert github.parse_marker(body) == {"kind": "autopkg", "key": "local.munki.Foo", "version": "1.0"}
    assert github.parse_marker("no marker") is None


def test_github_client_pages_and_finds():
    pr1 = {"number": 1, "body": github.marker(kind="autopkg", key="a"), "head": {"ref": "x"}}
    pr2 = {"number": 2, "body": "by hand", "head": {"ref": "y"}}
    pr3 = {"number": 3, "body": github.marker(kind="autopkg", key="b"), "head": {"ref": "z"}}
    opener = Opener((200, [pr1, pr2], {"Link": '<https://api.github.example/repos/o/r/pulls?page=2>; rel="next"'}),
                    (200, [pr3]))
    gh = github.GitHub("o/r", "secret", "https://api.github.example", opener=opener)
    assert [pr["number"] for pr, _ in gh.find_pulls("autopkg", "b")] == [3]
    method, url, headers, _ = opener.requests[0]
    assert url == "https://api.github.example/repos/o/r/pulls?state=open&per_page=100"
    assert headers["Authorization"] == "Bearer secret"
    assert opener.requests[1][1] == "https://api.github.example/repos/o/r/pulls?page=2"


def test_github_errors():
    gh = github.GitHub("o/r", "t", opener=Opener((422, {"message": "A pull request already exists"})))
    with pytest.raises(github.GitHubError, match="HTTP 422.*already exists"):
        gh.create_pull("b", "main", "t", "body")


def test_github_from_env(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert github.GitHub.from_env(required=False) is None
    with pytest.raises(github.GitHubError):
        github.GitHub.from_env()


# --- Slack, job summary ------------------------------------------------------------

def test_slack(tmp_path, monkeypatch):
    opener = Opener((200, b"ok"))
    message = notify.slack_message("Title", ["a", "b"], ok=False, sections=[("Failed", ["x"]), ("Empty", [])])
    assert notify.post_slack("https://hooks.example/x", message, log=lambda m: None, opener=opener)
    sent = opener.requests[0][3]
    assert sent["text"] == "Title" and len(sent["attachments"]) == 2
    assert sent["attachments"][0]["color"] == "#d9534f"
    assert not notify.post_slack(None, message, log=lambda m: None)
    failing = Opener((500, {}))
    assert not notify.post_slack("https://hooks.example/x", message, log=lambda m: None, opener=failing)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "s.md"))
    notify.job_summary(notify.md_table(["a", "b"], [("x|y", "z\nw")]))
    assert "| x\\|y | z w |" in (tmp_path / "s.md").read_text()


# --- the store's listing, overwrite and delete -------------------------------------

def test_folder_store_objects_put_delete(tmp_path):
    store = FolderStore(tmp_path / "b")
    store.put_bytes("catalogs/all", b"one")
    store.put_bytes("catalogs/all", b"two")
    store.put_bytes("pkgs/x", b"x")
    objs = store.objects("catalogs/")
    assert list(objs) == ["catalogs/all"] and objs["catalogs/all"].size == 3
    assert objs["catalogs/all"].etag == file_md5_etag(tmp_path / "b/catalogs/all")
    assert objs["catalogs/all"].last_modified.tzinfo is not None
    assert store.delete(["pkgs/x", "pkgs/missing"]).keys() == {"pkgs/missing"}
    assert store.list() == {"catalogs/all": 3}


def test_s3_store_objects_put_delete(s3):
    store = S3Store(BUCKET, "repo", client=s3)
    store.put_bytes("catalogs/all", plistlib.dumps([]))
    store.put_bytes("pkgs/a/1", b"1")
    store.put_bytes("pkgs/a/2", b"2")
    objs = store.objects("pkgs/")
    assert sorted(objs) == ["pkgs/a/1", "pkgs/a/2"]
    assert objs["pkgs/a/1"].etag and objs["pkgs/a/1"].last_modified.tzinfo is not None
    assert store.delete(["pkgs/a/1"]) == {}
    assert sorted(store.list()) == ["catalogs/all", "pkgs/a/2"]
    assert s3.head_object(Bucket=BUCKET, Key="repo/catalogs/all")["ContentLength"] > 0
