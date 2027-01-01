#!/usr/bin/env python3
"""Initialize a local continuous-repo-loop runtime directory for any GitHub repo.

Never modifies the target git repository. All state, locks, logs, and rendered
prompts are placed under ~/.cache/<slug>-auto/ (or --out).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import pathlib
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import Any

SKILL_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = SKILL_ROOT / "scripts"
TEMPLATES_DIR = SKILL_ROOT / "templates"

REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9._/\-]+$")
PLACEHOLDER_RE = re.compile(r"__(BASE_DIR|REPO|REPO_DIR|BASE_BRANCH|WORKTREE_ROOT|SYMLINK_BLOCK)__")

LABELS = [
    ("auto-audit", "D93F0B", "Automated local audit finding"),
    ("auto-pr", "0E8A16", "PR opened by local automated fix loop"),
    ("auto-discussion", "5319E7", "Draft PR or triage item sourced from GitHub Discussions"),
    ("needs-human", "B60205", "Blocked or R2 change awaiting human review"),
    ("severity:P0", "B60205", "Critical bug, crash, security, or data loss"),
    ("severity:P1", "D93F0B", "Important functional bug or correctness gap"),
    ("risk:R0", "C2E0C6", "Low-risk docs, comments, tests, or formatting"),
    ("risk:R1", "BFDADC", "Normal single-module fix with tests"),
    ("risk:R2", "E99695", "High-risk change requiring human approval"),
    ("attempt:1", "FBCA04", "Automated fix attempt 1 of 2"),
    ("attempt:2", "F9D0C4", "Automated fix attempt 2 of 2 (final)"),
]


def split_csv(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


def validate_symlink_paths(paths: list[str]) -> list[str]:
    out: list[str] = []
    for raw in paths:
        norm = posixpath.normpath(raw.replace("\\", "/"))
        if not norm or norm == "." or norm.startswith("/") or norm == ".." or norm.startswith("../") or "/../" in norm:
            raise SystemExit(f"Invalid --symlink path (must be relative inside repo): {raw!r}")
        out.append(norm)
    return out


def validate_outside_repo(target: pathlib.Path, repo_dir: pathlib.Path, label: str, allow_inside: bool) -> None:
    if allow_inside:
        return
    try:
        target.relative_to(repo_dir)
    except ValueError:
        return
    raise SystemExit(
        f"Refusing to place {label} ({target}) inside target repo ({repo_dir}). "
        "Choose a path outside the repo or pass --allow-inside-repo."
    )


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


def run(cmd: list[str], cwd: str | None = None, timeout: int = 30) -> tuple[int, str, str]:
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout.strip(), p.stderr.strip()
    except FileNotFoundError:
        return 127, "", f"command not found: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", f"command timed out after {timeout}s"


def symlink_block(repo_dir: str, symlinks: list[str]) -> str:
    if not symlinks:
        return "# (No worktree symlinks configured in state.json)"
    quoted_items = " ".join(shlex.quote(rel) for rel in symlinks)
    q_repo = shlex.quote(repo_dir)
    return (
        f"for rel in {quoted_items}; do\n"
        f"  src={q_repo}/\"$rel\"\n"
        f'  if [[ -e "$src" && ! -e "$WT/$rel" ]]; then\n'
        f'    mkdir -p "$(dirname "$WT/$rel")"\n'
        f'    ln -s "$src" "$WT/$rel"\n'
        f"  fi\n"
        f"done"
    )


def create_labels(repo: str) -> None:
    for name, color, desc in LABELS:
        rc, _, err = run(
            ["gh", "label", "create", name, "--repo", repo, "--color", color, "--description", desc, "--force"]
        )
        if rc != 0:
            raise SystemExit(f"Failed creating label {name}: {err}")
    print(f"Created/updated {len(LABELS)} labels on {repo}.")


def seed_discussions(repo: str, out_path: pathlib.Path, force: bool) -> None:
    owner, name = repo.split("/", 1)
    query = (
        "query($owner: String!, $name: String!) { "
        "repository(owner: $owner, name: $name) { "
        "hasDiscussionsEnabled "
        "discussions(first: 50, orderBy: {field: UPDATED_AT, direction: DESC}) { "
        "nodes { number updatedAt } "
        "} } }"
    )
    rc, out, err = run(
        ["gh", "api", "graphql", "-f", f"query={query}", "-f", f"owner={owner}", "-f", f"name={name}"]
    )
    if rc != 0:
        raise SystemExit(f"Failed to query discussions for {repo}: {err or out}")
    payload = json.loads(out)
    if payload.get("errors"):
        raise SystemExit(f"GraphQL errors: {payload['errors'][0].get('message', 'unknown')}")
    repo_data = (payload.get("data") or {}).get("repository")
    if not repo_data:
        raise SystemExit(f"Repository not found or inaccessible: {repo}")
    if not repo_data.get("hasDiscussionsEnabled"):
        print(f"Discussions disabled on {repo}; skipping seed.")
        return

    existing: dict[str, Any] = {}
    if out_path.exists() and not force:
        existing = json.loads(out_path.read_text(encoding="utf-8"))
    seen = dict(existing.get("seen") or {})
    added = 0
    for n in (repo_data.get("discussions") or {}).get("nodes") or []:
        key = str(n["number"])
        if key not in seen or force:
            seen[key] = {"updatedAt": n["updatedAt"], "verdict": "baseline", "note": "seeded on init"}
            added += 1
    data = {
        "version": 1,
        "repo": repo,
        "max_evaluate_per_day": int(existing.get("max_evaluate_per_day", 5)),
        "max_draft_prs_per_day": int(existing.get("max_draft_prs_per_day", 1)),
        "include_unconfirmed_scout": bool(existing.get("include_unconfirmed_scout", False)),
        "last_checked_at": existing.get("last_checked_at"),
        "seen": seen,
        "recent_evaluations": list(existing.get("recent_evaluations") or []),
    }
    save_json_atomic(out_path, data)
    print(f"Seeded {out_path} ({added} added/updated, {len(seen)} total).")


def copy_script_safe(src: pathlib.Path, dst: pathlib.Path, upgrade: bool) -> None:
    if dst.is_symlink():
        raise SystemExit(f"Refusing to overwrite symlinked script: {dst}")
    if dst.exists() and not upgrade:
        return
    shutil.copy2(src, dst)
    os.chmod(dst, 0o755)


def main() -> int:
    parser = argparse.ArgumentParser(description="Initialize continuous-repo-loop for a repository")
    parser.add_argument("--repo", required=True, help="GitHub repo in owner/name format")
    parser.add_argument("--repo-dir", required=True, help="Path to local git checkout")
    parser.add_argument("--slug", default=None, help="Runtime folder slug (default: repo name)")
    parser.add_argument("--out", default=None, help="Override runtime output directory")
    parser.add_argument("--base-branch", default="main")
    parser.add_argument("--worktree-root", default=None)
    parser.add_argument("--modules", default="src", help="Comma-separated rotating audit modules")
    parser.add_argument("--symlink", default="", help="Comma-separated relative paths to symlink into worktrees")
    parser.add_argument("--r2-prefix", default="", help="Comma-separated extra R2 path prefixes (added to defaults)")
    parser.add_argument("--forbidden-prefix", default="", help="Comma-separated extra forbidden path prefixes (added to defaults)")
    parser.add_argument("--forbidden-exact", default="", help="Comma-separated extra forbidden exact file paths (added to defaults)")
    parser.add_argument("--allow-inside-repo", action="store_true", help="Allow --out or --worktree-root inside --repo-dir")
    parser.add_argument("--create-labels", action="store_true")
    parser.add_argument("--seed-discussions", action="store_true")
    parser.add_argument("--force-discussions", action="store_true", help="Overwrite existing discussions_state.json entries when seeding")
    parser.add_argument("--force-prompts", action="store_true", help="Re-render prompt templates from state.json")
    parser.add_argument("--upgrade-scripts", action="store_true", help="Overwrite existing lock.sh and preflight.py")
    args = parser.parse_args()

    if not REPO_RE.match(args.repo):
        raise SystemExit(f"Invalid --repo (expected owner/name): {args.repo!r}")
    if not BRANCH_RE.match(args.base_branch) or ".." in args.base_branch:
        raise SystemExit(f"Invalid --base-branch: {args.base_branch!r}")

    repo_path = pathlib.Path(args.repo_dir).expanduser().resolve()
    if not repo_path.is_dir():
        raise SystemExit(f"--repo-dir does not exist or is not a directory: {repo_path}")
    rc, _, err = run(["git", "rev-parse", "--git-dir"], cwd=str(repo_path))
    if rc != 0:
        raise SystemExit(f"--repo-dir is not a valid git repository: {repo_path} ({err})")

    slug = args.slug or args.repo.split("/", 1)[-1].lower()
    if not SLUG_RE.match(slug) or slug in (".", ".."):
        raise SystemExit(f"Invalid --slug: {slug!r}")

    out_dir = (
        pathlib.Path(args.out).expanduser().resolve()
        if args.out
        else (pathlib.Path.home() / ".cache" / f"{slug}-auto").resolve()
    )
    worktree_root_path = (
        pathlib.Path(args.worktree_root).expanduser().resolve()
        if args.worktree_root
        else (out_dir / "worktrees").resolve()
    )
    validate_outside_repo(out_dir, repo_path, "--out", args.allow_inside_repo)
    validate_outside_repo(worktree_root_path, repo_path, "--worktree-root", args.allow_inside_repo)

    symlinks = validate_symlink_paths(split_csv(args.symlink))
    modules = split_csv(args.modules)

    (out_dir / "logs").mkdir(parents=True, exist_ok=True)
    (out_dir / "prompts").mkdir(parents=True, exist_ok=True)

    for script_name in ("lock.sh", "preflight.py"):
        copy_script_safe(SCRIPTS_DIR / script_name, out_dir / script_name, upgrade=args.upgrade_scripts)

    state_path = out_dir / "state.json"
    if not state_path.exists():
        rc, out, _ = run(["git", "ls-remote", "origin", f"refs/heads/{args.base_branch}"], cwd=str(repo_path))
        head_sha = out.split()[0] if rc == 0 and out else ""
        state: dict[str, Any] = {
            "version": 1,
            "repo": args.repo,
            "repo_dir": str(repo_path),
            "base_branch": args.base_branch,
            "worktree_root": str(worktree_root_path),
            "symlinks": symlinks,
            "env_overrides": {},
            "paused": False,
            "pause_reason": None,
            "last_audited_sha": head_sha,
            "module_index": 0,
            "modules": modules,
            "max_issues_per_audit": 3,
            "max_fix_attempts": 2,
            "max_reviews_per_run": 2,
            "max_consecutive_failures": 3,
            "consecutive_failures": 0,
            "last_run": {"audit": None, "fix": None, "review": None, "discussions": None, "scout": None, "digest": None},
            "history": [],
        }
        if args.r2_prefix:
            state["r2_prefixes"] = split_csv(args.r2_prefix)
        if args.forbidden_prefix:
            state["forbidden_prefixes"] = split_csv(args.forbidden_prefix)
        if args.forbidden_exact:
            state["forbidden_exact"] = split_csv(args.forbidden_exact)
        save_json_atomic(state_path, state)
        print(f"Created {state_path} (last_audited_sha={head_sha or 'empty'}).")
    else:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        print(f"Preserved existing {state_path} (prompts will render from state.json).")

    # Render templates from authoritative state.json values so prompts never drift.
    render_symlinks = validate_symlink_paths(list(state.get("symlinks") or []))
    replacements = {
        "__BASE_DIR__": str(out_dir),
        "__REPO__": str(state["repo"]),
        "__REPO_DIR__": str(state["repo_dir"]),
        "__BASE_BRANCH__": str(state.get("base_branch", "main")),
        "__WORKTREE_ROOT__": str(state["worktree_root"]),
        "__SYMLINK_BLOCK__": symlink_block(str(state["repo_dir"]), render_symlinks),
    }
    for tmpl in ("audit.md", "fix.md", "review.md", "discussions.md", "scout.md"):
        dst = out_dir / "prompts" / tmpl
        if dst.exists() and not args.force_prompts:
            print(f"Preserved existing {dst}.")
            continue
        raw_text = (TEMPLATES_DIR / tmpl).read_text(encoding="utf-8")
        rendered = PLACEHOLDER_RE.sub(lambda m: replacements[m.group(0)], raw_text)
        dst.write_text(rendered, encoding="utf-8")
        print(f"Rendered {dst}.")

    if args.create_labels:
        create_labels(str(state["repo"]))

    disc_state = out_dir / "discussions_state.json"
    if args.seed_discussions:
        seed_discussions(str(state["repo"]), disc_state, force=args.force_discussions)
    elif not disc_state.exists():
        save_json_atomic(
            disc_state,
            {
                "version": 1,
                "repo": str(state["repo"]),
                "max_evaluate_per_day": 5,
                "max_draft_prs_per_day": 1,
                "include_unconfirmed_scout": False,
                "last_checked_at": None,
                "seen": {},
                "recent_evaluations": [],
            },
        )
        print(f"Created empty {disc_state} (use --seed-discussions to baseline existing items).")

    scout_state = out_dir / "scout_state.json"
    if not scout_state.exists():
        save_json_atomic(
            scout_state,
            {
                "version": 1,
                "repo": str(state["repo"]),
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
            },
        )
        print(f"Created {scout_state} (mode=auto_post, redact_external_refs=true).")

    print(f"Done. Runtime directory ready at: {out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
