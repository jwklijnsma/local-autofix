"""
pr_fixer.py -- fix one open PR/MR with the local LLM

For a PR it:
  1. clones the PR's head branch,
  2. collects what needs fixing in the files the PR changes:
       - inline review comments that are still open   (source "review")
       - failing CI job logs that point at a file:line (source "ci")
       - linter findings, triaged by CodeReviewer      (source "static")
  3. runs CodeFixer per file and the Verifier on the result -- a fix that
     doesn't parse or makes the linters worse is dropped, exactly as in
     orchestrator.py,
  4. optionally commits the accepted fixes (marked "[prfix]") and pushes
     them to the PR branch,
  5. upserts ONE summary comment on the PR.

Only .py / .yml / .yaml files are touched -- those are the ones the
Verifier can actually check. Anything else that CI or a reviewer points at
is listed in the comment as "needs a human".
"""

from __future__ import annotations

import difflib
import logging
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from pipeline.code_fixer import CodeFixer
from pipeline.code_reviewer import CodeReviewer
from pipeline.forge import (
    COMMIT_MARKER,
    CIFailure,
    Forge,
    PullRequest,
    ReviewComment,
    scrub,
)
from pipeline.static_analysis import run_all
from pipeline.verifier import verify_fix

logger = logging.getLogger("pr_fixer")

FIXABLE_EXTS = {".py", ".yml", ".yaml"}
MAX_CI_LINES_PER_ISSUE = 15


@dataclass
class PRFixOptions:
    push: bool = False
    comment: bool = True
    lint: bool = True
    include_risky: bool = False
    ci_log_tail_lines: int = 200
    git_author_name: str = "prfix"
    git_author_email: str = "prfix@localhost"


@dataclass
class FileOutcome:
    file: str
    issues: list[dict] = field(default_factory=list)
    fixed: bool = False
    reason: str = ""
    diff: str = ""


@dataclass
class PRResult:
    pr: PullRequest
    status: str                      # "pushed" | "suggested" | "nothing-to-fix" | "skipped" | "error"
    detail: str = ""
    files: list[FileOutcome] = field(default_factory=list)
    unfixable: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# git
# --------------------------------------------------------------------------- #

def _git(*args: str, cwd: Path | None = None) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)
    if r.returncode != 0:
        raise RuntimeError(f"git {scrub(' '.join(args))} failed: {scrub(r.stderr.strip())}")
    return r.stdout


