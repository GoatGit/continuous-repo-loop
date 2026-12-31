# Architecture & Operations

Technical reference for `continuous-repo-loop` runtime state, locking, risk gates, and recovery.

## 1. Runtime Directory Layout

All mutable state stays outside the target repository at `~/.cache/<slug>-auto/` (override via `--out` or `REPO_LOOP_DIR`):

```text
~/.cache/<slug>-auto/
├── state.json              # Repo config, rotating modules, failure counter, pause flag, extra rules
├── state.lock              # Advisory flock file guarding state.json & discussions_state.json
├── discussions_state.json  # Baseline timestamps & triage history for GitHub Discussions
├── lock.sh                 # Full-run atomic mkdir lock (macOS & Linux safe)
├── preflight.py            # Zero-token preflight, diff classifier, GraphQL watcher, digest
├── prompts/
│   ├── audit.md
│   ├── fix.md
│   ├── review.md
│   └── discussions.md
├── logs/
│   ├── YYYY-MM-DD.jsonl              # Structured append-only run log
│   └── discussions-YYYY-MM-DD.md     # Daily appended Discussions triage notes
├── worktrees/              # Ephemeral isolated git worktrees (cleaned after each run)
└── runner.lock/            # Present only while a role holds the outer lock
    └── owner               # pid=..., role=..., started_at=...
```

> `init_repo.py` refuses `--out` or `--worktree-root` inside `--repo-dir` unless `--allow-inside-repo` is explicitly passed, preventing accidental commits or dirty working trees.

## 2. Concurrency & Locking Protocol

### Outer Role Lock (`lock.sh`)
- Uses atomic `mkdir runner.lock` (works on both macOS and Linux without requiring `flock`).
- Writes owner metadata atomically via `owner.tmp.$$` → `mv -f owner`.
- On contention, `try_recover_stale` acquires a short mutex `runner.recover.lock` before checking `owner.pid` so two waiters cannot race and delete a freshly acquired lock.
- PID liveness (`kill -0`) treats `EPERM` (`Operation not permitted`) as **alive** so another user's process is never evicted.
- `acquire` requires an explicit live owner PID (typically `$$`); `release <pid>` refuses to unlock unless `owner.pid` matches `<pid>`.
- Exit codes:
  - `0`: acquired / unlocked / live `status`
  - `2`: `status` detected a stale lock (dead PID or missing owner)
  - `10`: `acquire` hit an active lock (`BUSY`) — callers must skip immediately
  - `64`: invalid CLI usage
- `lock.sh force-unlock` clears both `runner.lock` and `runner.recover.lock` for manual recovery only.

### State File Locking (`preflight.py`)
- `state.json` and `discussions_state.json` mutations run under `state_file_lock()` (`fcntl.flock` on `state.lock`, graceful fallback if `fcntl` is unavailable).
- Writes go through `save_json_atomic()`: `tempfile.mkstemp` in the target directory → `flush()` → `os.fsync()` → `os.replace()`.
- `record` tracks `consecutive_failures`: after `3` consecutive `fail` outcomes, `paused` flips to `true` and all preflights return `should_run: false` until `preflight.py resume`.

## 3. Diff Classification & Risk Gates

`preflight.py check-diff` inspects changes using:
- Three-dot diff against `origin/<base_branch>` (`git -c diff.renames=false diff --name-only BASE...HEAD`), so renames are emitted as both delete + add and cannot hide forbidden or R2 files.
- `--worktree` mode (used **before** committing in `fix.md`) also collects staged, unstaged, and untracked files (`git status --porcelain=v1 -uall`).
- Post-commit `check-diff --head HEAD` re-verifies the committed branch before opening or merging a PR.
- Absolute paths and `..` path traversal segments are immediately classified as `FORBIDDEN`.

### Precedence (`FORBIDDEN` > `R2` > `R1` > `R0`)

Extra `--forbidden-prefix`, `--forbidden-exact`, and `--r2-prefix` values from `state.json` are **unioned** with the built-in defaults—never replacing them.

