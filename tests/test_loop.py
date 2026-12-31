"""Automated unit and integration tests for continuous-repo-loop."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
CLI = ROOT / "bin" / "cli.mjs"

sys.path.insert(0, str(SCRIPTS))
import preflight  # noqa: E402


class TestClassifyPaths(unittest.TestCase):
    def test_extra_rules_union_with_defaults_instead_of_replacing(self) -> None:
        state = {
            "r2_prefixes": ["custom/pay/"],
            "forbidden_prefixes": ["infra/prod/"],
            "forbidden_exact": [".env.local"],
        }
        # Defaults must stay enforced even when user configures extras.
        self.assertEqual(preflight.classify_paths([".github/workflows/ci.yml"], state)["risk"], "FORBIDDEN")
        self.assertEqual(preflight.classify_paths(["AGENTS.md"], state)["risk"], "FORBIDDEN")
        self.assertEqual(preflight.classify_paths(["packages/web/package.json"], state)["risk"], "FORBIDDEN")
        self.assertEqual(preflight.classify_paths([".env.local"], state)["risk"], "FORBIDDEN")
        self.assertEqual(preflight.classify_paths(["infra/prod/main.tf"], state)["risk"], "FORBIDDEN")
        self.assertEqual(preflight.classify_paths(["src/auth/login.ts"], state)["risk"], "R2")
        self.assertEqual(preflight.classify_paths(["src/billing/invoice.ts"], state)["risk"], "R2")
        self.assertEqual(preflight.classify_paths(["custom/pay/stripe.ts"], state)["risk"], "R2")
        self.assertFalse(preflight.classify_paths(["custom/pay/stripe.ts"], state)["auto_merge_allowed"])

    def test_r0_does_not_misclassify_test_substring_in_prod_paths(self) -> None:
        self.assertEqual(preflight.classify_paths(["src/contest/pay.py"], {})["risk"], "R1")
        self.assertEqual(preflight.classify_paths(["src/latest/handler.ts"], {})["risk"], "R1")
        self.assertEqual(preflight.classify_paths(["src/attest/token.go"], {})["risk"], "R1")
        # Real test/doc files remain R0.
        self.assertEqual(preflight.classify_paths(["tests/unit/test_a.py", "docs/guide.md"], {})["risk"], "R0")
        self.assertEqual(preflight.classify_paths(["src/components/foo.test.tsx"], {})["risk"], "R0")

    def test_parent_traversal_and_absolute_paths_are_forbidden(self) -> None:
        self.assertEqual(preflight.classify_paths(["../outside.txt"], {})["risk"], "FORBIDDEN")
        self.assertEqual(preflight.classify_paths(["/etc/passwd"], {})["risk"], "FORBIDDEN")


class TestDiffChecks(unittest.TestCase):
    def _init_git_repo(self, path: pathlib.Path) -> None:
        subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
        (path / ".github" / "workflows").mkdir(parents=True)
        (path / ".github" / "workflows" / "ci.yml").write_text("name: ci\n", encoding="utf-8")
        (path / "app.txt").write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=path, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)
        subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=path, check=True)

    def test_rename_of_forbidden_file_still_triggers_forbidden(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp)
            self._init_git_repo(repo)
            subprocess.run(["git", "checkout", "-b", "feat"], cwd=repo, check=True, capture_output=True)
            (repo / "docs").mkdir()
            subprocess.run(["git", "mv", ".github/workflows/ci.yml", "docs/ci.txt"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "rename"], cwd=repo, check=True, capture_output=True)
            ok, paths, err = preflight.collect_diff_paths("origin/main", "HEAD", str(repo), False)
            self.assertTrue(ok, err)
            res = preflight.classify_paths(paths, {})
            self.assertEqual(res["risk"], "FORBIDDEN")
            self.assertIn(".github/workflows/ci.yml", res["forbidden_paths"])

    def test_worktree_mode_catches_uncommitted_and_untracked_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp)
            self._init_git_repo(repo)
            (repo / "auth").mkdir()
            (repo / "auth" / "guard.py").write_text("ok = True\n", encoding="utf-8")
            ok, paths, err = preflight.collect_diff_paths("origin/main", "HEAD", str(repo), True)
            self.assertTrue(ok, err)
            self.assertEqual(preflight.classify_paths(paths, {})["risk"], "R2")


class TestInitAndLockAndCli(unittest.TestCase):
    def test_init_repo_rejects_bad_slug_repo_symlink_and_inside_repo_out(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)

            bad_cases = [
                ["--repo", "no-slash", "--repo-dir", str(repo), "--out", str(root / "o1")],
                ["--repo", "owner/name", "--repo-dir", str(repo), "--slug", "../escape", "--out", str(root / "o2")],
                ["--repo", "owner/name", "--repo-dir", str(repo), "--symlink", "../secret", "--out", str(root / "o3")],
                ["--repo", "owner/name", "--repo-dir", str(repo), "--out", str(repo / "nested")],
            ]
            for extra in bad_cases:
                proc = subprocess.run(
                    [sys.executable, str(SCRIPTS / "init_repo.py"), *extra],
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(proc.returncode, 0, f"expected failure for {extra}")

    def test_init_repo_escapes_symlinks_and_renders_clean_prompts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            repo = root / "my repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            out = root / "runtime"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS / "init_repo.py"),
                    "--repo",
                    "example/demo",
                    "--repo-dir",
                    str(repo),
                    "--out",
                    str(out),
                    "--symlink",
                    "node_modules,dir with spaces/sdk",
                    "--r2-prefix",
                    "custom/",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            fix_prompt = (out / "prompts" / "fix.md").read_text(encoding="utf-8")
            self.assertNotIn("__BASE_DIR__", fix_prompt)
            self.assertNotIn("__SYMLINK_BLOCK__", fix_prompt)
            self.assertIn("'dir with spaces/sdk'", fix_prompt)
            state = json.loads((out / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["r2_prefixes"], ["custom/"])

    def test_lock_enforces_owner_and_recovers_stale_pid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "REPO_LOOP_DIR": tmp}
            lock_sh = str(SCRIPTS / "lock.sh")
            my_pid = str(os.getpid())

            self.assertEqual(subprocess.run([lock_sh, "acquire", "a", my_pid], env=env).returncode, 0)
            # Second acquire blocked.
            self.assertEqual(
                subprocess.run([lock_sh, "acquire", "b", my_pid], env=env, capture_output=True).returncode,
                10,
            )
            # Wrong PID refused on release.
            self.assertNotEqual(
                subprocess.run([lock_sh, "release", "12345"], env=env, capture_output=True).returncode,
                0,
            )
            # Exact PID releases cleanly.
            self.assertEqual(subprocess.run([lock_sh, "release", my_pid], env=env).returncode, 0)

            # Empty owner lock must NOT be silently deleted by release.
            lock_dir = pathlib.Path(tmp) / "runner.lock"
            lock_dir.mkdir()
            self.assertNotEqual(
                subprocess.run([lock_sh, "release", my_pid], env=env, capture_output=True).returncode,
                0,
            )
            self.assertTrue(lock_dir.exists())
            subprocess.run([lock_sh, "force-unlock"], env=env, check=True, capture_output=True)

            # Dead PID stale lock is recovered.
            lock_dir.mkdir()
            (lock_dir / "owner").write_text("pid=999999\nrole=dead\nstarted_at=2026-01-01T00:00:00Z\n", encoding="utf-8")
            self.assertEqual(
                subprocess.run([lock_sh, "acquire", "c", my_pid], env=env, capture_output=True).returncode,
                0,
            )
            subprocess.run([lock_sh, "release", my_pid], env=env, check=True)

    def test_cli_install_skill_refuses_non_empty_dir_without_skill_md(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            victim = pathlib.Path(tmp) / "victim"
            victim.mkdir()
            (victim / "important.txt").write_text("keep", encoding="utf-8")
            proc = subprocess.run(
                ["node", str(CLI), "install-skill", "--dir", str(victim), "--force"],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertTrue((victim / "important.txt").exists())

            # Clean install into a fresh dir succeeds.
            dest = pathlib.Path(tmp) / "fresh-skill"
            ok = subprocess.run(["node", str(CLI), "install-skill", "--dir", str(dest)], capture_output=True, text=True)
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertTrue((dest / "SKILL.md").exists())

            # Flag-like value after --dir is rejected.
            bad = subprocess.run(["node", str(CLI), "install-skill", "--dir", "--force"], capture_output=True, text=True)
            self.assertNotEqual(bad.returncode, 0)

    def test_preflight_attempts_and_circuit_breaker(self) -> None:
        self.assertEqual(preflight.parse_attempts({"attempt:1", "attempt:3", "bug"}), 3)
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "REPO_LOOP_DIR": tmp}
            state_path = pathlib.Path(tmp) / "state.json"
            state_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "repo": "example/demo",
                        "repo_dir": tmp,
                        "base_branch": "main",
                        "worktree_root": f"{tmp}/wt",
                        "modules": ["src"],
                        "paused": False,
                        "max_consecutive_failures": 3,
                        "consecutive_failures": 0,
                        "last_run": {},
                        "history": [],
                    }
                ),
                encoding="utf-8",
            )
            for i in range(3):
                subprocess.run(
                    [sys.executable, str(SCRIPTS / "preflight.py"), "record", "--role", "audit", "--status", "fail", "--summary", f"f{i}"],
                    env=env,
                    check=True,
                    capture_output=True,
                )
            out = subprocess.run(
                [sys.executable, str(SCRIPTS / "preflight.py"), "audit"],
                env=env,
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            self.assertFalse(json.loads(out)["should_run"])
            digest = json.loads(
                subprocess.run(
                    [sys.executable, str(SCRIPTS / "preflight.py"), "digest", "--hours", "24", "--offline"],
                    env=env,
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout
            )
            self.assertTrue(digest["paused"])
            self.assertIn("needs_human", digest)

    def test_cmd_fix_returns_all_eligible_issues_and_skips_open_prs(self) -> None:
        from unittest import mock
        import argparse
        import contextlib
        import io

        issues_data = [
            {"number": 10, "title": "P1 old", "url": "u10", "labels": [{"name": "severity:P1"}], "createdAt": "2026-01-01T00:00:00Z"},
            {"number": 11, "title": "P0 new", "url": "u11", "labels": [{"name": "severity:P0"}], "createdAt": "2026-01-02T00:00:00Z"},
            {"number": 12, "title": "Has open PR", "url": "u12", "labels": [{"name": "severity:P0"}], "createdAt": "2026-01-01T00:00:00Z"},
            {"number": 13, "title": "P1 newer", "url": "u13", "labels": [{"name": "severity:P1"}], "createdAt": "2026-01-03T00:00:00Z"},
        ]
        prs_data = [{"headRefName": "auto/fix-12-a1", "title": "fix #12", "body": "Fixes #12"}]

        def fake_gh_json(args: list[str], timeout: int = 30) -> tuple[bool, list[dict], str]:
            if args[:2] == ["issue", "list"]:
                return True, issues_data, ""
            if args[:2] == ["pr", "list"]:
                return True, prs_data, ""
            return False, [], f"unexpected args: {args}"

        def run_fix_with_state(extra: dict) -> dict:
            with tempfile.TemporaryDirectory() as tmp:
                base = pathlib.Path(tmp)
                (base / "state.json").write_text(
                    json.dumps(
                        {
                            "version": 1,
                            "repo": "example/demo",
                            "repo_dir": tmp,
                            "base_branch": "main",
                            "worktree_root": f"{tmp}/wt",
                            "modules": ["src"],
                            "paused": False,
                            "max_fix_attempts": 2,
                            "max_consecutive_failures": 3,
                            "consecutive_failures": 0,
                            "last_run": {},
                            "history": [],
                            **extra,
                        }
                    ),
                    encoding="utf-8",
                )
                buf = io.StringIO()
                with (
                    mock.patch.object(preflight, "BASE_DIR", base),
                    mock.patch.object(preflight, "STATE_PATH", base / "state.json"),
                    mock.patch.object(preflight, "STATE_LOCK_PATH", base / "state.lock"),
                    mock.patch.object(preflight, "gh_json", side_effect=fake_gh_json),
                    contextlib.redirect_stdout(buf),
                ):
                    rc = preflight.cmd_fix(argparse.Namespace())
                self.assertEqual(rc, 0)
                return json.loads(buf.getvalue())

        unlimited = run_fix_with_state({})
        self.assertTrue(unlimited["should_run"])
        self.assertEqual(unlimited["skipped_open_pr"], [12])
        self.assertEqual([i["number"] for i in unlimited["issues"]], [11, 10, 13])
        self.assertEqual(unlimited["issue"]["number"], 11)
        self.assertEqual(unlimited["issues"][0]["next_attempt"], 1)
        self.assertEqual(unlimited["issues"][0]["next_attempt_label"], "attempt:1")

        capped = run_fix_with_state({"max_fixes_per_run": 2})
        self.assertEqual([i["number"] for i in capped["issues"]], [11, 10])
        self.assertEqual(capped["eligible_count"], 3)


if __name__ == "__main__":
    unittest.main()
