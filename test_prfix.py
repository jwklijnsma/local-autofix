"""
Offline tests for prfix. The LLM HTTP layer and the forge APIs are faked;
git (a real local bare repo stands in for GitHub/GitLab), ruff and the
Verifier are real -- so the push path is exercised end to end.
"""
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import prfix
from orchestrator import build_client
from pipeline.code_fixer import CodeFixer
from pipeline.code_reviewer import CodeReviewer
from pipeline.forge import (
    COMMENT_MARKER,
    CIFailure,
    Forge,
    GitHubForge,
    GitLabForge,
    PullRequest,
    ReviewComment,
    scrub,
)
from pipeline.pr_fixer import (
    PRFixOptions,
    fix_pr,
    issues_from_ci,
    issues_from_comments,
)

CFG = {"ollama": {"endpoints": [{"host": "http://127.0.0.1:11434", "name": "t"}],
                  "model": "m", "heartbeat_interval_seconds": 0}}

BROKEN = "import os\n\n\ndef add(a,b):\n    return a+b\n"
FIXED = "def add(a, b):\n    return a + b\n"


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

class FakeResp:
    def __init__(self, payload=None, text="", status=200):
        self._payload, self.text, self.status_code = payload, text, status
        self.ok = status < 400

    def raise_for_status(self):
        if not self.ok:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


def fake_llm(fixed=FIXED):
    def post(url, json=None, **kw):
        system, user = json["messages"][0]["content"], json["messages"][1]["content"]
        if "CodeReviewer" in system:
            content = '{"issues": [{"line": 1, "severity": "low", "source": "static", "rule": "F401",' \
                      ' "problem": "unused import os", "auto_fixable": true}]}'
        elif "CodeFixer" in system:
            assert "Reviewer @alice asked" in user  # review comment reached the fixer
            content = fixed
        else:
            content = "{}"
        return FakeResp({"message": {"content": content}})
    return post


class FakeForge(Forge):
    kind = "github"

    def __init__(self, remote: Path):
        super().__init__("tkn")
        self.remote = remote
        self.comments: list[str] = []

    def changed_files(self, pr):
        return ["app.py", "README.md"]

    def review_comments(self, pr):
        return [ReviewComment("app.py", 4, "please add spaces after commas", "alice"),
                ReviewComment("README.md", 1, "typo", "bob")]

    def ci_failures(self, pr, tail_lines=200):
        return [CIFailure("lint", "Run ruff check .\napp.py:1:8: F401 `os` imported but unused\nError: 1")]

    def upsert_comment(self, pr, body):
        self.comments.append(body)

    def authed_clone_url(self, pr):
        return str(self.remote)


@pytest.fixture
def remote(tmp_path):
    bare = tmp_path / "remote.git"
    work = tmp_path / "seed"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True)
    g = ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@t"]
    (work / "app.py").write_text(BROKEN)
    (work / "README.md").write_text("hi\n")
    subprocess.run(g + ["checkout", "-b", "feature"], check=True, capture_output=True)
    subprocess.run(g + ["add", "."], check=True, capture_output=True)
    subprocess.run(g + ["commit", "-m", "add app"], check=True, capture_output=True)
    subprocess.run(g + ["push", "origin", "feature"], check=True, capture_output=True)
    return bare


def make_pr(**kw):
    d = {"forge": "github", "repo": "o/r", "number": 7, "title": "t", "head_branch": "feature",
         "head_sha": "abc12345", "clone_url": "https://github.com/o/r.git", "is_fork": False,
         "labels": ["autofix"], "head_commit_message": "add app"}
    d.update(kw)
    return PullRequest(**d)


def run(remote, tmp_path, pr, push=True):
    forge = FakeForge(remote)
    with patch("ollama_client.requests.post", side_effect=fake_llm()):
        client = build_client(CFG)
        r = fix_pr(forge, pr, CodeReviewer(client), CodeFixer(client), tmp_path / "work",
                   PRFixOptions(push=push))
    return r, forge


def remote_file(bare: Path, path="app.py", ref="feature"):
    return subprocess.run(["git", "--git-dir", str(bare), "show", f"{ref}:{path}"],
                          check=True, capture_output=True, text=True).stdout


def remote_msg(bare: Path, ref="feature"):
    return subprocess.run(["git", "--git-dir", str(bare), "log", "-1", "--format=%B", ref],
                          check=True, capture_output=True, text=True).stdout


# --------------------------------------------------------------------------- #
# fix_pr end to end
# --------------------------------------------------------------------------- #