def clone_head(url: str, branch: str, dest: Path) -> Path:
    shutil.rmtree(dest, ignore_errors=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    _git("clone", "--depth", "20", "--branch", branch, url, str(dest))
    return dest


# --------------------------------------------------------------------------- #
# issue collection
# --------------------------------------------------------------------------- #

def issues_from_comments(rel: str, comments: list[ReviewComment]) -> list[dict]:
    return [
        {"line": c.line, "severity": "medium", "source": "review", "rule": None,
         "problem": f"Reviewer @{c.author} asked: {c.body.strip()}", "auto_fixable": True}
        for c in comments if c.path == rel
    ]


def issues_from_ci(rel: str, failures: list[CIFailure]) -> list[dict]:
    """
    Grounded on purpose: a CI failure only becomes an issue for a file when
    the job log actually names that file. We pull line numbers out of the
    common `path:LINE` / `File "path", line N` shapes and hand the fixer the
    log lines around each mention, not the whole log.
    """
    out = []
    pat = re.compile(
        rf'(?:{re.escape(rel)}:(\d+)|File "[^"]*{re.escape(rel)}", line (\d+))'
    )
    for f in failures:
        lines = f.log_tail.splitlines()
        hits = [i for i, ln in enumerate(lines) if rel in ln]
        if not hits:
            continue
        line_no = None
        for i in hits:
            m = pat.search(lines[i])
            if m:
                line_no = int(m.group(1) or m.group(2))
                break
        start = max(0, hits[0] - 3)
        excerpt = "\n".join(lines[start:start + MAX_CI_LINES_PER_ISSUE])
        out.append({"line": line_no, "severity": "high", "source": "ci", "rule": f.name,
                    "problem": f"CI job '{f.name}' fails on this file. Log excerpt:\n{excerpt}",
                    "auto_fixable": True})
    return out


# --------------------------------------------------------------------------- #
# main entry
# --------------------------------------------------------------------------- #

def fix_pr(
    forge: Forge,
    pr: PullRequest,
    reviewer: CodeReviewer,
    fixer: CodeFixer,
    work_dir: Path,
    opts: PRFixOptions,
) -> PRResult:
    if COMMIT_MARKER in pr.head_commit_message:
        return PRResult(pr, "skipped", "head commit is prfix's own -- waiting for a new push")

    changed = forge.changed_files(pr)
    comments = forge.review_comments(pr)
    failures = forge.ci_failures(pr, opts.ci_log_tail_lines)

    fixable = [f for f in changed if Path(f).suffix.lower() in FIXABLE_EXTS]
    unfixable = sorted({c.path for c in comments if Path(c.path).suffix.lower() not in FIXABLE_EXTS})
    if not fixable:
        return PRResult(pr, "nothing-to-fix", "PR changes no .py/.yml/.yaml files", unfixable=unfixable)

    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", pr.key)
    repo = clone_head(forge.authed_clone_url(pr), pr.head_branch, work_dir / slug)

    paths = [repo / f for f in fixable if (repo / f).is_file()]
    py = [p for p in paths if p.suffix == ".py"]
    yml = [p for p in paths if p.suffix in (".yml", ".yaml")]
    findings_by_file = run_all(repo, py, yml) if opts.lint else {}

    outcomes: list[FileOutcome] = []
    for path in paths:
        rel = str(path.relative_to(repo))
        original = path.read_text(errors="replace")
        static = findings_by_file.get(rel, [])

        issues = issues_from_comments(rel, comments) + issues_from_ci(rel, failures)
        if opts.lint and static:
            issues += [i for i in reviewer.review(path, original, static)]

        todo = issues if opts.include_risky else [i for i in issues if i.get("auto_fixable")]
        out = FileOutcome(file=rel, issues=issues)
        if not todo:
            out.reason = "no auto-fixable issues"
            outcomes.append(out)
            continue

        fixed = fixer.fix(path, original, todo)
        verdict = verify_fix(repo, path, original, fixed, static)
        out.reason = verdict.reason
        if verdict.accepted:
            out.fixed = True
            out.diff = "\n".join(difflib.unified_diff(
                original.splitlines(), fixed.splitlines(),
                fromfile=f"a/{rel}", tofile=f"b/{rel}", lineterm=""))
            if opts.push:
                path.write_text(fixed, encoding="utf-8")
        outcomes.append(out)

    accepted = [o for o in outcomes if o.fixed]
    if not accepted:
        status, detail = "nothing-to-fix", "no fix survived verification"
    elif not opts.push:
        status, detail = "suggested", f"{len(accepted)} verified fix(es) -- not pushed (push disabled)"
    elif pr.is_fork:
        status, detail = "suggested", "PR comes from a fork -- can't push, diff is in the comment"
    else:
        _git("add", *[o.file for o in accepted], cwd=repo)
        msg = (f"fix: apply local LLM fixes {COMMIT_MARKER}\n\n"
               + "\n".join(f"- {o.file}" for o in accepted))
        _git("-c", f"user.name={opts.git_author_name}", "-c", f"user.email={opts.git_author_email}",
             "commit", "-m", msg, cwd=repo)
        _git("push", "origin", f"HEAD:{pr.head_branch}", cwd=repo)
        status, detail = "pushed", f"pushed {len(accepted)} verified fix(es) to {pr.head_branch}"

    result = PRResult(pr, status, detail, outcomes, unfixable)
    if opts.comment and (accepted or any(o.issues for o in outcomes) or unfixable):
        try:
            forge.upsert_comment(pr, render_comment(result))
        except Exception as e:  # noqa: BLE001 -- never lose the fix because a comment failed
            logger.warning("%s: could not post comment (%s)", pr.key, scrub(str(e)))
    shutil.rmtree(repo, ignore_errors=True)
    return result


def render_comment(r: PRResult) -> str:
    head = {
        "pushed": "✅ **prfix pushed verified fixes** to this branch.",
        "suggested": "💡 **prfix has verified fixes** (not pushed).",
        "nothing-to-fix": "ℹ️ **prfix found nothing it could safely fix.**",
    }.get(r.status, f"prfix: {r.status}")
    lines = [head, "", (f"_{r.detail}_ · head `{r.pr.head_sha[:8]}` · fixes run on a local LLM, "
                        "every fix parsed and re-linted before use._"), ""]
    lines += ["| File | Issues | Result |", "|---|---|---|"]
    for o in r.files:
        if not o.issues:
            continue
        src = ", ".join(sorted({i.get("source", "?") for i in o.issues}))
        lines.append(f"| `{o.file}` | {len(o.issues)} ({src}) | {'fixed' if o.fixed else o.reason} |")
    manual = [(o.file, i) for o in r.files for i in o.issues if not i.get("auto_fixable")]
    if manual:
        lines += ["", "**Needs a human:**"]
        lines += [f"- `{f}` line {i.get('line')}: {str(i.get('problem', ''))[:200]}" for f, i in manual]
    if r.unfixable:
        lines += ["", "**Review comments on files prfix can't verify:** "
                  + ", ".join(f"`{p}`" for p in r.unfixable)]
    if r.status == "suggested":
        for o in r.files:
            if o.diff:
                lines += ["", f"<details><summary><code>{o.file}</code></summary>", "",
                          "```diff", o.diff[:20000], "```", "</details>"]
    return "\n".join(lines)