| Gate | Built-in Rules | Policy |
| --- | --- | --- |
| `FORBIDDEN` | Prefixes: `.agents-rules/`, `.github/`, `scripts/release`, `scripts/sign-`<br>Basenames (any depth, case-insensitive): `agents.md`, `agents.local.md`, `claude.md`, `package.json`, `package-lock.json`, `pnpm-lock.yaml`, `yarn.lock`, `cargo.toml`, `cargo.lock`, `go.mod`, `go.sum`, `pyproject.toml`, `poetry.lock`, `uv.lock`<br>+ `--forbidden-prefix` / `--forbidden-exact` | Hard stop. Abort without committing/merging; label `needs-human`. |
| `R2` | Prefixes: `migrations/`, `database/`, `auth/`, `security/`, `billing/`, `ledger/`, `networking/`, `src/database/`, `src/auth/`, `src/security/`, `src/billing/`, `src/ledger/`, `src/networking/`, `src-tauri/src/database/`, `src-tauri/src/auth/`, `src-tauri/src/net/`, `src-tauri/src/proxy/ledger`<br>+ `--r2-prefix` | Review normally, never auto-merge. Label `needs-human` on both PR and Issue. |
| `R0` | Every changed file is `.md`/`.txt`, under a path segment in `{tests, test, __tests__}`, or ends with a test suffix (`.test.ts`, `.spec.js`, `_test.go`, `_test.py`, `/tests.rs`, etc.) | Auto-merge allowed after independent `APPROVED` review + passing tests + `--match-head-commit`. |
| `R1` | Everything else (normal code fix not matching `FORBIDDEN`, `R2`, or `R0`) | Auto-merge allowed after independent `APPROVED` review + passing tests + `--match-head-commit`. |

## 4. Label State Machine

| Label | Applied By | Meaning |
| --- | --- | --- |
| `auto-audit` | `audit` | Machine-opened P0/P1 Issue eligible for `fix` |
| `severity:P0` / `severity:P1` | `audit` | Issue severity (`fix` prioritizes P0 over P1) |
| `attempt:1`, `attempt:2`, ... | `fix` | Attempt counter; max attempts enforced by `preflight.py fix` |
| `auto-pr` | `fix` | Only PRs carrying this label may be inspected/merged by `review` |
| `risk:R0` / `risk:R1` / `risk:R2` | `fix` / `review` | Risk gate classification |
| `auto-discussion` | `discussions` | Draft PR derived from a GitHub Discussion (never carries `auto-pr`) |
| `needs-human` | `fix` / `review` / `discussions` | Halts automation on that Issue/PR until a human intervenes |

`preflight.py fix` automatically skips any `auto-audit` Issue that already has an open PR referencing `Fixes/Closes/Resolves #<n>` or matching branch `auto/fix-<n>-a<k>`, and returns all remaining eligible Issues in `issues` (default unlimited; set `max_fixes_per_run > 0` in `state.json` to cap per run). Each Issue is still handled in its own isolated worktree and PR.

## 5. GitHub Discussions Safety Model

- Queries use parameterized GraphQL variables (`$owner`, `$name`) and check `hasDiscussionsEnabled` plus GraphQL `errors`.
- Results are ordered by `UPDATED_AT` descending so newly active older discussions are not missed.
- `--seed-discussions` merges baseline timestamps non-destructively (use `--force-discussions` to reset existing entries).
- Branch and worktree names for optional tiny Draft PRs use numeric IDs only (`disc-<num>`), never untrusted titles.
- Daily output appends to `logs/discussions-YYYY-MM-DD.md` so multiple runs never overwrite earlier notes.

## 6. Troubleshooting

### Stale lock (`lock.sh status` exits `2` or `BUSY` with dead PID)
1. Confirm no agent task is currently running for this repo.
2. Normally the next `acquire` auto-recovers a dead PID. If owner metadata is missing/corrupted, run:
   ```bash
   ~/.cache/<slug>-auto/lock.sh force-unlock
   ```

### Circuit breaker tripped (`paused: true`)
1. Inspect recent errors:
   ```bash
   python3 ~/.cache/<slug>-auto/preflight.py digest --hours 24
   tail -n 20 ~/.cache/<slug>-auto/logs/$(date +%Y-%m-%d).jsonl
   ```
2. Fix the underlying cause (auth token, broken test env, disk space, etc.).
3. Resume:
   ```bash
   python3 ~/.cache/<slug>-auto/preflight.py resume
   ```

### Branch protection rejects `gh pr merge`
The `review` role never bypasses branch protection or uses `--admin`. It comments the exact error and labels the PR `needs-human`.

### Upgrading runtime scripts after updating the skill
Re-run `init_repo.py` with `--upgrade-scripts` (and `--force-prompts` if you also want updated prompt templates). Note: `init_repo.py` refuses to overwrite symlinked scripts.
```bash
python3 ~/.agents/skills/continuous-repo-loop/scripts/init_repo.py \
  --repo <owner/name> \
  --repo-dir <path/to/local/checkout> \
  --upgrade-scripts \
  --force-prompts
```

### Symlinked build caches
Paths passed via `--symlink` (e.g. `node_modules`) point directly at the main checkout to avoid rebuilding dependencies per worktree. Do not run package installs, clean commands, or cache-mutating upgrades inside `fix` or `review` worktrees.
