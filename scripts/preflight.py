#!/usr/bin/env python3
"""Generic zero-token preflight, state tracker, risk classifier, Discussions watcher,
and daily digest helper for continuous-repo-loop.

All repository-specific settings are read from state.json in the same directory
(or REPO_LOOP_DIR), keeping target repositories completely clean.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import subprocess
import sys
from typing import Any

DEFAULT_DIR = pathlib.Path(__file__).resolve().parent
BASE_DIR = pathlib.Path(os.environ.get("REPO_LOOP_DIR", DEFAULT_DIR))
STATE_PATH = BASE_DIR / "state.json"
DISCUSSIONS_STATE_PATH = BASE_DIR / "discussions_state.json"
LOG_DIR = BASE_DIR / "logs"

DEFAULT_FORBIDDEN_PREFIXES = (
    ".agents-rules/",
    ".github/",
    "AGENTS.md",
    "AGENTS.local.md",
    "CLAUDE.md",
    "scripts/release",
    "scripts/sign-",
)
DEFAULT_FORBIDDEN_EXACT = (
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "Cargo.toml",
    "Cargo.lock",
    "src-tauri/Cargo.toml",
    "src-tauri/Cargo.lock",
    "go.mod",
    "go.sum",
    "pyproject.toml",
    "poetry.lock",
    "uv.lock",
)
DEFAULT_R2_PREFIXES = (
    "migrations/",
    "database/",
    "auth/",
    "security/",
    "src/database/",
    "src/auth/",
    "src-tauri/src/database/",
    "src-tauri/src/auth/",
)
R0_EXTENSIONS = (".md", ".txt")
R0_TEST_MARKERS = ("tests/", "test/", "/tests.rs", ".test.ts", ".test.tsx", ".spec.ts", "_test.go", "_test.py")


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def load_state() -> dict[str, Any]:
    if not STATE_PATH.exists():
        raise SystemExit(f"Missing state file: {STATE_PATH}")
    return json.loads(STATE_PATH.read_text(encoding="utf-8"))


def save_json_atomic(path: pathlib.Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def append_log(event: dict[str, Any]) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    day = dt.datetime.now().strftime("%Y-%m-%d")
    with (LOG_DIR / f"{day}.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": now_iso(), **event}, ensure_ascii=False) + "\n")


def run_cmd(cmd: list[str], cwd: str | None = None) -> tuple[int, str, str]:
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def remote_branch_sha(repo_dir: str, branch: str) -> str | None:
    rc, out, _ = run_cmd(["git", "ls-remote", "origin", f"refs/heads/{branch}"], cwd=repo_dir)
    if rc != 0 or not out:
        return None
    return out.split()[0]


def gh_json(args: list[str]) -> tuple[bool, Any, str]:
    rc, out, err = run_cmd(["gh", *args])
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


def cmd_fix(args: argparse.Namespace) -> int:
    state = load_state()
    if block := common_block(state, "fix"):
        emit(block)
        return 0
    ok, issues, err = gh_json(
        [
            "issue", "list", "--repo", state["repo"], "--state", "open",
            "--label", "auto-audit", "--limit", "30",
            "--json", "number,title,labels,createdAt,url",
        ]
    )
    if not ok:
        emit({"should_run": False, "role": "fix", "reason": f"gh issue list failed: {err}"})
        return 1
    eligible: list[dict[str, Any]] = []
    max_attempts = int(state.get("max_fix_attempts", 2))
    for issue in issues:
        label_names = {lb["name"] for lb in issue.get("labels", [])}
        if "needs-human" in label_names:
            continue
        attempts = 2 if "attempt:2" in label_names else (1 if "attempt:1" in label_names else 0)
        if attempts >= max_attempts:
            continue
        priority = 0 if "severity:P0" in label_names else (1 if "severity:P1" in label_names else 2)
        eligible.append(
            {
                "number": issue["number"],
                "title": issue["title"],
                "url": issue["url"],
                "priority": priority,
                "attempts": attempts,
                "labels": sorted(label_names),
                "createdAt": issue["createdAt"],
            }
        )
    if not eligible:
        emit({"should_run": False, "role": "fix", "reason": "no eligible auto-audit issues"})
        return 0
    eligible.sort(key=lambda item: (item["priority"], item["attempts"], item["createdAt"]))
    selected = eligible[0]
    emit(
        {
            "should_run": True,
            "role": "fix",
            "reason": f"selected issue #{selected['number']} (attempt {selected['attempts'] + 1}/{max_attempts})",
            "repo": state["repo"],
            "base_branch": state.get("base_branch", "main"),
            "issue": selected,
            "next_attempt_label": f"attempt:{selected['attempts'] + 1}",
            "eligible_count": len(eligible),
            "worktree_root": state["worktree_root"],
            "symlinks": state.get("symlinks", []),
            "env_overrides": state.get("env_overrides", {}),
        }
    )
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    state = load_state()
    if block := common_block(state, "review"):
        emit(block)
        return 0
    ok, prs, err = gh_json(
        [
            "pr", "list", "--repo", state["repo"], "--state", "open",
            "--label", "auto-pr", "--limit", "20",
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


def classify_paths(paths: list[str], state: dict[str, Any]) -> dict[str, Any]:
    forbidden_prefixes = tuple(state.get("forbidden_prefixes") or DEFAULT_FORBIDDEN_PREFIXES)
    forbidden_exact = set(state.get("forbidden_exact") or DEFAULT_FORBIDDEN_EXACT)
    r2_prefixes = tuple(state.get("r2_prefixes") or DEFAULT_R2_PREFIXES)

    forbidden: list[str] = []
    r2_hits: list[str] = []
    for raw in paths:
        p = raw.strip()
        if not p:
            continue
        if p in forbidden_exact or any(p.startswith(prefix) for prefix in forbidden_prefixes):
            forbidden.append(p)
        if any(p.startswith(pat) for pat in r2_prefixes):
            r2_hits.append(p)

    if forbidden:
        risk = "FORBIDDEN"
    elif r2_hits:
        risk = "R2"
    elif paths and all(p.endswith(R0_EXTENSIONS) or any(m in p for m in R0_TEST_MARKERS) for p in paths):
        risk = "R0"
    else:
        risk = "R1"
    return {
        "risk": risk,
        "file_count": len(paths),
        "forbidden_paths": forbidden,
        "r2_paths": r2_hits,
        "auto_merge_allowed": risk in ("R0", "R1"),
    }


def cmd_check_diff(args: argparse.Namespace) -> int:
    state = load_state() if STATE_PATH.exists() else {}
    if args.files:
        paths = [p for p in args.files if p.strip()]
    else:
        rc, out, err = run_cmd(["git", "diff", "--name-only", f"{args.base}..{args.head}"], cwd=args.cwd)
        if rc != 0:
            emit({"error": f"git diff failed: {err or out}"})
            return 1
        paths = [line for line in out.splitlines() if line.strip()]
    result = classify_paths(paths, state)
    emit(result)
    return 2 if result["risk"] == "FORBIDDEN" else 0


def cmd_discussions(args: argparse.Namespace) -> int:
    state = load_state()
    if block := common_block(state, "discussions"):
        emit(block)
        return 0
    if not DISCUSSIONS_STATE_PATH.exists():
        emit({"should_run": False, "role": "discussions", "reason": f"missing {DISCUSSIONS_STATE_PATH}"})
        return 1
    owner, name = state["repo"].split("/", 1)
    dstate = json.loads(DISCUSSIONS_STATE_PATH.read_text(encoding="utf-8"))
    query = f"""
    query {{
      repository(owner: "{owner}", name: "{name}") {{
        discussions(last: 50) {{
          nodes {{
            number
            title
            url
            updatedAt
            createdAt
            category {{ name slug }}
            author {{ login }}
            comments(last: 1) {{ totalCount }}
          }}
        }}
      }}
    }}
    """
    rc, out, err = run_cmd(["gh", "api", "graphql", "-f", f"query={query}"])
    if rc != 0:
        emit({"should_run": False, "role": "discussions", "reason": f"gh api graphql failed: {err or out}"})
        return 1
    nodes = json.loads(out)["data"]["repository"]["discussions"]["nodes"]
    seen = dstate.get("seen", {})
    changed = []
    for n in nodes:
        key = str(n["number"])
        prev = seen.get(key)
        if not prev or prev.get("updatedAt") != n["updatedAt"]:
            changed.append(
                {
                    "number": n["number"],
                    "title": n["title"],
                    "url": n["url"],
                    "updatedAt": n["updatedAt"],
                    "category": (n.get("category") or {}).get("slug", ""),
                    "comments": (n.get("comments") or {}).get("totalCount", 0),
                    "is_new": prev is None,
                }
            )
    if not changed:
        emit({"should_run": False, "role": "discussions", "reason": "no new or updated discussions"})
        return 0
    changed.sort(key=lambda x: x["updatedAt"], reverse=True)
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
            "max_draft_prs": int(dstate.get("max_draft_prs_per_day", 1)),
            "worktree_root": state["worktree_root"],
            "symlinks": state.get("symlinks", []),
            "env_overrides": state.get("env_overrides", {}),
        }
    )
    return 0


def cmd_record_discussion(args: argparse.Namespace) -> int:
    dstate = json.loads(DISCUSSIONS_STATE_PATH.read_text(encoding="utf-8"))
    ts = now_iso()
    dstate["last_checked_at"] = ts
    dstate.setdefault("seen", {})[str(args.number)] = {
        "updatedAt": args.updated_at,
        "verdict": args.verdict,
        "note": args.note,
        "evaluatedAt": ts,
    }
    evals = dstate.setdefault("recent_evaluations", [])
    evals.append({"ts": ts, "number": args.number, "verdict": args.verdict, "draft_pr": args.draft_pr, "note": args.note})
    dstate["recent_evaluations"] = evals[-50:]
    save_json_atomic(DISCUSSIONS_STATE_PATH, dstate)
    append_log(
        {"role": "discussions", "status": "ok", "summary": f"#{args.number} -> {args.verdict}" + (f" ({args.draft_pr})" if args.draft_pr else "")}
    )
    emit({"recorded": True, "number": args.number, "verdict": args.verdict})
    return 0


def cmd_record(args: argparse.Namespace) -> int:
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
        dstate = json.loads(DISCUSSIONS_STATE_PATH.read_text(encoding="utf-8"))
        for item in dstate.get("recent_evaluations", []):
            try:
                ts = dt.datetime.fromisoformat(item["ts"].replace("Z", "+00:00"))
            except Exception:
                continue
            if ts >= cutoff:
                recent_disc.append(item)
    modules = state.get("modules") or []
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
            "recent_events": recent[-20:],
            "recent_discussions": recent_disc[-10:],
        }
    )
    return 0


def cmd_pause(args: argparse.Namespace) -> int:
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

    p_diff = sub.add_parser("check-diff")
    p_diff.add_argument("--base", default="origin/main")
    p_diff.add_argument("--head", default="HEAD")
    p_diff.add_argument("--cwd", default=None)
    p_diff.add_argument("--files", nargs="*", default=None)
    p_diff.set_defaults(fn=cmd_check_diff)

    p_rec = sub.add_parser("record")
    p_rec.add_argument("--role", choices=("audit", "fix", "review", "digest", "discussions"), required=True)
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

    p_dig = sub.add_parser("digest")
    p_dig.add_argument("--hours", type=int, default=24)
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
