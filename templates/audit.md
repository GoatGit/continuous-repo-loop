# continuous-repo-loop: Audit (`__REPO__`)

Default cron: `0 */2 * * *`.

## Hard Boundaries
- Strictly **read-only**: never edit files, never open PRs, never touch `__REPO_DIR__`.
- Never include competitor names, secrets, or local absolute paths in public Issues.
- Create at most `max_issues` verified `severity:P0` / `severity:P1` Issues per run (no P2/style noise).

## Steps
1. Acquire lock and run preflight:
   ```bash
   "__BASE_DIR__/lock.sh" run audit python3 "__BASE_DIR__/preflight.py" audit
   ```
   Stop immediately if `should_run` is `false`.
2. Create an isolated detached worktree from `origin/__BASE_BRANCH__`:
   ```bash
   git -C "__REPO_DIR__" fetch origin "__BASE_BRANCH__"
   WT="__WORKTREE_ROOT__/audit-$(date +%Y%m%d-%H%M%S)"
   mkdir -p "__WORKTREE_ROOT__"
   git -C "__REPO_DIR__" worktree add --detach "$WT" "origin/__BASE_BRANCH__"
   ```
3. Audit scope:
   - If `has_new_commits == true`, review incremental `last_audited_sha..head_sha`.
   - Always review the rotating `focus_module` for real P0/P1 bugs (security, credential leaks, SSRF/path traversal, billing/hold errors, races/TOCTOU, resource leaks, silent swallowed errors, data loss).
4. Re-verify exact `file:line` citations directly in `$WT` before filing. Generate fingerprint `<file_rel>:<symbol>:<bug_kind>` and deduplicate across ALL Issues:
   ```bash
   gh issue list --repo "__REPO__" --state all --search "audit-key: <fingerprint>" --json number,state,title
   ```
   File unique findings using single-quoted heredoc `<<'EOF'` containing `<!-- audit-key: <fingerprint> -->`, trigger condition, impact, minimal fix direction, and failing regression test idea.
5. Always clean up `$WT` and record state:
   ```bash
   git -C "__REPO_DIR__" worktree remove --force "$WT" || true
   python3 "__BASE_DIR__/preflight.py" record --role audit --status ok \
     --audited-sha "<head_sha>" --advance-module --summary "created N issue(s), module=<focus_module>"
   ```
   On unexpected failure, record `--status fail --summary "<reason>"` (3 consecutive failures trip the circuit breaker).
