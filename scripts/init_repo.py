#!/usr/bin/env python3
"""Initialize a local continuous-repo-loop runtime directory for any GitHub repo.

Never modifies the target git repository. All state, locks, logs, and rendered
prompts are placed under ~/.cache/<slug>-auto/ (or --out).
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import shutil
import subprocess
import sys

SKILL_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = SKILL_ROOT / "scripts"
TEMPLATES_DIR = SKILL_ROOT / "templates"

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


def run(cmd: list[str], cwd: str | None = None) -> tuple[int, str, str]:
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def symlink_block(repo_dir: str, symlinks: list[str]) -> str:
    if not symlinks:
        return "# (No worktree symlinks configured in state.json)"
    joined = " ".join(symlinks)
    return (
        f"for rel in {joined}; do\n"
        f'  if [[ -e "{repo_dir}/$rel" && ! -e "$WT/$rel" ]]; then\n'
        f'    mkdir -p "$(dirname "$WT/$rel")"\n'
        f'    ln -s "{repo_dir}/$rel" "$WT/$rel"\n'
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


def seed_discussions(repo: str, out_path: pathlib.Path) -> None:
    owner, name = repo.split("/", 1)
    query = f"""
    query {{
      repository(owner: "{owner}", name: "{name}") {{
        discussions(last: 50) {{
          nodes {{ number updatedAt }}
        }}
      }}
    }}
    """
    rc, out, err = run(["gh", "api", "graphql", "-f", f"query={query}"])
    if rc != 0:
        raise SystemExit(f"Failed to query discussions for {repo}: {err or out}")
    nodes = json.loads(out)["data"]["repository"]["discussions"]["nodes"]
    seen = {
        str(n["number"]): {"updatedAt": n["updatedAt"], "verdict": "baseline", "note": "seeded on init"}
        for n in nodes
    }
    data = {
        "version": 1,
        "repo": repo,
        "max_evaluate_per_day": 5,
        "max_draft_prs_per_day": 1,
        "last_checked_at": None,
        "seen": seen,
        "recent_evaluations": [],
    }
    out_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Seeded {out_path} with {len(seen)} existing discussion(s).")


def main() -> int:
    parser = argparse.ArgumentParser(description="Initialize continuous-repo-loop for a repository")
    parser.add_argument("--repo", required=True, help="GitHub repo in owner/name format")
    parser.add_argument("--repo-dir", required=True, help="Absolute path to local git checkout")
    parser.add_argument("--slug", default=None, help="Runtime folder slug (default: repo name)")
    parser.add_argument("--out", default=None, help="Override runtime output directory")
    parser.add_argument("--base-branch", default="main")
    parser.add_argument("--worktree-root", default=None)
    parser.add_argument("--modules", default="src", help="Comma-separated rotating audit modules")
    parser.add_argument("--symlink", default="", help="Comma-separated relative paths to symlink into worktrees")
    parser.add_argument("--r2-prefix", default="", help="Comma-separated extra R2 path prefixes")
    parser.add_argument("--forbidden-prefix", default="", help="Comma-separated extra forbidden path prefixes")
    parser.add_argument("--forbidden-exact", default="", help="Comma-separated extra forbidden exact file paths")
    parser.add_argument("--create-labels", action="store_true")
    parser.add_argument("--seed-discussions", action="store_true")
    parser.add_argument("--force-prompts", action="store_true")
    args = parser.parse_args()

    repo_dir = str(pathlib.Path(args.repo_dir).expanduser().resolve())
    slug = args.slug or args.repo.split("/", 1)[-1].lower()
    out_dir = pathlib.Path(args.out).expanduser().resolve() if args.out else (pathlib.Path.home() / ".cache" / f"{slug}-auto")
    worktree_root = str(pathlib.Path(args.worktree_root).expanduser().resolve()) if args.worktree_root else str(out_dir / "worktrees")
    symlinks = split_csv(args.symlink)
    modules = split_csv(args.modules)

    (out_dir / "logs").mkdir(parents=True, exist_ok=True)
    (out_dir / "prompts").mkdir(parents=True, exist_ok=True)

    for script_name in ("lock.sh", "preflight.py"):
        dst = out_dir / script_name
        shutil.copy2(SCRIPTS_DIR / script_name, dst)
        os.chmod(dst, 0o755)

    state_path = out_dir / "state.json"
    if not state_path.exists():
        rc, out, _ = run(["git", "ls-remote", "origin", f"refs/heads/{args.base_branch}"], cwd=repo_dir)
        head_sha = out.split()[0] if rc == 0 and out else ""
        state = {
            "version": 1,
            "repo": args.repo,
            "repo_dir": repo_dir,
            "base_branch": args.base_branch,
            "worktree_root": worktree_root,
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
            "last_run": {"audit": None, "fix": None, "review": None, "discussions": None, "digest": None},
            "history": [],
        }
        if args.r2_prefix:
            state["r2_prefixes"] = split_csv(args.r2_prefix)
        if args.forbidden_prefix:
            state["forbidden_prefixes"] = split_csv(args.forbidden_prefix)
        if args.forbidden_exact:
            state["forbidden_exact"] = split_csv(args.forbidden_exact)
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"Created {state_path} (last_audited_sha={head_sha or 'empty'}).")
    else:
        print(f"Preserved existing {state_path}.")

    replacements = {
        "__BASE_DIR__": str(out_dir),
        "__REPO__": args.repo,
        "__REPO_DIR__": repo_dir,
        "__BASE_BRANCH__": args.base_branch,
        "__WORKTREE_ROOT__": worktree_root,
        "__SYMLINK_BLOCK__": symlink_block(repo_dir, symlinks),
    }
    for tmpl in ("audit.md", "fix.md", "review.md", "discussions.md"):
        dst = out_dir / "prompts" / tmpl
        if dst.exists() and not args.force_prompts:
            print(f"Preserved existing {dst}.")
            continue
        text = (TEMPLATES_DIR / tmpl).read_text(encoding="utf-8")
        for key, value in replacements.items():
            text = text.replace(key, value)
        dst.write_text(text, encoding="utf-8")
        print(f"Rendered {dst}.")

    if args.create_labels:
        create_labels(args.repo)
    disc_state = out_dir / "discussions_state.json"
    if args.seed_discussions:
        seed_discussions(args.repo, disc_state)
    elif not disc_state.exists():
        disc_state.write_text(
            json.dumps(
                {
                    "version": 1,
                    "repo": args.repo,
                    "max_evaluate_per_day": 5,
                    "max_draft_prs_per_day": 1,
                    "last_checked_at": None,
                    "seen": {},
                    "recent_evaluations": [],
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        print(f"Created empty {disc_state} (use --seed-discussions to baseline existing items).")

    print(f"Done. Runtime directory ready at: {out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
