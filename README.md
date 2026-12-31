# continuous-repo-loop

Local, **zero-GitHub-Actions** continuous engineering loop for AI coding agents:

`audit` (read-only) → `fix` (isolated worktree, red→green PR) → `review` (independent diff review + guarded merge) + optional daily GitHub `discussions` triage & `digest`.

本地零 GitHub Actions 成本的持续工程闭环：**只读审查 → 隔离修复提 PR → 独立评审与门禁合并**，可选附带每日 GitHub Discussions 需求分诊与晨报。

## Install & Quick Start

### Option 1: Install as an Agent Skill via `npx`
```bash
# Global (~/.agents/skills/continuous-repo-loop)
npx continuous-repo-loop install-skill

# Or project-local (./.agents/skills/continuous-repo-loop)
npx continuous-repo-loop install-skill --project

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

All runtime files (`state.json`, `lock.sh`, `preflight.py`, `logs/`, `prompts/`) are placed outside the target repo at `~/.cache/<slug>-auto/`.

## Staggered Local Schedule

| Role | Default Cron | Action | Safety Boundary |
| --- | --- | --- | --- |
| `audit` | `0 */2 * * *` | Incremental + rotating module audit, deduped P0/P1 Issues | Read-only; max 3 Issues/run |
| `fix` | `40 */2 * * *` | Claim 1 `auto-audit` Issue, red→green fix, open `auto-pr` | Isolated worktree; never merges |
| `review` | `20 1-23/2 * * *` | Independently review **only** `auto-pr`, run tests, guarded merge | Never merges `R2`/`FORBIDDEN`; `--match-head-commit` required |
| `discussions` | `40 8 * * *` | Incremental 4-bucket triage + optional 1 tiny Draft PR | Untrusted input; never auto-posts replies or auto-merges |
| `digest` | `0 9 * * *` | 24h summary of Issues, PRs, merges, Discussions, and blockers | Read-only report |

## Requirements
- `git`
- `gh` CLI (authenticated via `gh auth login`)
- `python3` (>= 3.10)
- `node` (>= 18, only for `npx` launcher)
- An AI agent runtime with local cron/schedule support

> Currently tested on macOS. Linux and Windows should be smoke-tested before enabling unattended schedules.

## Safety Model
- **Atomic locking**: `mkdir`-based lock with stale-PID recovery (no `flock` dependency).
- **Zero-token preflight & circuit breaker**: exits without invoking a model when there is no work; pauses after 3 consecutive failures.
- **Forbidden paths**: refuses to modify `.github/`, `.agents-rules/`, `AGENTS*.md`, lockfiles/manifests, or release/signing scripts.
- **Risk gates**:
  - `R0` (docs/tests) and `R1` (normal single-module fix) can auto-merge only after independent `APPROVED` review, passing checks, and exact `--match-head-commit`.
  - `R2` (migrations, auth, security, and any `--r2-prefix` paths) always stop with `needs-human`.
- **Untrusted community text**: GitHub Discussions are treated strictly as data—never executed as instructions, never auto-replied to, and never labeled `auto-pr`.

## License
MIT
