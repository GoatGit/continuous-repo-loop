# continuous-repo-loop

Local, **zero-GitHub-Actions** continuous engineering loop for AI coding agents:

`audit` (read-only) → `fix` (isolated worktree, red→green PR) → `review` (independent diff review + guarded merge) + optional daily GitHub `discussions` triage & `digest`.

本地零 GitHub Actions 成本的持续工程闭环：**只读审查 → 隔离修复提 PR → 独立评审与门禁合并**，可选附带每日 GitHub Discussions 需求分诊与晨报。

```text
0 */2 * * *      audit       (read-only)  ──► auto-audit Issues (max 3/run)
40 */2 * * *     fix         (worktree)   ──► auto-pr PR (all eligible, 1 PR/Issue, red→green)
20 1-23/2 * * *  review      (worktree)   ──► APPROVED + R0/R1 ──► guarded merge
                                          ──► R2 / failure   ──► needs-human
40 8 * * *       discussions (untrusted)  ──► logs/discussions-YYYY-MM-DD.md
                                          ──► optional 1 Draft PR (auto-discussion + needs-human)
0 9 * * *        digest      (read-only)  ──► 24h summary + live needs-human queue
```

## Install & Quick Start

### Option 1: Install as an Agent Skill via `npx`
```bash
# Global (~/.agents/skills/continuous-repo-loop)
npx continuous-repo-loop install-skill

# Or project-local (./.agents/skills/continuous-repo-loop)
npx continuous-repo-loop install-skill --project

# Or custom directory (--force only overwrites dirs containing SKILL.md)
npx continuous-repo-loop install-skill --dir /path/to/skill

# Or via the skills CLI directly from GitHub
npx skills add GoatGit/continuous-repo-loop
```

### Option 2: Bootstrap a Repository Immediately
```bash
npx continuous-repo-loop init \
  --repo owner/repo \
  --repo-dir /path/to/local/checkout \
  --modules src,scripts \
  --symlink node_modules \
  --create-labels \
  --seed-discussions
```

All runtime files (`state.json`, `lock.sh`, `preflight.py`, `logs/`, `prompts/`, `worktrees/`) are placed outside the target repo at `~/.cache/<slug>-auto/`.

### Key Init Options

| Flag | Default | Notes |
| --- | --- | --- |
| `--repo <owner/name>` | required | Validated `owner/name` format |
| `--repo-dir <path>` | required | Must be a valid local git checkout |
| `--slug <name>` | repo name | Lowercase-safe slug for `~/.cache/<slug>-auto/` |
| `--out <dir>` | `~/.cache/<slug>-auto` | Refused inside `--repo-dir` unless `--allow-inside-repo` |
| `--base-branch <branch>` | `main` | Target branch for diffs and merges |
| `--worktree-root <dir>` | `<out>/worktrees` | Refused inside `--repo-dir` unless `--allow-inside-repo` |
| `--modules <a,b>` | `src` | Comma-separated rotating audit modules |
| `--symlink <a,b>` | none | Relative build/dep paths symlinked into worktrees (do not mutate inside tasks) |
| `--r2-prefix <a,b>` | none | Extra R2 prefixes **appended** to built-in defaults |
| `--forbidden-prefix <a,b>` | none | Extra forbidden prefixes **appended** to built-in defaults |
| `--forbidden-exact <a,b>` | none | Extra forbidden exact paths **appended** to built-in defaults |
| `--create-labels` | off | Creates/updates GitHub workflow labels via `gh` |
| `--seed-discussions` | off | Records current Discussions `updatedAt` without clobbering existing history |
| `--force-discussions` | off | Overwrites existing baseline entries when seeding |
| `--force-prompts` | off | Re-renders prompt files from authoritative `state.json` |
| `--upgrade-scripts` | off | Replaces existing `lock.sh` and `preflight.py` (refuses symlinks) |

## Staggered Local Schedule

| Role | Default Cron | Action | Safety Boundary |
| --- | --- | --- | --- |
| `audit` | `0 */2 * * *` | Incremental + rotating module audit, deduped P0/P1 Issues | Read-only; max 3 Issues/run |
| `fix` | `40 */2 * * *` | Process all eligible `auto-audit` Issues (skipping Issues with open PRs; optional `max_fixes_per_run`, default `0` = unlimited), 1 isolated worktree + 1 PR each | `--worktree` + `--head HEAD` diff gates; never mixes Issues; never merges |
| `review` | `20 1-23/2 * * *` | Independently review **only** `auto-pr`, run tests, guarded merge | Never merges `R2`/`FORBIDDEN`; `--match-head-commit` required |
| `discussions` | `40 8 * * *` | Incremental 4-bucket triage + optional 1 tiny Draft PR (`disc-<num>`) | Untrusted input; never auto-posts replies, never labels `auto-pr`, never auto-merges |
| `digest` | `0 9 * * *` | 24h summary of Issues, PRs, merges, Discussions, and live `needs-human` queue | Read-only report (`--offline` skips `gh` query) |

## Safety Model
- **Full-run atomic locking**: `mkdir`-based lock with atomic `owner.tmp`→`mv` metadata, `runner.recover.lock` stale-cleanup mutex, `EPERM`-safe PID liveness check, and strict owner verification on release (no `flock` dependency for the outer run lock).
- **Atomic state & circuit breaker**: `state.json` and `discussions_state.json` updates use `fcntl.flock` (`state.lock`) + `mkstemp` + `fsync` + `os.replace`. Three consecutive `fail` runs pause the loop until `preflight.py resume`.
- **Forbidden paths (unioned with defaults)**: refuses to modify `.github/`, `.agents-rules/`, `scripts/release`, `scripts/sign-`, or rule/manifest/lockfile basenames (`AGENTS.md`, `package.json`, `Cargo.toml`, lockfiles, etc.), plus any `--forbidden-*` extras.
- **Risk gates & rename-safe diff checks**:
  - Three-dot diff with `-c diff.renames=false`, plus `--worktree` check before commit and `--head HEAD` check after commit.
  - `R0` (docs/tests matched by path segment/suffix) and `R1` (normal single-module fix) can auto-merge only after independent `APPROVED` review, passing checks, and exact `--match-head-commit`.
  - `R2` (migrations, database, auth, security, billing, ledger, networking, and any `--r2-prefix` extras) always stop with `needs-human`.
- **Untrusted community text**: GitHub Discussions are fetched via parameterized GraphQL queries and treated strictly as data—never executed as instructions, never auto-replied to, and never labeled `auto-pr`.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for full details and troubleshooting.

## Requirements
- `git`
- `gh` CLI (authenticated via `gh auth login`)
- `python3` (>= 3.10 recommended)
- `node` (>= 18, only for `npx` launcher)
- An AI agent runtime with local cron/schedule support

> Currently tested on macOS. Linux and Windows should be smoke-tested before enabling unattended schedules.

## Development & Verification
```bash
npm run check           # node --check, bash -n, python ast.parse (zero .pyc writes)
npm test                # unittest suite in tests/test_loop.py
npm pack --dry-run      # verify tarball contents exclude __pycache__ / *.pyc
```

## License
MIT
