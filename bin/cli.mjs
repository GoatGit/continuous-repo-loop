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
                  by forwarding arguments to scripts/init_repo.py.
                  Supports --create-labels, --seed-discussions, --modules, --symlink,
                  --r2-prefix, --forbidden-prefix, --forbidden-exact, --out, etc.
`);
}

function copySkillDir(targetDir, force) {
  if (fs.existsSync(targetDir)) {
    if (!force) {
      console.error(
        `Target already exists: ${targetDir}\nRe-run with --force to overwrite.`,
      );
      process.exit(1);
    }
    fs.rmSync(targetDir, { recursive: true, force: true });
  }
  fs.mkdirSync(path.join(targetDir, "scripts"), { recursive: true });
  fs.mkdirSync(path.join(targetDir, "templates"), { recursive: true });

  fs.copyFileSync(
    path.join(PKG_ROOT, "SKILL.md"),
    path.join(targetDir, "SKILL.md"),
  );

  for (const name of ["init_repo.py", "lock.sh", "preflight.py"]) {
    const src = path.join(PKG_ROOT, "scripts", name);
    const dst = path.join(targetDir, "scripts", name);
    fs.copyFileSync(src, dst);
    fs.chmodSync(dst, 0o755);
  }

  for (const entry of fs.readdirSync(path.join(PKG_ROOT, "templates"))) {
    if (!entry.endsWith(".md")) continue;
    fs.copyFileSync(
      path.join(PKG_ROOT, "templates", entry),
      path.join(targetDir, "templates", entry),
    );
  }

  console.log(`Installed ${SKILL_NAME} skill to: ${targetDir}`);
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
      if (!value) {
        console.error("Missing path after --dir");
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

function runInit(args) {
  const initScript = path.join(PKG_ROOT, "scripts", "init_repo.py");
  const result = spawnSync("python3", [initScript, ...args], {
    stdio: "inherit",
  });
  if (result.error) {
    console.error(`Failed to run python3: ${result.error.message}`);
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