def test_pushes_verified_fix_to_pr_branch(remote, tmp_path):
    r, forge = run(remote, tmp_path, make_pr())
    assert r.status == "pushed", r.detail
    assert remote_file(remote) == FIXED
    assert "[prfix]" in remote_msg(remote)
    assert forge.comments and "pushed verified fixes" in forge.comments[0]
    assert "README.md" in forge.comments[0]          # comment on non-verifiable file is surfaced
    app = next(o for o in r.files if o.file == "app.py")
    assert {i["source"] for i in app.issues} == {"review", "ci", "static"}


def test_dry_run_comments_diff_and_leaves_branch_alone(remote, tmp_path):
    r, forge = run(remote, tmp_path, make_pr(), push=False)
    assert r.status == "suggested"
    assert remote_file(remote) == BROKEN
    assert "```diff" in forge.comments[0] and "+def add(a, b):" in forge.comments[0]


def test_fork_pr_is_never_pushed(remote, tmp_path):
    r, _ = run(remote, tmp_path, make_pr(is_fork=True), push=True)
    assert r.status == "suggested" and "fork" in r.detail
    assert remote_file(remote) == BROKEN


def test_own_commit_is_skipped(remote, tmp_path):
    r, forge = run(remote, tmp_path, make_pr(head_commit_message="fix: x [prfix]"))
    assert r.status == "skipped"
    assert not forge.comments


def test_broken_fix_is_rejected(remote, tmp_path):
    forge = FakeForge(remote)
    with patch("ollama_client.requests.post", side_effect=fake_llm(fixed="def add(a, b)\n    return\n")):
        client = build_client(CFG)
        r = fix_pr(forge, make_pr(), CodeReviewer(client), CodeFixer(client), tmp_path / "w",
                   PRFixOptions(push=True))
    assert r.status == "nothing-to-fix"
    assert remote_file(remote) == BROKEN
    assert "syntax error" in next(o for o in r.files if o.file == "app.py").reason


# --------------------------------------------------------------------------- #
# issue collection
# --------------------------------------------------------------------------- #

def test_ci_issue_only_for_files_named_in_log():
    f = [CIFailure("pytest", 'Traceback\n  File "/w/src/pkg/mod.py", line 42, in f\nKeyError')]
    assert issues_from_ci("other.py", f) == []
    [i] = issues_from_ci("src/pkg/mod.py", f)
    assert i["line"] == 42 and i["source"] == "ci" and "KeyError" in i["problem"]


def test_comment_issues_are_per_file():
    c = [ReviewComment("a.py", 3, "x", "u"), ReviewComment("b.py", 1, "y", "u")]
    assert [i["line"] for i in issues_from_comments("a.py", c)] == [3]


def test_scrub_hides_tokens():
    assert scrub("fatal: https://x-access-token:ghp_SECRET@github.com/o/r") == \
        "fatal: https://***@github.com/o/r"


# --------------------------------------------------------------------------- #
# forge clients (HTTP faked)
# --------------------------------------------------------------------------- #

def test_github_forge_parses_prs_checks_and_comments():
    gh = GitHubForge("tok")
    pr_json = {"number": 3, "title": "T", "html_url": "u", "labels": [{"name": "autofix"}],
               "head": {"ref": "feat", "sha": "s1", "repo": {"full_name": "fork/r",
                                                             "clone_url": "https://github.com/fork/r.git"}}}
    routes = {
        "/repos/o/r/pulls": [pr_json],
        "/repos/o/r/commits/s1": {"commit": {"message": "m"}},
        "/repos/o/r/commits/s1/check-runs": {"check_runs": [
            {"id": 9, "name": "tests", "conclusion": "failure"},
            {"id": 10, "name": "ok", "conclusion": "success"}]},
        "/repos/o/r/actions/jobs/9/logs": "line\nE   app.py:3 boom",
        "/repos/o/r/pulls/3/comments": [
            {"path": "app.py", "line": 3, "position": 1, "body": "fix", "user": {"login": "a"}},
            {"path": "app.py", "line": 5, "position": None, "body": "old", "user": {"login": "a"}}],
        "/repos/o/r/pulls/3/files": [{"filename": "app.py", "status": "modified"},
                                     {"filename": "gone.py", "status": "removed"}],
    }

    def get(url, params=None, timeout=None):
        v = routes[url.replace("https://api.github.com", "")]
        return FakeResp(text=v) if isinstance(v, str) else FakeResp(v)

    with patch.object(gh.session, "get", side_effect=get):
        [pr] = gh.list_open_prs("o/r")
        assert pr.is_fork and pr.head_branch == "feat" and pr.labels == ["autofix"]
        assert gh.changed_files(pr) == ["app.py"]
        [f] = gh.ci_failures(pr)
        assert f.name == "tests" and "boom" in f.log_tail
        assert [c.line for c in gh.review_comments(pr)] == [3]
    assert gh.authed_clone_url(pr) == "https://x-access-token:tok@github.com/fork/r.git"


