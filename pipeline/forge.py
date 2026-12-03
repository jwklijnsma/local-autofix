"""
forge.py -- thin GitHub / GitLab clients for prfix

Only what prfix needs: list open PRs/MRs, the files they change, why CI
failed (job log tails), inline review comments that are still open, and a
single upserted summary comment. Plain `requests`, no SDKs.

Tokens are never logged; clone URLs that carry a token are only built on
demand and scrubbed from any error output by `scrub()`.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from urllib.parse import quote, urlparse, urlunparse

import requests

logger = logging.getLogger("forge")

COMMENT_MARKER = "<!-- prfix -->"
COMMIT_MARKER = "[prfix]"


@dataclass
class PullRequest:
    forge: str            # "github" | "gitlab"
    repo: str             # owner/name (GitHub) or group/project (GitLab)
    number: int           # PR number / MR iid
    title: str
    head_branch: str
    head_sha: str
    clone_url: str        # https URL of the repo holding head_branch (no credentials)
    is_fork: bool
    labels: list[str] = field(default_factory=list)
    web_url: str = ""
    head_commit_message: str = ""

    @property
    def key(self) -> str:
        return f"{self.forge}:{self.repo}#{self.number}"


@dataclass
class CIFailure:
    name: str
    log_tail: str


@dataclass
class ReviewComment:
    path: str
    line: int | None
    body: str
    author: str


def scrub(text: str) -> str:
    """Remove credentials from any https://user:token@host URL in text."""
    return re.sub(r"(https?://)[^/@\s]+@", r"\1***@", text or "")


def _with_credentials(url: str, user: str, token: str) -> str:
    p = urlparse(url)
    netloc = f"{quote(user, safe='')}:{quote(token, safe='')}@{p.hostname}"
    if p.port:
        netloc += f":{p.port}"
    return urlunparse(p._replace(netloc=netloc))


def _tail(text: str, lines: int) -> str:
    parts = (text or "").splitlines()
    return "\n".join(parts[-lines:])


class Forge:
    kind = "base"

    def __init__(self, token: str, timeout: int = 30):
        self.token = token
        self.timeout = timeout
        self.session = requests.Session()

    # -- interface ---------------------------------------------------------
    def list_open_prs(self, repo: str) -> list[PullRequest]: raise NotImplementedError
    def get_pr(self, repo: str, number: int) -> PullRequest: raise NotImplementedError
    def changed_files(self, pr: PullRequest) -> list[str]: raise NotImplementedError
    def ci_failures(self, pr: PullRequest, tail_lines: int = 200) -> list[CIFailure]: raise NotImplementedError
    def review_comments(self, pr: PullRequest) -> list[ReviewComment]: raise NotImplementedError
    def upsert_comment(self, pr: PullRequest, body: str) -> None: raise NotImplementedError
    def authed_clone_url(self, pr: PullRequest) -> str: raise NotImplementedError

    # -- helpers -----------------------------------------------------------
    def _get(self, url: str, **params):
        r = self.session.get(url, params=params or None, timeout=self.timeout)
        r.raise_for_status()
        return r

    def _paged(self, url: str, **params) -> list:
        """Follow pagination for list endpoints (both forges use per_page/page)."""
        out: list = []
        page = 1
        while True:
            data = self._get(url, per_page=100, page=page, **params).json()
            if not isinstance(data, list) or not data:
                break
            out.extend(data)
            if len(data) < 100:
                break
            page += 1
        return out


# --------------------------------------------------------------------------- #
# GitHub
# --------------------------------------------------------------------------- #

