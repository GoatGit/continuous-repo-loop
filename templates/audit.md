# continuous-repo-loop: Audit (`__REPO__`)

Default cron: `0 */2 * * *`.

## Hard Boundaries
- Strictly **read-only**: never edit files, never open PRs, never touch `__REPO_DIR__`.
- Never include competitor names, secrets, or local absolute paths in public Issues.
- Create at most `max_issues` verified `severity:P0` / `severity:P1` Issues per run (no P2/style noise).
- If `lock.sh` exits with code `10` (`BUSY`), stop cleanly without recording `fail`.

## Steps
1. Acquire the shared lock for the **entire run** (use the agent shell PID or wrap the full step sequence) and run preflight:
   ```bash
   "__BASE_DIR__/lock.sh" acquire audit $$
   trap '"__BASE_DIR__/lock.sh" release $$ || true' EXIT INT TERM
   python3 "__BASE_DIR__/preflight.py" audit
   ```
   Stop immediately (still releasing the lock) if `should_run` is `false`.
2. Create an isolated detached worktree from `origin/__BASE_BRANCH__`:
   ```bash
   git -C "__REPO_DIR__" fetch origin "__BASE_BRANCH__"
   WT="__WORKTREE_ROOT__/audit-$(date +%Y%m%d-%H%M%S)"
   mkdir -p "__WORKTREE_ROOT__"
   git -C "__REPO_DIR__" worktree add --detach "$WT" "origin/__BASE_BRANCH__"
   ```
3. Audit scope:
   - If `has_new_commits == true` **and** `last_audited_sha` is non-empty, review incremental `last_audited_sha..head_sha` (skip range diff if `last_audited_sha` is empty).
   - Always review the rotating `focus_module` for real P0/P1 defects (security, credential leaks, SSRF/path traversal, billing/accounting errors, races/TOCTOU, resource leaks, silent swallowed errors, data loss).
4. Re-verify exact `file:line` citations directly in `$WT` before filing. Generate fingerprint `<file_rel>:<symbol>:<bug_kind>` and deduplicate across open and closed Issues:
   ```bash
   gh issue list --repo "__REPO__" --state all --search "audit-key: <fingerprint>" --json number,state,title
   ```
   (GitHub search indexing can lag slightly; also inspect recent open `auto-audit` Issues before creating a duplicate.)
   File unique findings using single-quoted heredoc `<<'EOF'` with **required labels** `--label "auto-audit" --label "severity:P0"` (or `severity:P1`), containing `<!-- audit-key: <fingerprint> -->`, trigger condition, impact, minimal fix direction, and failing regression test idea.
5. Always clean up `$WT`, record state, and release the lock:
   ```bash
   git -C "__REPO_DIR__" worktree remove --force "$WT" || true
   python3 "__BASE_DIR__/preflight.py" record --role audit --status ok \
     --audited-sha "<head_sha>" --advance-module --summary "created N issue(s), module=<focus_module>"
   ```
   On unexpected failure, record `--status fail --summary "<reason>"` (3 consecutive failures trip the circuit breaker).
