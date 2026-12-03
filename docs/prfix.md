# Fixing PRs and MRs (prfix)

`prfix.py` points the same review → fix → verify pipeline at **open GitHub pull requests and
GitLab merge requests**. It runs on your own box next to Ollama, polls the forges, and for every
PR you've labelled `autofix` it reads *why* the PR is red and fixes what it safely can.

```mermaid
flowchart LR
  P[Open PR / MR<br/>label: autofix] --> C[clone head branch]
  C --> I1[open review comments]
  C --> I2[failing CI job logs<br/>that name a file:line]
  C --> I3[ruff / bandit / yamllint<br/>+ CodeReviewer]
  I1 & I2 & I3 --> F[CodeFixer<br/>local LLM]
  F --> V[Verifier<br/>syntax + regression]
  V -->|push: true| G["commit [prfix] + push"]
  V -->|push: false| D[diff in PR comment]
  G & D --> K[one summary comment, updated in place]
```

## What it fixes

Only in files the PR changes, and only `.py` / `.yml` / `.yaml` — the files the Verifier can
actually check. Three sources feed the fixer:

| Source | Becomes an issue when… |
|---|---|
| `review` | an inline review comment on that file is still open (GitHub: not outdated; GitLab: not resolved) |
| `ci` | a failed job's log **names the file** (`path:LINE`, `File "…path", line N`); the fixer gets a short log excerpt, not the whole log |
| `static` | ruff / bandit / yamllint report it and CodeReviewer marks it `auto_fixable` |

Every fix goes through the same Verifier as `orchestrator.py`: if it doesn't parse or the
linters get worse, it's dropped. Review comments on other file types are listed in the PR
comment under "can't verify" instead of being guessed at.

## Safety rails

- **Push is off by default.** With `push: false` prfix only posts the verified diff as a comment.
- **Opt-in per PR** via the `autofix` label (`trigger_label: ""` handles every open PR).
- **Fork PRs are never pushed to** — they get the diff as a comment.
- **No loops:** prfix commits carry `[prfix]`; a PR whose head commit is prfix's own is skipped,
  and a PR is only re-run when its head SHA changes (`prfix_state.json`).
- **Tokens only from env vars**, and stripped from every log line and error message.

## Setup

1. Create tokens and export them where prfix runs:

    | Forge | Token | Scopes |
    |---|---|---|
    | GitHub | fine-grained PAT | Contents: RW, Pull requests: RW, Actions: R, Checks: R |
    | GitLab | project / group access token | `api`, `write_repository` (role Developer) |

    ```bash
    export GITHUB_TOKEN=github_pat_…
    export GITLAB_TOKEN=glpat-…
    ```

2. List the repos in `config.yaml`:

    ```yaml
    prfix:
      trigger_label: "autofix"
      push: false
      forges:
        - type: github
          repos: [jwklijnsma/local-autofix, jwklijnsma/fixplan]
        - type: gitlab
          url: https://gitlab.example.com
          projects: [platform/pipelines]
    ```

3. Try one PR, then a pass, then run it as a daemon:

    ```bash
    python prfix.py pr --forge github --repo jwklijnsma/fixplan --number 12   # comment only
    python prfix.py pr --forge github --repo jwklijnsma/fixplan --number 12 --push
    python prfix.py once
    python prfix.py daemon --interval 300
    ```

## CLI

| Command / flag | What it does |
|---|---|
| `once [--force]` | One pass over every configured repo. `--force` re-runs PRs already handled at this SHA. |
| `daemon [--interval N]` | Poll forever (default `prfix.interval_seconds`). |
| `pr --forge F --repo R --number N` | Fix one PR/MR now — ignores the label and the state file. |
| `--push` / `--no-push` | Override `prfix.push`. |
| `--no-comment` | Don't post or update the PR comment. |
| `--include-risky` | Also attempt issues marked not auto-fixable (Verifier still applies). |
| `--config PATH` | Config file, default `config.yaml`. |

## Running it as a service

```ini
# /etc/systemd/system/prfix.service
[Unit]
Description=prfix - fix PRs with local Ollama
After=network-online.target

[Service]
WorkingDirectory=/opt/local-autofix
EnvironmentFile=/etc/prfix.env          # GITHUB_TOKEN=… / GITLAB_TOKEN=…
ExecStart=/opt/local-autofix/.venv/bin/python prfix.py daemon
Restart=on-failure
User=prfix

[Install]
WantedBy=multi-user.target
```

!!! tip "Let CI re-run on prfix's commit"
    A push made with a PAT triggers your workflows normally, so the PR goes green (or shows
    the next failure, which prfix picks up on the next poll). Pushes made with the Actions
    `GITHUB_TOKEN` would *not* trigger CI — that's why prfix uses its own token.
