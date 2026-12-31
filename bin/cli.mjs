#!/usr/bin/env node
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const PKG_ROOT = path.resolve(__dirname, "..");
const SKILL_NAME = "continuous-repo-loop";

function printHelp() {
  console.log(`continuous-repo-loop — Local zero-CI continuous engineering loop

Usage:
  npx continuous-repo-loop install-skill [--project] [--dir <target>] [--force]
  npx continuous-repo-loop init --repo <owner/name> --repo-dir <path> [options]
  npx continuous-repo-loop help

Commands:
  install-skill   Install SKILL.md, scripts/, and templates/ into an agent skills folder.
                  Default target: ~/.agents/skills/${SKILL_NAME}
                  With --project: ./.agents/skills/${SKILL_NAME}
  init            Initialize a per-repo runtime directory at ~/.cache/<slug>-auto/
                  via scripts/init_repo.py.

Init options:
  --slug <name>               Runtime directory slug (default: repo name)
  --out <dir>                 Override runtime directory (must be outside --repo-dir)
  --base-branch <branch>      Target branch (default: main)
  --worktree-root <dir>       Override worktree directory (must be outside --repo-dir)
  --modules <a,b>             Comma-separated rotating audit modules (default: src)
  --symlink <a,b>             Relative build/dep paths symlinked into worktrees
  --r2-prefix <a,b>           Extra R2 path prefixes (appended to defaults)
  --forbidden-prefix <a,b>    Extra forbidden path prefixes (appended to defaults)
  --forbidden-exact <a,b>     Extra forbidden exact file paths (appended to defaults)
  --create-labels             Create/update GitHub workflow labels via gh
  --seed-discussions          Baseline existing GitHub Discussions timestamps
  --force-discussions         Overwrite existing baseline entries when seeding
  --force-prompts             Re-render prompt templates from state.json
  --upgrade-scripts           Replace existing lock.sh and preflight.py
`);
}

function isProtectedPath(targetDir) {
  const resolved = path.resolve(targetDir);
  const parsedRoot = path.parse(resolved).root;
  const home = path.resolve(os.homedir());
  const cwd = path.resolve(process.cwd());
  if (
    resolved === parsedRoot ||
    resolved === home ||
    resolved === cwd ||
    resolved === PKG_ROOT
  ) {
    return true;
  }
  // Refuse deleting any ancestor of PKG_ROOT or cwd.
  const isAncestor = (parent, child) => {
    const rel = path.relative(parent, child);
    return rel !== "" && !rel.startsWith("..") && !path.isAbsolute(rel);
  };
  return isAncestor(resolved, PKG_ROOT) || isAncestor(resolved, cwd);
}

function statNoFollow(target) {
  try {
    return fs.lstatSync(target);
  } catch (err) {
    if (err && err.code === "ENOENT") return null;
    throw err;
  }
}