def test_gitlab_forge_parses_mrs_jobs_and_discussions():
    gl = GitLabForge("tok", url="https://gl.example")
    base = "https://gl.example/api/v4"
    routes = {
        "/projects/g%2Fp/merge_requests": [{"iid": 5, "title": "T", "source_branch": "b", "sha": "s",
                                            "source_project_id": 1, "target_project_id": 1,
                                            "labels": ["autofix"], "web_url": "w"}],
        "/projects/1": {"http_url_to_repo": "https://gl.example/g/p.git"},
        "/projects/g%2Fp/repository/commits/s": {"message": "m"},
        "/projects/g%2Fp/merge_requests/5/changes": {"changes": [
            {"new_path": "a.py"}, {"new_path": "x.py", "deleted_file": True}]},
        "/projects/g%2Fp/merge_requests/5/pipelines": [{"id": 77, "sha": "s", "project_id": 1}],
        "/projects/1/pipelines/77/jobs": [{"id": 8, "name": "lint"}],
        "/projects/1/jobs/8/trace": "a.py:2: E999",
        "/projects/g%2Fp/merge_requests/5/discussions": [{"notes": [
            {"body": "fix me", "position": {"new_path": "a.py", "new_line": 2}, "resolvable": True,
             "resolved": False, "author": {"username": "u"}},
            {"body": "done", "position": {"new_path": "a.py", "new_line": 9}, "resolvable": True,
             "resolved": True, "author": {"username": "u"}},
            {"body": "general", "author": {"username": "u"}}]}],
    }

    def get(url, params=None, timeout=None):
        v = routes[url.replace(base, "")]
        return FakeResp(text=v) if isinstance(v, str) else FakeResp(v)

    with patch.object(gl.session, "get", side_effect=get):
        [mr] = gl.list_open_prs("g/p")
        assert not mr.is_fork and mr.number == 5 and mr.head_branch == "b"
        assert gl.changed_files(mr) == ["a.py"]
        assert [f.name for f in gl.ci_failures(mr)] == ["lint"]
        assert [(c.path, c.line) for c in gl.review_comments(mr)] == [("a.py", 2)]
    assert gl.authed_clone_url(mr) == "https://oauth2:tok@gl.example/g/p.git"


def test_github_upsert_updates_existing_comment():
    gh = GitHubForge("tok")
    existing = [{"id": 1, "body": "other"}, {"id": 2, "body": f"{COMMENT_MARKER}\nold"}]
    with patch.object(gh.session, "get", return_value=FakeResp(existing)), \
         patch.object(gh.session, "patch", return_value=FakeResp({})) as p, \
         patch.object(gh.session, "post") as post:
        gh.upsert_comment(make_pr(), "new")
    assert p.call_args.args[0].endswith("/issues/comments/2")
    assert "new" in p.call_args.kwargs["json"]["body"]
    post.assert_not_called()


# --------------------------------------------------------------------------- #
# CLI plumbing
# --------------------------------------------------------------------------- #

def test_label_and_state(tmp_path):
    s = prfix.prfix_settings({"prfix": {"trigger_label": "autofix"}})
    assert prfix.wants(make_pr(labels=[]), s) == "no 'autofix' label"
    assert prfix.wants(make_pr(), s) is None
    assert prfix.wants(make_pr(labels=[]), {**s, "trigger_label": ""}) is None

    st = prfix.State(tmp_path / "state.json")
    pr = make_pr()
    assert not st.seen(pr)
    st.mark(pr)
    assert prfix.State(tmp_path / "state.json").seen(pr)
    assert not st.seen(make_pr(head_sha="new"))


def test_build_forges_skips_missing_token(monkeypatch):
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    s = prfix.prfix_settings({"prfix": {"forges": [
        {"type": "github", "repos": ["o/r"]}, {"type": "gitlab", "projects": ["g/p"]}]}})
    forges = prfix.build_forges(s)
    assert [(f.kind, r) for f, r in forges] == [("github", ["o/r"])]


def test_config_yaml_has_prfix_section():
    import yaml
    cfg = yaml.safe_load((Path(__file__).parent / "config.yaml").read_text())
    s = prfix.prfix_settings(cfg)
    assert s["push"] is False and {f["type"] for f in s["forges"]} == {"github", "gitlab"}
    json.dumps(s)
