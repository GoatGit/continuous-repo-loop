# continuous-repo-loop: Fix (`__REPO__`)

Default cron: `40 */2 * * *`.

## Hard Boundaries
- Claim **1** eligible `auto-audit` Issue per run (highest priority first).
- Never modify `__REPO_DIR__`, never merge PRs, never edit forbidden paths (`.github/`, `.agents-rules/`, `AGENTS*.md`, lockfiles/manifests, release/signing scripts).
- Never include competitor names, secrets, or local absolute paths in commits or PR bodies.
- Always use single-quoted heredocs (`<<'EOF'`) when writing PR/Issue bodies containing backticks.

## Steps
1. Acquire lock and select an Issue:
   ```bash
   "__BASE_DIR__/lock.sh" run fix python3 "__BASE_DIR__/preflight.py" fix
   ```
   Stop immediately if `should_run` is `false`.
2. Label the Issue with `next_attempt_label` (`attempt:1` or `attempt:2`), fetch `origin/__BASE_BRANCH__`, create an isolated branch & worktree, and link configured build deps:
   ```bash
   gh issue edit "<num>" --repo "__REPO__" --add-label "<next_attempt_label>"
   git -C "__REPO_DIR__" fetch origin "__BASE_BRANCH__"
   WT="__WORKTREE_ROOT__/fix-<num>"
   BR="auto/fix-<num>-a<attempt>"
   mkdir -p "__WORKTREE_ROOT__"
   git -C "__REPO_DIR__" worktree add "$WT" -b "$BR" "origin/__BASE_BRANCH__"
   __SYMLINK_BLOCK__
   ```
3. Red → green minimal fix:
   - Write a failing regression test first and confirm it fails for the expected reason.
   - Apply the minimal fix and re-run targeted tests + type/lint checks (apply any `env_overrides` from `state.json`).
   - Run risk classification:
     ```bash
     python3 "__BASE_DIR__/preflight.py" check-diff --base "origin/__BASE_BRANCH__" --head HEAD --cwd "$WT"
     ```
     If `risk == "FORBIDDEN"`, abort, comment on the Issue, and add `needs-human`.
4. Commit, push, and open PR:
   - Commit body records why, exact commands & pass/fail counts, red-before-fix failure line, and untested boundaries (no local absolute paths).
   - Open PR against `__BASE_BRANCH__` with `Fixes #<num>`, labels `auto-pr` and `risk:<R>` (plus `needs-human` if `risk:R2`).
5. On failure/unreproducible bug: comment reason on Issue; if `attempt:2`, add `needs-human`.
6. Clean up `$WT` and record state:
   ```bash
   git -C "__REPO_DIR__" worktree remove --force "$WT" || true
   python3 "__BASE_DIR__/preflight.py" record --role fix --status ok --summary "issue #<num> -> <pr_url> (risk:<R>)"
   ```