function copySkillDir(targetDir, force) {
  const resolved = path.resolve(targetDir);
  const existing = statNoFollow(resolved);
  if (existing) {
    if (!force) {
      console.error(
        `Target already exists: ${resolved}\nRe-run with --force to overwrite.`,
      );
      process.exit(1);
    }
    if (isProtectedPath(resolved)) {
      console.error(`Refusing to overwrite protected directory: ${resolved}`);
      process.exit(1);
    }
    if (
      existing.isDirectory() &&
      fs.readdirSync(resolved).length > 0 &&
      !fs.existsSync(path.join(resolved, "SKILL.md"))
    ) {
      console.error(
        `Refusing to overwrite non-empty directory without SKILL.md: ${resolved}`,
      );
      process.exit(1);
    }
  }

  const parent = path.dirname(resolved);
  fs.mkdirSync(parent, { recursive: true });
  const stageDir = fs.mkdtempSync(path.join(parent, `.${SKILL_NAME}.tmp-`));
  let backupDir = null;

  try {
    fs.mkdirSync(path.join(stageDir, "scripts"), { recursive: true });
    fs.mkdirSync(path.join(stageDir, "templates"), { recursive: true });
    fs.copyFileSync(
      path.join(PKG_ROOT, "SKILL.md"),
      path.join(stageDir, "SKILL.md"),
    );
    for (const name of ["init_repo.py", "lock.sh", "preflight.py"]) {
      const src = path.join(PKG_ROOT, "scripts", name);
      const dst = path.join(stageDir, "scripts", name);
      fs.copyFileSync(src, dst);
      fs.chmodSync(dst, 0o755);
    }
    for (const entry of fs.readdirSync(path.join(PKG_ROOT, "templates"))) {
      if (!entry.endsWith(".md")) continue;
      fs.copyFileSync(
        path.join(PKG_ROOT, "templates", entry),
        path.join(stageDir, "templates", entry),
      );
    }
    const docsSrcDir = path.join(PKG_ROOT, "docs");
    if (fs.existsSync(docsSrcDir)) {
      fs.mkdirSync(path.join(stageDir, "docs"), { recursive: true });
      for (const entry of fs.readdirSync(docsSrcDir)) {
        if (!entry.endsWith(".md")) continue;
        fs.copyFileSync(
          path.join(docsSrcDir, entry),
          path.join(stageDir, "docs", entry),
        );
      }
    }

    if (existing) {
      backupDir = path.join(parent, `.${SKILL_NAME}.bak-${process.pid}-${Date.now()}`);
      fs.renameSync(resolved, backupDir);
    }
    fs.renameSync(stageDir, resolved);
    if (backupDir) {
      fs.rmSync(backupDir, { recursive: true, force: true });
    }
  } catch (err) {
    fs.rmSync(stageDir, { recursive: true, force: true });
    if (backupDir && !statNoFollow(resolved) && statNoFollow(backupDir)) {
      fs.renameSync(backupDir, resolved);
    }
    throw err;
  }

  console.log(`Installed ${SKILL_NAME} skill to: ${resolved}`);
}

function runInstallSkill(args) {
  let targetDir = path.join(os.homedir(), ".agents", "skills", SKILL_NAME);
  let force = false;

  for (let i = 0; i < args.length; i++) {
    const arg = args[i];
    if (arg === "--project") {
      targetDir = path.join(process.cwd(), ".agents", "skills", SKILL_NAME);
    } else if (arg === "--force") {
      force = true;
    } else if (arg === "--dir") {
      const value = args[i + 1];
      if (!value || value.startsWith("-")) {
        console.error("Missing valid path after --dir");
        process.exit(64);
      }
      targetDir = path.resolve(value);
      i++;
    } else {
      console.error(`Unknown option for install-skill: ${arg}`);
      process.exit(64);
    }
  }

  copySkillDir(targetDir, force);
}

function findPython() {
  const candidates = process.env.PYTHON
    ? [process.env.PYTHON]
    : ["python3", "python"];
  for (const bin of candidates) {
    const check = spawnSync(bin, ["--version"], { stdio: "ignore" });
    if (!check.error && check.status === 0) return bin;
  }
  return null;
}

function runInit(args) {
  const py = findPython();
  if (!py) {
    console.error("Python 3 is required but neither python3 nor python was found on PATH.");
    process.exit(1);
  }
  const initScript = path.join(PKG_ROOT, "scripts", "init_repo.py");
  const result = spawnSync(py, [initScript, ...args], {
    stdio: "inherit",
  });
  if (result.error) {
    console.error(`Failed to run ${py}: ${result.error.message}`);
    process.exit(1);
  }
  process.exit(result.status ?? 1);
}

const [, , command = "help", ...rest] = process.argv;

switch (command) {
  case "install-skill":
    runInstallSkill(rest);
    break;
  case "init":
    runInit(rest);
    break;
  case "help":
  case "--help":
  case "-h":
    printHelp();
    break;
  default:
    console.error(`Unknown command: ${command}\n`);
    printHelp();
    process.exit(64);
}
