#!/usr/bin/env python3
"""
prfix.py -- fix open GitHub PRs / GitLab MRs with your local LLM

Polls the repos listed under `prfix.forges` in config.yaml, and for every
open PR that carries the trigger label (default "autofix") and has a new
head commit since last time, it reads failing CI logs, open review comments
and linter findings for the files the PR changes, asks the local LLM for a
fix, verifies it, and pushes a "[prfix]" commit -- or, with push off (the
default), posts the verified diff as a comment.

Usage:
    python prfix.py once                      # one pass over all configured repos
    python prfix.py daemon                    # poll forever (prfix.interval_seconds)
    python prfix.py pr --forge github --repo jwklijnsma/foo --number 12
    python prfix.py once --push               # actually commit + push fixes

Tokens come from the environment (GITHUB_TOKEN / GITLAB_TOKEN by default,
see token_env in config.yaml) and never from the config file itself.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from pathlib import Path

from orchestrator import build_client, load_config
from pipeline.code_fixer import CodeFixer
from pipeline.code_reviewer import CodeReviewer
from pipeline.forge import Forge, GitHubForge, GitLabForge, PullRequest, scrub
from pipeline.pr_fixer import PRFixOptions, PRResult, fix_pr

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("prfix")

DEFAULTS = {
    "trigger_label": "autofix",
    "push": False,
    "comment": True,
    "lint": True,
    "include_risky": False,
    "skip_forks": False,
    "work_dir": "./_prfix",
    "state_file": "./prfix_state.json",
    "interval_seconds": 300,
    "ci_log_tail_lines": 200,
    "git_author_name": "prfix",
    "git_author_email": "prfix@localhost",
    "forges": [],
}


def prfix_settings(cfg: dict) -> dict:
    return {**DEFAULTS, **(cfg.get("prfix") or {})}


def build_forges(settings: dict) -> list[tuple[Forge, list[str]]]:
    """Returns (forge client, repos to watch) per configured forge."""
    out = []
    for f in settings["forges"]:
        kind = f.get("type")
        token_env = f.get("token_env") or ("GITHUB_TOKEN" if kind == "github" else "GITLAB_TOKEN")
        token = os.environ.get(token_env, "")
        if not token:
            logger.warning("%s: $%s not set -- skipping this forge", kind, token_env)
            continue
        if kind == "github":
            forge = GitHubForge(token, api_url=f.get("api_url", "https://api.github.com"))
            repos = f.get("repos", [])
        elif kind == "gitlab":
            forge = GitLabForge(token, url=f.get("url", "https://gitlab.com"))
            repos = f.get("projects", []) or f.get("repos", [])
        else:
            raise ValueError(f"prfix.forges[].type must be 'github' or 'gitlab', got {kind!r}")
        out.append((forge, repos))
    return out


class State:
    """Remembers the last head SHA handled per PR, so a PR is only re-run on a new push."""

    def __init__(self, path: Path):
        self.path = path
        try:
            self.data = json.loads(path.read_text())
        except (OSError, ValueError):
            self.data = {}

    def seen(self, pr: PullRequest) -> bool:
        return self.data.get(pr.key) == pr.head_sha

    def mark(self, pr: PullRequest):
        self.data[pr.key] = pr.head_sha
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, indent=2, sort_keys=True))


def wants(pr: PullRequest, settings: dict) -> str | None:
    """Returns a reason to skip, or None if the PR should be processed."""
    label = settings["trigger_label"]
    if label and label not in pr.labels:
        return f"no '{label}' label"
    if pr.is_fork and settings["skip_forks"]:
        return "fork PR (skip_forks)"
    return None


def run_pass(forges, settings: dict, reviewer, fixer, state: State, opts: PRFixOptions,
             force: bool = False) -> list[PRResult]:
    results = []
    work_dir = Path(settings["work_dir"])
    for forge, repos in forges:
        for repo in repos:
            try:
                prs = forge.list_open_prs(repo)
            except Exception as e:  # noqa: BLE001 -- one bad repo/PR must not stop the loop
                logger.error("%s:%s: listing PRs failed: %s", forge.kind, repo, scrub(str(e)))
                continue
            for pr in prs:
                why = wants(pr, settings)
                if why:
                    logger.debug("%s: skip (%s)", pr.key, why)
                    continue
                if state.seen(pr) and not force:
                    continue
                results.append(_run_one(forge, pr, reviewer, fixer, work_dir, opts, state))
    return results


def _run_one(forge, pr, reviewer, fixer, work_dir, opts, state) -> PRResult:
    logger.info("%s: '%s' @ %s", pr.key, pr.title, pr.head_sha[:8])
    try:
        r = fix_pr(forge, pr, reviewer, fixer, work_dir, opts)
    except Exception as e:  # noqa: BLE001 -- one bad repo/PR must not stop the loop
        logger.error("%s: failed: %s", pr.key, scrub(str(e)))
        r = PRResult(pr, "error", scrub(str(e)))
    logger.info("%s: %s -- %s", pr.key, r.status, r.detail)
    if r.status != "error":
        state.mark(pr)
    return r


def main(argv=None):
    ap = argparse.ArgumentParser(description="Fix open PRs/MRs with a local LLM (Ollama/vLLM/llama.cpp).")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--push", action="store_true", default=None, help="Commit and push verified fixes (overrides config)")
    ap.add_argument("--no-push", dest="push", action="store_false", help="Only comment the diff (overrides config)")
    ap.add_argument("--no-comment", action="store_true", help="Don't post/update the PR comment")
    ap.add_argument("--include-risky", action="store_true", help="Also attempt issues CodeReviewer marks not auto-fixable")
    sub = ap.add_subparsers(dest="cmd", required=True)
    once = sub.add_parser("once", help="One pass over all configured repos")
    once.add_argument("--force", action="store_true", help="Re-run PRs whose head SHA was already handled")
    d = sub.add_parser("daemon", help="Poll forever")
    d.add_argument("--interval", type=int, help="Seconds between passes (default: prfix.interval_seconds)")
    one = sub.add_parser("pr", help="Fix a single PR/MR now (ignores label and state)")
    one.add_argument("--forge", choices=["github", "gitlab"], required=True)
    one.add_argument("--repo", required=True, help="owner/name or group/project")
    one.add_argument("--number", type=int, required=True, help="PR number / MR iid")
    args = ap.parse_args(argv)

    cfg = load_config(Path(args.config))
    s = prfix_settings(cfg)
    opts = PRFixOptions(
        push=s["push"] if args.push is None else args.push,
        comment=s["comment"] and not args.no_comment,
        lint=s["lint"],
        include_risky=s["include_risky"] or args.include_risky,
        ci_log_tail_lines=s["ci_log_tail_lines"],
        git_author_name=s["git_author_name"],
        git_author_email=s["git_author_email"],
    )
    client = build_client(cfg)
    reviewer, fixer = CodeReviewer(client), CodeFixer(client)
    state = State(Path(s["state_file"]))
    forges = build_forges(s)
    if not forges:
        logger.error("No usable forges -- configure prfix.forges in %s and export the token env vars.", args.config)
        return 2

    if args.cmd == "pr":
        forge = next((f for f, _ in forges if f.kind == args.forge), None)
        if forge is None:
            logger.error("No %s forge configured (or its token is missing).", args.forge)
            return 2
        r = _run_one(forge, forge.get_pr(args.repo, args.number), reviewer, fixer,
                     Path(s["work_dir"]), opts, state)
        return 1 if r.status == "error" else 0

    if args.cmd == "once":
        results = run_pass(forges, s, reviewer, fixer, state, opts, force=args.force)
        logger.info("Pass done: %d PR(s) handled", len(results))
        return 1 if any(r.status == "error" for r in results) else 0

    interval = args.interval or s["interval_seconds"]
    logger.info("prfix daemon: polling every %ds (push=%s)", interval, opts.push)
    while True:
        try:
            run_pass(forges, s, reviewer, fixer, state, opts)
        except Exception as e:  # noqa: BLE001 -- one bad repo/PR must not stop the loop
            logger.error("pass failed: %s", scrub(str(e)))
        time.sleep(interval)


if __name__ == "__main__":
    sys.exit(main())
