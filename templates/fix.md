# continuous-repo-loop: Fix (`__REPO__`)

Default cron: `40 */2 * * *`.

## Hard Boundaries
- Process **all** eligible `auto-audit` Issues returned in `issues` (highest priority first; optional `max_fixes_per_run` in `state.json`, default `0` = unlimited). `preflight.py fix` automatically skips Issues that already have an open linked PR or `needs-human`.
- **One isolated worktree and one PR per Issue**—never mix multiple Issues into one PR. A failure or `FORBIDDEN` hit on one Issue must never stop the remaining Issues in the batch.
- Never modify `__REPO_DIR__`, never merge PRs, never edit forbidden paths (`.github/`, `.agents-rules/`, `AGENTS*.md`, lockfiles/manifests, release/signing scripts).
- Remember: symlinked dependency/cache directories share storage with `__REPO_DIR__`—do not install/upgrade packages or mutate caches inside them.
- Never include competitor names, secrets, or local absolute paths in commits or PR bodies.
- Always use single-quoted heredocs (`<<'EOF'`) when writing PR/Issue bodies containing backticks.
- If `lock.sh` exits with code `10` (`BUSY`), stop cleanly without recording `fail`.

## Steps
1. Acquire the shared lock for the **entire run** and list all eligible Issues:
   ```bash
   "__BASE_DIR__/lock.sh" acquire fix $$
   trap '"__BASE_DIR__/lock.sh" release $$ || true' EXIT INT TERM
   python3 "__BASE_DIR__/preflight.py" fix
   ```
   Stop immediately if `should_run` is `false`.
2. Fetch `origin/__BASE_BRANCH__` once, then loop sequentially over every item in `issues` (steps 3–6):
   ```bash
   git -C "__REPO_DIR__" fetch origin "__BASE_BRANCH__"
   ```
3. Label the Issue with its `next_attempt_label` (`attempt:1`, `attempt:2`, ...), create a clean isolated branch & worktree (remove any stale directory first), and symlink configured build deps:
   ```bash
   gh issue edit "<num>" --repo "__REPO__" --add-label "<next_attempt_label>"
   WT="__WORKTREE_ROOT__/fix-<num>"
   BR="auto/fix-<num>-a<next_attempt>"
   git -C "__REPO_DIR__" worktree remove --force "$WT" 2>/dev/null || true
   git -C "__REPO_DIR__" branch -D "$BR" 2>/dev/null || true
   mkdir -p "__WORKTREE_ROOT__"
   git -C "__REPO_DIR__" worktree add "$WT" -b "$BR" "origin/__BASE_BRANCH__"
   __SYMLINK_BLOCK__
   ```
4. Red → green minimal fix:
   - Write a failing regression test first and confirm it fails for the expected reason.
   - Apply the minimal fix and re-run targeted tests + type/lint checks (apply any `env_overrides` from `state.json`).
   - Run **pre-commit** risk classification including staged, unstaged, and untracked files:
     ```bash
     python3 "__BASE_DIR__/preflight.py" check-diff --worktree --base "origin/__BASE_BRANCH__" --cwd "$WT"
     ```
     If `risk == "FORBIDDEN"`, abort this Issue, comment on it, add `needs-human`, clean up `$WT`, and move on to the next Issue.
5. Commit, re-verify **post-commit** `check-diff`, push, and open PR:
   - Commit body records why, exact commands & pass/fail counts, red-before-fix failure line, and untested boundaries (no local absolute paths).
   - Re-run:
     ```bash
     python3 "__BASE_DIR__/preflight.py" check-diff --base "origin/__BASE_BRANCH__" --head HEAD --cwd "$WT"
     ```
   - Open PR against `__BASE_BRANCH__` with `Fixes #<num>`, labels `auto-pr` and `risk:<R>`.
   - If `risk == "R2"`, add `--label "needs-human"` to **both** the PR and the Issue so the loop does not auto-merge or retry it.
6. On failure / unreproducible bug: comment reason on the Issue; if `next_attempt >= max_fix_attempts`, add `needs-human`. Always clean up `$WT` after each Issue:
   ```bash
   git -C "__REPO_DIR__" worktree remove --force "$WT" || true
   ```
7. After processing every Issue in `issues`, record the run summary once (use `--status fail` only if the entire run failed due to environment breakage or every Issue failed):
   ```bash
   python3 "__BASE_DIR__/preflight.py" record --role fix --status ok --summary "processed N/M: #<num>-><pr_url> (risk:<R>), ..."
   ```