class GitHubForge(Forge):
    kind = "github"

    def __init__(self, token: str, api_url: str = "https://api.github.com", timeout: int = 30):
        super().__init__(token, timeout)
        self.api = api_url.rstrip("/")
        self.session.headers.update({
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        })

    def _to_pr(self, repo: str, d: dict) -> PullRequest | None:
        head_repo = (d.get("head") or {}).get("repo")
        if not head_repo:  # fork was deleted
            return None
        return PullRequest(
            forge="github", repo=repo, number=d["number"], title=d.get("title", ""),
            head_branch=d["head"]["ref"], head_sha=d["head"]["sha"],
            clone_url=head_repo["clone_url"],
            is_fork=head_repo["full_name"].lower() != repo.lower(),
            labels=[lbl["name"] for lbl in d.get("labels", [])],
            web_url=d.get("html_url", ""),
        )

    def _fill_commit_message(self, pr: PullRequest) -> PullRequest:
        try:
            c = self._get(f"{self.api}/repos/{pr.repo}/commits/{pr.head_sha}").json()
            pr.head_commit_message = c.get("commit", {}).get("message", "")
        except requests.RequestException as e:
            logger.warning("%s: could not read head commit (%s)", pr.key, e)
        return pr

    def list_open_prs(self, repo: str) -> list[PullRequest]:
        prs = [self._to_pr(repo, d) for d in self._paged(f"{self.api}/repos/{repo}/pulls", state="open")]
        return [self._fill_commit_message(p) for p in prs if p]

    def get_pr(self, repo: str, number: int) -> PullRequest:
        pr = self._to_pr(repo, self._get(f"{self.api}/repos/{repo}/pulls/{number}").json())
        if pr is None:
            raise RuntimeError(f"github:{repo}#{number}: head repository no longer exists")
        return self._fill_commit_message(pr)

    def changed_files(self, pr: PullRequest) -> list[str]:
        files = self._paged(f"{self.api}/repos/{pr.repo}/pulls/{pr.number}/files")
        return [f["filename"] for f in files if f.get("status") != "removed"]

    def ci_failures(self, pr: PullRequest, tail_lines: int = 200) -> list[CIFailure]:
        data = self._get(f"{self.api}/repos/{pr.repo}/commits/{pr.head_sha}/check-runs", per_page=100).json()
        out = []
        for run in data.get("check_runs", []):
            if run.get("conclusion") not in ("failure", "timed_out"):
                continue
            log = ""
            try:
                # For GitHub Actions the check-run id is the job id. Other apps
                # (no logs endpoint) fall back to the check-run output text.
                r = self.session.get(f"{self.api}/repos/{pr.repo}/actions/jobs/{run['id']}/logs",
                                     timeout=self.timeout)
                if r.ok:
                    log = r.text
            except requests.RequestException:
                pass
            if not log:
                o = run.get("output") or {}
                log = "\n".join(x for x in (o.get("title"), o.get("summary"), o.get("text")) if x)
            out.append(CIFailure(name=run.get("name", "check"), log_tail=_tail(log, tail_lines)))
        return out

    def review_comments(self, pr: PullRequest) -> list[ReviewComment]:
        out = []
        for c in self._paged(f"{self.api}/repos/{pr.repo}/pulls/{pr.number}/comments"):
            # position == None means the comment is outdated (code it pointed at changed).
            if c.get("position") is None or COMMENT_MARKER in (c.get("body") or ""):
                continue
            out.append(ReviewComment(path=c["path"], line=c.get("line") or c.get("original_line"),
                                     body=c.get("body", ""), author=(c.get("user") or {}).get("login", "?")))
        return out

    def upsert_comment(self, pr: PullRequest, body: str) -> None:
        url = f"{self.api}/repos/{pr.repo}/issues/{pr.number}/comments"
        body = f"{COMMENT_MARKER}\n{body}"
        for c in self._paged(url):
            if COMMENT_MARKER in (c.get("body") or ""):
                r = self.session.patch(f"{self.api}/repos/{pr.repo}/issues/comments/{c['id']}",
                                       json={"body": body}, timeout=self.timeout)
                r.raise_for_status()
                return
        self.session.post(url, json={"body": body}, timeout=self.timeout).raise_for_status()

    def authed_clone_url(self, pr: PullRequest) -> str:
        return _with_credentials(pr.clone_url, "x-access-token", self.token)


# --------------------------------------------------------------------------- #
# GitLab
# --------------------------------------------------------------------------- #

