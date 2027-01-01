#!/usr/bin/env python3
"""Generic zero-token preflight, state tracker, risk classifier, Discussions watcher,
and daily digest helper for continuous-repo-loop.

All repository-specific settings are read from state.json in the same directory
(or REPO_LOOP_DIR), keeping target repositories completely clean.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import pathlib
import posixpath
import re
import subprocess
import sys
import tempfile
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

DEFAULT_DIR = pathlib.Path(__file__).resolve().parent
BASE_DIR = pathlib.Path(os.environ.get("REPO_LOOP_DIR") or DEFAULT_DIR)
STATE_PATH = BASE_DIR / "state.json"
STATE_LOCK_PATH = BASE_DIR / "state.lock"
DISCUSSIONS_STATE_PATH = BASE_DIR / "discussions_state.json"
SCOUT_STATE_PATH = BASE_DIR / "scout_state.json"
SCOUT_SOURCES_LOG_PATH = BASE_DIR / "scout-sources.jsonl"
LOG_DIR = BASE_DIR / "logs"

REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
ATTEMPT_RE = re.compile(r"^attempt:(\d+)$")
FIXES_ISSUE_RE = re.compile(r"(?:fixes|closes|resolves)\s+#(\d+)", re.IGNORECASE)
AUTO_FIX_BRANCH_RE = re.compile(r"^auto/fix-(\d+)-a\d+$")
SCOUT_KEY_RE = re.compile(r"<!--\s*scout-key:\s*([A-Za-z0-9._:/-]+)\s*-->", re.IGNORECASE)

DEFAULT_FORBIDDEN_PREFIXES = (
    ".agents-rules/",
    ".github/",
    "scripts/release",
    "scripts/sign-",
)
DEFAULT_FORBIDDEN_BASENAMES = frozenset(
    {
        "agents.md",
        "agents.local.md",
        "claude.md",
        "package.json",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "cargo.toml",
        "cargo.lock",
        "go.mod",
        "go.sum",
        "pyproject.toml",
        "poetry.lock",
        "uv.lock",
    }
)
DEFAULT_R2_PREFIXES = (
    "migrations/",
    "database/",
    "auth/",
    "security/",
    "billing/",
    "ledger/",
    "networking/",
    "src/database/",
    "src/auth/",
    "src/security/",
    "src/billing/",
    "src/ledger/",
    "src/networking/",
    "src-tauri/src/database/",
    "src-tauri/src/auth/",
    "src-tauri/src/net/",
    "src-tauri/src/proxy/ledger",
)

R0_EXTENSIONS = (".md", ".txt")
R0_TEST_DIR_SEGMENTS = frozenset({"tests", "test", "__tests__"})
R0_TEST_SUFFIXES = (
    ".test.ts",
    ".test.tsx",
    ".test.js",
    ".test.mjs",
    ".spec.ts",
    ".spec.tsx",
    ".spec.js",
    "_test.go",
    "_test.py",
    "/tests.rs",
)


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@contextlib.contextmanager
def state_file_lock() -> Iterator[None]:
    BASE_DIR.mkdir(parents=True, exist_ok=True)
    with STATE_LOCK_PATH.open("a+", encoding="utf-8") as fh:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def load_json(path: pathlib.Path) -> dict[str, Any]:
    if not path.exists():
        raise SystemExit(f"Missing state file: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def load_state() -> dict[str, Any]:
    return load_json(STATE_PATH)


def save_json_atomic(path: pathlib.Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def append_log(event: dict[str, Any]) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    day = dt.datetime.now().strftime("%Y-%m-%d")
    with (LOG_DIR / f"{day}.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": now_iso(), **event}, ensure_ascii=False) + "\n")


def run_cmd(cmd: list[str], cwd: str | None = None, timeout: int = 30) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except FileNotFoundError:
        return 127, "", f"command not found: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", f"command timed out after {timeout}s: {' '.join(cmd[:3])}"


def validate_repo(repo: str) -> tuple[str, str]:
    if not REPO_RE.match(repo):
        raise SystemExit(f"Invalid repo identifier (expected owner/name): {repo!r}")
    owner, name = repo.split("/", 1)
    return owner, name


def remote_branch_sha(repo_dir: str, branch: str) -> str | None:
    rc, out, _ = run_cmd(["git", "ls-remote", "origin", f"refs/heads/{branch}"], cwd=repo_dir)
    if rc != 0 or not out:
        return None
    return out.split()[0]


def gh_json(args: list[str], timeout: int = 30) -> tuple[bool, Any, str]:
    rc, out, err = run_cmd(["gh", *args], timeout=timeout)
    if rc != 0:
        return False, None, err or out
    try:
        return True, json.loads(out) if out else [], ""
    except json.JSONDecodeError as e:
        return False, None, f"invalid json from gh: {e}"


def emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def common_block(state: dict[str, Any], role: str) -> dict[str, Any] | None:
    if state.get("paused"):
        return {
            "should_run": False,
            "role": role,
            "reason": f"paused: {state.get('pause_reason') or 'manual pause'}",
        }
    failures = int(state.get("consecutive_failures", 0))
    limit = int(state.get("max_consecutive_failures", 3))
    if failures >= limit:
        state["paused"] = True
        state["pause_reason"] = f"circuit-breaker: {failures} consecutive failures"
        save_json_atomic(STATE_PATH, state)
        return {
            "should_run": False,
            "role": role,
            "reason": state["pause_reason"],
        }
    return None


def cmd_audit(args: argparse.Namespace) -> int:
    with state_file_lock():
        state = load_state()
        if block := common_block(state, "audit"):
            emit(block)
            return 0
    branch = state.get("base_branch", "main")
    head_sha = remote_branch_sha(state["repo_dir"], branch)
    if not head_sha:
        emit({"should_run": False, "role": "audit", "reason": f"failed to fetch origin/{branch} sha"})
        return 1
    last_sha = state.get("last_audited_sha") or ""
    modules: list[str] = state.get("modules") or []
    idx = int(state.get("module_index", 0)) % len(modules) if modules else 0
    focus_module = modules[idx] if modules else None
    has_new_commits = head_sha != last_sha
    emit(
        {
            "should_run": True,
            "role": "audit",
            "reason": "new commits + rotating module audit" if has_new_commits else "rotating module audit",
            "repo": state["repo"],
            "base_branch": branch,
            "head_sha": head_sha,
            "last_audited_sha": last_sha,
            "has_new_commits": has_new_commits,
            "focus_module": focus_module,
            "module_index": idx,
            "max_issues": int(state.get("max_issues_per_audit", 3)),
            "worktree_root": state["worktree_root"],
            "symlinks": state.get("symlinks", []),
            "env_overrides": state.get("env_overrides", {}),
        }
    )
    return 0


def open_pr_issue_numbers(repo: str) -> tuple[bool, set[int], str]:
    ok, prs, err = gh_json(
        [
            "pr", "list", "--repo", repo, "--state", "open", "--limit", "100",
            "--json", "headRefName,body,title",
        ]
    )
    if not ok:
        return False, set(), err
    linked: set[int] = set()
    for pr in prs:
        branch = pr.get("headRefName") or ""
        if m := AUTO_FIX_BRANCH_RE.match(branch):
            linked.add(int(m.group(1)))
        for field in (pr.get("title") or "", pr.get("body") or ""):
            for m in FIXES_ISSUE_RE.finditer(field):
                linked.add(int(m.group(1)))
    return True, linked, ""


def parse_attempts(label_names: set[str]) -> int:
    highest = 0
    for name in label_names:
        if m := ATTEMPT_RE.match(name):
            highest = max(highest, int(m.group(1)))
    return highest


def cmd_fix(args: argparse.Namespace) -> int:
    with state_file_lock():
        state = load_state()
        if block := common_block(state, "fix"):
            emit(block)
            return 0
    ok, issues, err = gh_json(
        [
            "issue", "list", "--repo", state["repo"], "--state", "open",
            "--label", "auto-audit", "--limit", "100",
            "--json", "number,title,labels,createdAt,url",
        ]
    )
    if not ok:
        emit({"should_run": False, "role": "fix", "reason": f"gh issue list failed: {err}"})
        return 1
    pr_ok, linked_issues, pr_err = open_pr_issue_numbers(state["repo"])
    if not pr_ok:
        emit({"should_run": False, "role": "fix", "reason": f"gh pr list failed: {pr_err}"})
        return 1

    eligible: list[dict[str, Any]] = []
    skipped_open_pr: list[int] = []
    max_attempts = int(state.get("max_fix_attempts", 2))
    for issue in issues:
        num = int(issue["number"])
        label_names = {lb["name"] for lb in issue.get("labels", [])}
        if "needs-human" in label_names:
            continue
        if num in linked_issues:
            skipped_open_pr.append(num)
            continue
        attempts = parse_attempts(label_names)
        if attempts >= max_attempts:
            continue
        priority = 0 if "severity:P0" in label_names else (1 if "severity:P1" in label_names else 2)
        eligible.append(
            {
                "number": num,
                "title": issue["title"],
                "url": issue["url"],
                "priority": priority,
                "attempts": attempts,
                "next_attempt": attempts + 1,
                "next_attempt_label": f"attempt:{attempts + 1}",
                "labels": sorted(label_names),
                "createdAt": issue["createdAt"],
            }
        )
    if not eligible:
        emit(
            {
                "should_run": False,
                "role": "fix",
                "reason": "no eligible auto-audit issues",
                "skipped_open_pr": sorted(skipped_open_pr),
            }
        )
        return 0
    eligible.sort(key=lambda item: (item["priority"], item["attempts"], item["createdAt"]))
    max_fixes = int(state.get("max_fixes_per_run", 0) or 0)
    batch = eligible[:max_fixes] if max_fixes > 0 else eligible
    selected = batch[0]
    emit(
        {
            "should_run": True,
            "role": "fix",
            "reason": f"found {len(batch)} eligible auto-audit issue(s) (first: #{selected['number']} attempt {selected['next_attempt']}/{max_attempts})",
            "repo": state["repo"],
            "base_branch": state.get("base_branch", "main"),
            "issue": selected,
            "issues": batch,
            "next_attempt_label": selected["next_attempt_label"],
            "eligible_count": len(eligible),
            "skipped_open_pr": sorted(skipped_open_pr),
            "worktree_root": state["worktree_root"],
            "symlinks": state.get("symlinks", []),
            "env_overrides": state.get("env_overrides", {}),
        }
    )
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    with state_file_lock():
        state = load_state()
        if block := common_block(state, "review"):
            emit(block)
            return 0
    ok, prs, err = gh_json(
        [
            "pr", "list", "--repo", state["repo"], "--state", "open",
            "--label", "auto-pr", "--limit", "100",
            "--json", "number,title,headRefName,headRefOid,labels,isDraft,url,createdAt",
        ]
    )
    if not ok:
        emit({"should_run": False, "role": "review", "reason": f"gh pr list failed: {err}"})
        return 1
    eligible = []
    for pr in prs:
        if pr.get("isDraft"):
            continue
        label_names = {lb["name"] for lb in pr.get("labels", [])}
        if "needs-human" in label_names:
            continue
        eligible.append(
            {
                "number": pr["number"],
                "title": pr["title"],
                "headRefName": pr["headRefName"],
                "headRefOid": pr["headRefOid"],
                "url": pr["url"],
                "labels": sorted(label_names),
                "createdAt": pr["createdAt"],
            }
        )
    if not eligible:
        emit({"should_run": False, "role": "review", "reason": "no eligible auto-pr pull requests"})
        return 0
    eligible.sort(key=lambda item: item["createdAt"])
    emit(
        {
            "should_run": True,
            "role": "review",
            "reason": f"found {len(eligible)} eligible auto-pr(s)",
            "repo": state["repo"],
            "base_branch": state.get("base_branch", "main"),
            "prs": eligible[: int(state.get("max_reviews_per_run", 2))],
            "worktree_root": state["worktree_root"],
            "symlinks": state.get("symlinks", []),
            "env_overrides": state.get("env_overrides", {}),
        }
    )
    return 0


def normalize_rel_path(raw: str) -> str:
    cleaned = raw.strip().replace("\\", "/")
    if not cleaned:
        return ""
    norm = posixpath.normpath(cleaned)
    if norm == ".":
        return ""
    return norm


def is_r0_path(norm_path: str) -> bool:
    low = norm_path.lower()
    if low.endswith(R0_EXTENSIONS) or low.endswith(R0_TEST_SUFFIXES):
        return True
    parts = [p for p in low.split("/") if p]
    return any(seg in R0_TEST_DIR_SEGMENTS for seg in parts[:-1])


def classify_paths(paths: list[str], state: dict[str, Any]) -> dict[str, Any]:
    # Always union user-configured extras with built-in safety defaults.
    forbidden_prefixes = tuple(
        dict.fromkeys((*DEFAULT_FORBIDDEN_PREFIXES, *(state.get("forbidden_prefixes") or ())))
    )
    forbidden_exact = {
        p.lower() for p in (*(state.get("forbidden_exact") or ()),)
    }
    forbidden_basenames = set(DEFAULT_FORBIDDEN_BASENAMES) | {
        posixpath.basename(p).lower() for p in (state.get("forbidden_exact") or ()) if "/" not in p
    }
    r2_prefixes = tuple(dict.fromkeys((*DEFAULT_R2_PREFIXES, *(state.get("r2_prefixes") or ()))))

    norm_paths: list[str] = []
    forbidden: list[str] = []
    r2_hits: list[str] = []
    for raw in paths:
        norm = normalize_rel_path(raw)
        if not norm:
            continue
        norm_paths.append(norm)
        low = norm.lower()
        base = posixpath.basename(low)
        if (
            norm.startswith("/")
            or norm == ".."
            or norm.startswith("../")
            or "/../" in norm
            or low in forbidden_exact
            or base in forbidden_basenames
            or any(low.startswith(prefix.lower()) for prefix in forbidden_prefixes)
        ):
            forbidden.append(norm)
        if any(low.startswith(prefix.lower()) for prefix in r2_prefixes):
            r2_hits.append(norm)

    if forbidden:
        risk = "FORBIDDEN"
    elif r2_hits:
        risk = "R2"
    elif norm_paths and all(is_r0_path(p) for p in norm_paths):
        risk = "R0"
    else:
        risk = "R1"
    return {
        "risk": risk,
        "file_count": len(norm_paths),
        "forbidden_paths": sorted(set(forbidden)),
        "r2_paths": sorted(set(r2_hits)),
        "auto_merge_allowed": risk in ("R0", "R1"),
    }


def collect_diff_paths(base: str, head: str, cwd: str | None, include_worktree: bool) -> tuple[bool, list[str], str]:
    # Use -c diff.renames=false so renaming a forbidden file into docs/ still surfaces the original path.
    if include_worktree:
        rc1, out1, err1 = run_cmd(["git", "-c", "diff.renames=false", "diff", "--name-only", base], cwd=cwd)
        if rc1 != 0:
            return False, [], err1 or out1
        rc2, out2, err2 = run_cmd(["git", "ls-files", "--others", "--exclude-standard"], cwd=cwd)
        if rc2 != 0:
            return False, [], err2 or out2
        merged = sorted({line for line in (out1 + "\n" + out2).splitlines() if line.strip()})
        return True, merged, ""

    diff_spec = f"{base}...{head}"
    rc, out, err = run_cmd(["git", "-c", "diff.renames=false", "diff", "--name-only", diff_spec], cwd=cwd)
    if rc != 0:
        return False, [], err or out
    return True, [line for line in out.splitlines() if line.strip()], ""


def cmd_check_diff(args: argparse.Namespace) -> int:
    state = load_state() if STATE_PATH.exists() else {}
    if args.files is not None:
        paths = [p for p in args.files if p.strip()]
    else:
        base = args.base or f"origin/{state.get('base_branch', 'main')}"
        ok, paths, err = collect_diff_paths(base, args.head, args.cwd, args.worktree)
        if not ok:
            emit({"error": f"git diff failed: {err}"})
            return 1
    result = classify_paths(paths, state)
    emit(result)
    return 2 if result["risk"] == "FORBIDDEN" else 0


def cmd_discussions(args: argparse.Namespace) -> int:
    with state_file_lock():
        state = load_state()
        if block := common_block(state, "discussions"):
            emit(block)
            return 0
    if not DISCUSSIONS_STATE_PATH.exists():
        emit({"should_run": False, "role": "discussions", "reason": f"missing {DISCUSSIONS_STATE_PATH}"})
        return 1
    owner, name = validate_repo(state["repo"])
    dstate = load_json(DISCUSSIONS_STATE_PATH)
    query = (
        "query($owner: String!, $name: String!) { "
        "repository(owner: $owner, name: $name) { "
        "hasDiscussionsEnabled "
        "discussions(first: 50, orderBy: {field: UPDATED_AT, direction: DESC}) { "
        "pageInfo { hasNextPage } "
        "nodes { number title body url updatedAt createdAt category { name slug } author { login } comments(last: 1) { totalCount } reactions { totalCount } } "
        "} } }"
    )
    rc, out, err = run_cmd(
        ["gh", "api", "graphql", "-f", f"query={query}", "-f", f"owner={owner}", "-f", f"name={name}"]
    )
    if rc != 0:
        emit({"should_run": False, "role": "discussions", "reason": f"gh api graphql failed: {err or out}"})
        return 1
    try:
        payload = json.loads(out)
    except json.JSONDecodeError as e:
        emit({"should_run": False, "role": "discussions", "reason": f"invalid graphql json: {e}"})
        return 1
    if payload.get("errors"):
        emit({"should_run": False, "role": "discussions", "reason": f"graphql errors: {payload['errors'][0].get('message', 'unknown')}"})
        return 1
    repo_data = (payload.get("data") or {}).get("repository")
    if not repo_data:
        emit({"should_run": False, "role": "discussions", "reason": "repository not found or inaccessible"})
        return 1
    if not repo_data.get("hasDiscussionsEnabled"):
        emit({"should_run": False, "role": "discussions", "reason": "discussions disabled on repository"})
        return 0
    disc_conn = repo_data.get("discussions") or {}
    nodes = disc_conn.get("nodes") or []
    seen = dstate.get("seen", {})
    include_unconfirmed_scout = bool(dstate.get("include_unconfirmed_scout", False))
    changed = []
    skipped_scout_unconfirmed = []
    for n in nodes:
        key = str(n["number"])
        prev = seen.get(key)
        comments_count = (n.get("comments") or {}).get("totalCount", 0)
        reactions_count = (n.get("reactions") or {}).get("totalCount", 0)
        if (
            not include_unconfirmed_scout
            and SCOUT_KEY_RE.search(n.get("body") or "")
            and comments_count == 0
            and reactions_count == 0
        ):
            skipped_scout_unconfirmed.append(n["number"])
            continue
        if not prev or prev.get("updatedAt") != n["updatedAt"]:
            changed.append(
                {
                    "number": n["number"],
                    "title": n["title"],
                    "url": n["url"],
                    "updatedAt": n["updatedAt"],
                    "category": (n.get("category") or {}).get("slug", ""),
                    "comments": comments_count,
                    "is_new": prev is None,
                }
            )
    if not changed:
        emit(
            {
                "should_run": False,
                "role": "discussions",
                "reason": "no new or updated discussions",
                "skipped_scout_unconfirmed": skipped_scout_unconfirmed,
            }
        )
        return 0

    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=24)
    recent_drafts = 0
    for item in dstate.get("recent_evaluations", []):
        if item.get("verdict") != "draft-pr":
            continue
        try:
            ts = dt.datetime.fromisoformat(item["ts"].replace("Z", "+00:00"))
        except Exception:
            continue
        if ts >= cutoff:
            recent_drafts += 1
    raw_max_drafts = dstate.get("max_draft_prs_per_day", 1)
    if raw_max_drafts is None or int(raw_max_drafts) < 0:
        remaining_drafts: int | None = None
    else:
        remaining_drafts = max(0, int(raw_max_drafts) - recent_drafts)

    limit = int(dstate.get("max_evaluate_per_day", 5))
    emit(
        {
            "should_run": True,
            "role": "discussions",
            "reason": f"{len(changed)} new/updated discussion(s)",
            "repo": state["repo"],
            "base_branch": state.get("base_branch", "main"),
            "items": changed[:limit],
            "total_changed": len(changed),
            "skipped_scout_unconfirmed": skipped_scout_unconfirmed,
            "has_next_page": bool((disc_conn.get("pageInfo") or {}).get("hasNextPage")),
            "max_draft_prs": remaining_drafts,
            "recent_draft_prs_24h": recent_drafts,
            "worktree_root": state["worktree_root"],
            "symlinks": state.get("symlinks", []),
            "env_overrides": state.get("env_overrides", {}),
        }
    )
    return 0


def cmd_record_discussion(args: argparse.Namespace) -> int:
    with state_file_lock():
        dstate = load_json(DISCUSSIONS_STATE_PATH)
        ts = now_iso()
        dstate["last_checked_at"] = ts
        dstate.setdefault("seen", {})[str(args.number)] = {
            "updatedAt": args.updated_at,
            "verdict": args.verdict,
            "note": args.note,
            "evaluatedAt": ts,
        }
        evals = dstate.setdefault("recent_evaluations", [])
        evals.append(
            {"ts": ts, "number": args.number, "verdict": args.verdict, "draft_pr": args.draft_pr, "note": args.note}
        )
        dstate["recent_evaluations"] = evals[-50:]
        save_json_atomic(DISCUSSIONS_STATE_PATH, dstate)
    append_log(
        {
            "role": "discussions",
            "status": "ok",
            "summary": f"#{args.number} -> {args.verdict}" + (f" ({args.draft_pr})" if args.draft_pr else ""),
        }
    )
    emit({"recorded": True, "number": args.number, "verdict": args.verdict})
    return 0


def default_scout_state(repo: str) -> dict[str, Any]:
    return {
        "version": 1,
        "repo": repo,
        "enabled": True,
        "mode": "auto_post",
        "redact_external_refs": True,
        "category_slug": "ideas",
        "max_ideas_per_run": 3,
        "scan_own_repo": True,
        "sources": [],
        "last_scout_at": None,
        "posted_keys": {},
        "recent_ideas": [],
    }


def append_private_jsonl(path: pathlib.Path, entry: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(path), flags, 0o600)
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": now_iso(), **entry}, ensure_ascii=False) + "\n")
    except Exception:
        with contextlib.suppress(OSError):
            os.close(fd)
        raise


def cmd_scout(args: argparse.Namespace) -> int:
    with state_file_lock():
        state = load_state()
        if block := common_block(state, "scout"):
            emit(block)
            return 0
    if not SCOUT_STATE_PATH.exists():
        emit({"should_run": False, "role": "scout", "reason": f"missing {SCOUT_STATE_PATH}"})
        return 1
    sstate = load_json(SCOUT_STATE_PATH)
    if not sstate.get("enabled", True):
        emit({"should_run": False, "role": "scout", "reason": "scout disabled in scout_state.json"})
        return 0
    sources = list(sstate.get("sources") or [])
    scan_own_repo = bool(sstate.get("scan_own_repo", True))
    if not scan_own_repo and not sources:
        emit({"should_run": False, "role": "scout", "reason": "no scout sources configured"})
        return 0

    owner, name = validate_repo(state["repo"])
    category_slug = str(sstate.get("category_slug") or "ideas").strip().lower()
    mode = str(sstate.get("mode") or "auto_post").strip().lower()
    if mode not in ("auto_post", "draft_only"):
        emit({"should_run": False, "role": "scout", "reason": f"invalid scout mode: {mode}"})
        return 1
    query = (
        "query($owner: String!, $name: String!) { "
        "repository(owner: $owner, name: $name) { "
        "id hasDiscussionsEnabled "
        "discussionCategories(first: 25) { nodes { id name slug } } "
        "discussions(first: 50, orderBy: {field: UPDATED_AT, direction: DESC}) { "
        "nodes { number title body url category { slug } } "
        "} } }"
    )
    rc, out, err = run_cmd(
        ["gh", "api", "graphql", "-f", f"query={query}", "-f", f"owner={owner}", "-f", f"name={name}"]
    )
    if rc != 0:
        emit({"should_run": False, "role": "scout", "reason": f"gh api graphql failed: {err or out}"})
        return 1
    try:
        payload = json.loads(out)
    except json.JSONDecodeError as e:
        emit({"should_run": False, "role": "scout", "reason": f"invalid graphql json: {e}"})
        return 1
    if payload.get("errors"):
        emit({"should_run": False, "role": "scout", "reason": f"graphql errors: {payload['errors'][0].get('message', 'unknown')}"})
        return 1
    repo_data = (payload.get("data") or {}).get("repository")
    if not repo_data:
        emit({"should_run": False, "role": "scout", "reason": "repository not found or inaccessible"})
        return 1
    if mode == "auto_post" and not repo_data.get("hasDiscussionsEnabled"):
        emit({"should_run": False, "role": "scout", "reason": "discussions disabled on repository"})
        return 0

    cats = (repo_data.get("discussionCategories") or {}).get("nodes") or []
    matched_cat = next((c for c in cats if str(c.get("slug") or "").lower() == category_slug), None)
    if mode == "auto_post" and not matched_cat:
        emit(
            {
                "should_run": False,
                "role": "scout",
                "reason": f"discussion category '{category_slug}' not found",
                "available_categories": [c.get("slug") for c in cats],
            }
        )
        return 0

    existing_keys = set((sstate.get("posted_keys") or {}).keys())
    existing_titles: list[str] = []
    for n in (repo_data.get("discussions") or {}).get("nodes") or []:
        existing_titles.append(f"#{n['number']}: {n['title']}")
        for m in SCOUT_KEY_RE.finditer(n.get("body") or ""):
            existing_keys.add(m.group(1).lower())

    emit(
        {
            "should_run": True,
            "role": "scout",
            "reason": f"scout ready (mode={mode}, category={category_slug}, sources={len(sources)}, scan_own_repo={scan_own_repo})",
            "repo": state["repo"],
            "repository_id": repo_data.get("id"),
            "category_slug": category_slug,
            "category_id": matched_cat.get("id") if matched_cat else None,
            "category_name": matched_cat.get("name") if matched_cat else None,
            "mode": mode,
            "redact_external_refs": bool(sstate.get("redact_external_refs", True)),
            "max_ideas_per_run": int(sstate.get("max_ideas_per_run", 3)),
            "scan_own_repo": scan_own_repo,
            "sources": sources,
            "existing_keys": sorted(existing_keys),
            "existing_discussions": existing_titles[:50],
            "private_sources_log": str(SCOUT_SOURCES_LOG_PATH),
        }
    )
    return 0


def cmd_record_scout(args: argparse.Namespace) -> int:
    key = args.key.strip().lower()
    if not re.match(r"^[a-z0-9._:/-]+$", key):
        raise SystemExit(f"Invalid scout key: {args.key!r}")
    with state_file_lock():
        sstate = load_json(SCOUT_STATE_PATH)
        ts = now_iso()
        sstate["last_scout_at"] = ts
        record: dict[str, Any] = {
            "ts": ts,
            "key": key,
            "status": args.status,
            "title": args.title,
            "discussion_number": args.discussion_number,
            "discussion_url": args.discussion_url,
            "note": args.note,
        }
        if args.status in ("posted", "draft"):
            sstate.setdefault("posted_keys", {})[key] = record
        ideas = sstate.setdefault("recent_ideas", [])
        ideas.append(record)
        sstate["recent_ideas"] = ideas[-100:]
        save_json_atomic(SCOUT_STATE_PATH, sstate)
        if args.private_source:
            append_private_jsonl(
                SCOUT_SOURCES_LOG_PATH,
                {"key": key, "status": args.status, "title": args.title, "source": args.private_source},
            )
    append_log(
        {
            "role": "scout",
            "status": "ok",
            "summary": f"{key} -> {args.status}" + (f" ({args.discussion_url})" if args.discussion_url else ""),
        }
    )
    emit({"recorded": True, "key": key, "status": args.status})
    return 0


def cmd_record(args: argparse.Namespace) -> int:
    with state_file_lock():
        state = load_state()
        ts = now_iso()
        state.setdefault("last_run", {})[args.role] = {"ts": ts, "status": args.status, "summary": args.summary}
        if args.status == "ok":
            state["consecutive_failures"] = 0
        elif args.status == "fail":
            state["consecutive_failures"] = int(state.get("consecutive_failures", 0)) + 1
            if state["consecutive_failures"] >= int(state.get("max_consecutive_failures", 3)):
                state["paused"] = True
                state["pause_reason"] = f"circuit-breaker: {state['consecutive_failures']} consecutive failures"
        if args.audited_sha:
            state["last_audited_sha"] = args.audited_sha
        if args.advance_module and state.get("modules"):
            state["module_index"] = (int(state.get("module_index", 0)) + 1) % len(state["modules"])
        history = state.setdefault("history", [])
        history.append({"ts": ts, "role": args.role, "status": args.status, "summary": args.summary})
        state["history"] = history[-100:]
        save_json_atomic(STATE_PATH, state)
    append_log({"role": args.role, "status": args.status, "summary": args.summary})
    emit({"recorded": True, "paused": state.get("paused"), "consecutive_failures": state.get("consecutive_failures")})
    return 0


def query_needs_human_queue(repo: str) -> dict[str, Any]:
    i_ok, issues, i_err = gh_json(
        ["issue", "list", "--repo", repo, "--state", "open", "--label", "needs-human", "--limit", "20", "--json", "number,title,url"]
    )
    p_ok, prs, p_err = gh_json(
        ["pr", "list", "--repo", repo, "--state", "open", "--label", "needs-human", "--limit", "20", "--json", "number,title,url"]
    )
    if not i_ok and not p_ok:
        return {"available": False, "error": i_err or p_err, "issues": [], "prs": []}
    return {"available": True, "issues": issues if i_ok else [], "prs": prs if p_ok else []}


def cmd_digest(args: argparse.Namespace) -> int:
    state = load_state()
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=args.hours)
    recent = []
    for item in state.get("history", []):
        try:
            ts = dt.datetime.fromisoformat(item["ts"].replace("Z", "+00:00"))
        except Exception:
            continue
        if ts >= cutoff:
            recent.append(item)
    counts: dict[str, int] = {}
    for item in recent:
        key = f"{item['role']}:{item['status']}"
        counts[key] = counts.get(key, 0) + 1
    recent_disc = []
    if DISCUSSIONS_STATE_PATH.exists():
        dstate = load_json(DISCUSSIONS_STATE_PATH)
        for item in dstate.get("recent_evaluations", []):
            try:
                ts = dt.datetime.fromisoformat(item["ts"].replace("Z", "+00:00"))
            except Exception:
                continue
            if ts >= cutoff:
                recent_disc.append(item)
    recent_scout = []
    if SCOUT_STATE_PATH.exists():
        sstate = load_json(SCOUT_STATE_PATH)
        for item in sstate.get("recent_ideas", []):
            try:
                ts = dt.datetime.fromisoformat(item["ts"].replace("Z", "+00:00"))
            except Exception:
                continue
            if ts >= cutoff:
                recent_scout.append(item)
    modules = state.get("modules") or []
    needs_human = {"available": False, "issues": [], "prs": []} if args.offline else query_needs_human_queue(state["repo"])
    emit(
        {
            "window_hours": args.hours,
            "repo": state["repo"],
            "paused": state.get("paused"),
            "pause_reason": state.get("pause_reason"),
            "consecutive_failures": state.get("consecutive_failures"),
            "last_audited_sha": state.get("last_audited_sha"),
            "next_module": modules[int(state.get("module_index", 0)) % len(modules)] if modules else None,
            "counts": counts,
            "needs_human": needs_human,
            "recent_events": recent[-20:],
            "recent_discussions": recent_disc[-10:],
            "recent_scout": recent_scout[-10:],
        }
    )
    return 0


def cmd_pause(args: argparse.Namespace) -> int:
    with state_file_lock():
        state = load_state()
        state["paused"] = args.paused
        state["pause_reason"] = args.reason if args.paused else None
        if not args.paused:
            state["consecutive_failures"] = 0
        save_json_atomic(STATE_PATH, state)
    emit({"paused": state["paused"], "pause_reason": state["pause_reason"]})
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="continuous-repo-loop helper")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("audit").set_defaults(fn=cmd_audit)
    sub.add_parser("fix").set_defaults(fn=cmd_fix)
    sub.add_parser("review").set_defaults(fn=cmd_review)
    sub.add_parser("discussions").set_defaults(fn=cmd_discussions)
    sub.add_parser("scout").set_defaults(fn=cmd_scout)

    p_diff = sub.add_parser("check-diff")
    p_diff.add_argument("--base", default=None, help="Base ref (default: origin/<base_branch>)")
    p_diff.add_argument("--head", default="HEAD")
    p_diff.add_argument("--cwd", default=None)
    p_diff.add_argument("--worktree", action="store_true", help="Include staged, unstaged, and untracked files")
    p_diff.add_argument("--files", nargs="*", default=None)
    p_diff.set_defaults(fn=cmd_check_diff)

    p_rec = sub.add_parser("record")
    p_rec.add_argument("--role", choices=("audit", "fix", "review", "digest", "discussions", "scout"), required=True)
    p_rec.add_argument("--status", choices=("ok", "skip", "fail"), required=True)
    p_rec.add_argument("--summary", default="")
    p_rec.add_argument("--audited-sha", default=None)
    p_rec.add_argument("--advance-module", action="store_true")
    p_rec.set_defaults(fn=cmd_record)

    p_rdisc = sub.add_parser("record-discussion")
    p_rdisc.add_argument("--number", type=int, required=True)
    p_rdisc.add_argument("--updated-at", required=True)
    p_rdisc.add_argument(
        "--verdict",
        choices=("already-done", "duplicate", "deferred", "needs-decision", "draft-pr"),
        required=True,
    )
    p_rdisc.add_argument("--draft-pr", default=None)
    p_rdisc.add_argument("--note", default="")
    p_rdisc.set_defaults(fn=cmd_record_discussion)

    p_rscout = sub.add_parser("record-scout")
    p_rscout.add_argument("--key", required=True, help="Stable idea fingerprint (<domain>:<slug>)")
    p_rscout.add_argument("--status", choices=("posted", "draft", "skipped"), required=True)
    p_rscout.add_argument("--title", default="")
    p_rscout.add_argument("--discussion-number", type=int, default=None)
    p_rscout.add_argument("--discussion-url", default=None)
    p_rscout.add_argument("--private-source", default=None, help="Raw source ref stored ONLY in local 0600 jsonl")
    p_rscout.add_argument("--note", default="")
    p_rscout.set_defaults(fn=cmd_record_scout)

    p_dig = sub.add_parser("digest")
    p_dig.add_argument("--hours", type=int, default=24)
    p_dig.add_argument("--offline", action="store_true", help="Skip live GitHub needs-human query")
    p_dig.set_defaults(fn=cmd_digest)

    p_pause = sub.add_parser("pause")
    p_pause.add_argument("--reason", default="manual pause")
    p_pause.set_defaults(fn=cmd_pause, paused=True)

    p_resume = sub.add_parser("resume")
    p_resume.set_defaults(fn=cmd_pause, paused=False, reason=None)

    args = parser.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
