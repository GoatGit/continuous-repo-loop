# continuous-repo-loop: Review & Guarded Merge (`__REPO__`)

Default cron: `20 1-23/2 * * *`.

## Hard Boundaries
- Review **only** open, non-draft PRs labeled `auto-pr` and **without** `needs-human` (never touch Dependabot or human PRs).
- Never merge `risk:R2`, `FORBIDDEN`, or failing PRs.
- Always pass `--match-head-commit <exact headRefOid>` when merging; never bypass branch protection.
- Never trust the PR description as proof—inspect the diff independently and re-run checks yourself.
- Never include competitor names, secrets, or local absolute paths in comments.

## Steps
1. Acquire lock and fetch eligible PRs:
   ```bash
   "__BASE_DIR__/lock.sh" run review python3 "__BASE_DIR__/preflight.py" review
   ```
   Stop immediately if `should_run` is `false`.
2. For each PR, create an isolated detached worktree at `headRefOid` and symlink build deps:
   ```bash
   git -C "__REPO_DIR__" fetch origin "__BASE_BRANCH__" "refs/pull/<pr>/head"
   WT="__WORKTREE_ROOT__/review-<pr>"
   mkdir -p "__WORKTREE_ROOT__"
   git -C "__REPO_DIR__" worktree add --detach "$WT" "<headRefOid>"
   __SYMLINK_BLOCK__
   ```
3. Classify diff risk:
   ```bash
   python3 "__BASE_DIR__/preflight.py" check-diff --base "origin/__BASE_BRANCH__" --head "<headRefOid>" --cwd "$WT"
   ```
   If `FORBIDDEN`, comment refusal, add `needs-human`, clean up `$WT`.
4. Perform an **independent read-only diff review** (`origin/__BASE_BRANCH__...HEAD`) checking edge cases, races, cascades, error handling, hygiene, and test strength—plus independently re-run targeted tests and static checks.
5. Decide:
   - Any P0/P1 or failing check → comment findings (`file:line`), add `needs-human`, **do not merge**.
   - `APPROVED` + `risk:R2` → comment `VERDICT: APPROVED (R2 — awaiting human merge)`, add `needs-human`, **do not merge**.
   - `APPROVED` + `risk:R0`/`risk:R1` + checks green → comment evidence (using `<<'EOF'`), then merge:
     ```bash
     gh pr merge "<pr>" --repo "__REPO__" --squash --delete-branch --match-head-commit "<headRefOid>"
     ```
     If branch protection rejects the merge, add `needs-human` and post the exact error text (do not bypass).
6. Clean up `$WT` and record state:
   ```bash
   git -C "__REPO_DIR__" worktree remove --force "$WT" || true
   python3 "__BASE_DIR__/preflight.py" record --role review --status ok --summary "PR #<pr> <verdict> (<status>)"
   ```