class GitLabForge(Forge):
    kind = "gitlab"

    def __init__(self, token: str, url: str = "https://gitlab.com", timeout: int = 30):
        super().__init__(token, timeout)
        self.api = url.rstrip("/") + "/api/v4"
        self.session.headers.update({"PRIVATE-TOKEN": token})
        self._project_cache: dict[int | str, dict] = {}

    @staticmethod
    def _pid(repo: str) -> str:
        return quote(repo, safe="")

    def _project(self, pid: int | str) -> dict:
        if pid not in self._project_cache:
            key = pid if isinstance(pid, int) else self._pid(pid)
            self._project_cache[pid] = self._get(f"{self.api}/projects/{key}").json()
        return self._project_cache[pid]

    def _to_pr(self, repo: str, d: dict) -> PullRequest:
        src = self._project(d["source_project_id"])
        return PullRequest(
            forge="gitlab", repo=repo, number=d["iid"], title=d.get("title", ""),
            head_branch=d["source_branch"], head_sha=d["sha"],
            clone_url=src["http_url_to_repo"],
            is_fork=d["source_project_id"] != d["target_project_id"],
            labels=list(d.get("labels", [])), web_url=d.get("web_url", ""),
        )

    def _fill_commit_message(self, pr: PullRequest) -> PullRequest:
        try:
            c = self._get(f"{self.api}/projects/{self._pid(pr.repo)}/repository/commits/{pr.head_sha}").json()
            pr.head_commit_message = c.get("message", "")
        except requests.RequestException as e:
            logger.warning("%s: could not read head commit (%s)", pr.key, e)
        return pr

    def list_open_prs(self, repo: str) -> list[PullRequest]:
        mrs = self._paged(f"{self.api}/projects/{self._pid(repo)}/merge_requests", state="opened")
        return [self._fill_commit_message(self._to_pr(repo, d)) for d in mrs]

    def get_pr(self, repo: str, number: int) -> PullRequest:
        d = self._get(f"{self.api}/projects/{self._pid(repo)}/merge_requests/{number}").json()
        return self._fill_commit_message(self._to_pr(repo, d))

    def changed_files(self, pr: PullRequest) -> list[str]:
        d = self._get(f"{self.api}/projects/{self._pid(pr.repo)}/merge_requests/{pr.number}/changes").json()
        return [c["new_path"] for c in d.get("changes", []) if not c.get("deleted_file")]

    def ci_failures(self, pr: PullRequest, tail_lines: int = 200) -> list[CIFailure]:
        pid = self._pid(pr.repo)
        pipelines = self._get(f"{self.api}/projects/{pid}/merge_requests/{pr.number}/pipelines").json()
        pipelines = [p for p in pipelines if p.get("sha") == pr.head_sha] or pipelines[:1]
        if not pipelines:
            return []
        # MR pipelines of a fork run in the source project.
        p = pipelines[0]
        ppid = p.get("project_id") or pid
        jobs = self._get(f"{self.api}/projects/{ppid}/pipelines/{p['id']}/jobs", **{"scope[]": "failed"}).json()
        out = []
        for j in jobs:
            try:
                log = self._get(f"{self.api}/projects/{ppid}/jobs/{j['id']}/trace").text
            except requests.RequestException:
                log = ""
            out.append(CIFailure(name=j.get("name", "job"), log_tail=_tail(log, tail_lines)))
        return out

    def review_comments(self, pr: PullRequest) -> list[ReviewComment]:
        out = []
        url = f"{self.api}/projects/{self._pid(pr.repo)}/merge_requests/{pr.number}/discussions"
        for disc in self._paged(url):
            for n in disc.get("notes", []):
                pos = n.get("position") or {}
                if n.get("system") or not pos.get("new_path"):
                    continue
                if n.get("resolvable") and n.get("resolved"):
                    continue
                if COMMENT_MARKER in (n.get("body") or ""):
                    continue
                out.append(ReviewComment(path=pos["new_path"], line=pos.get("new_line"),
                                         body=n.get("body", ""), author=(n.get("author") or {}).get("username", "?")))
        return out

    def upsert_comment(self, pr: PullRequest, body: str) -> None:
        url = f"{self.api}/projects/{self._pid(pr.repo)}/merge_requests/{pr.number}/notes"
        body = f"{COMMENT_MARKER}\n{body}"
        for n in self._paged(url):
            if COMMENT_MARKER in (n.get("body") or ""):
                self.session.put(f"{url}/{n['id']}", json={"body": body}, timeout=self.timeout).raise_for_status()
                return
        self.session.post(url, json={"body": body}, timeout=self.timeout).raise_for_status()

    def authed_clone_url(self, pr: PullRequest) -> str:
        return _with_credentials(pr.clone_url, "oauth2", self.token)
