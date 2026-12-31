#!/usr/bin/env bash
# Atomic directory lock for continuous-repo-loop (macOS & Linux safe, no flock needed).
# Automatically recovers stale locks left behind by dead PIDs.
set -euo pipefail

BASE_DIR="${REPO_LOOP_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
LOCK_DIR="$BASE_DIR/runner.lock"
META_FILE="$LOCK_DIR/owner"
mkdir -p "$BASE_DIR" "$BASE_DIR/logs"

pid_alive() {
  local pid="$1"
  [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null
}

read_owner_field() {
  local key="$1"
  [[ -f "$META_FILE" ]] || return 1
  awk -F= -v k="$key" '$1 == k { print substr($0, length(k) + 2); exit }' "$META_FILE"
}

acquire_lock() {
  local role="${1:-manual}"
  local owner_pid="${2:-$$}"
  if mkdir "$LOCK_DIR" 2>/dev/null; then
    printf 'pid=%s\nrole=%s\nstarted_at=%s\n' \
      "$owner_pid" "$role" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$META_FILE"
    return 0
  fi

  local existing_pid=""
  existing_pid="$(read_owner_field pid || true)"
  if [[ -n "$existing_pid" ]] && ! pid_alive "$existing_pid"; then
    local existing_role
    existing_role="$(read_owner_field role || true)"
    echo "WARN: recovering stale lock from dead pid=$existing_pid role=${existing_role:-unknown}" >&2
    rm -rf "$LOCK_DIR"
    if mkdir "$LOCK_DIR" 2>/dev/null; then
      printf 'pid=%s\nrole=%s\nstarted_at=%s\n' \
        "$owner_pid" "$role" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$META_FILE"
      return 0
    fi
  fi

  echo "BUSY: lock held by pid=${existing_pid:-unknown} role=$(read_owner_field role || true) since $(read_owner_field started_at || true)" >&2
  return 10
}

release_lock() {
  if [[ -d "$LOCK_DIR" ]]; then
    local expected_pid="${1:-}"
    if [[ -n "$expected_pid" ]]; then
      local current_pid
      current_pid="$(read_owner_field pid || true)"
      if [[ -n "$current_pid" && "$current_pid" != "$expected_pid" ]]; then
        echo "REFUSED: lock owned by pid=$current_pid, not $expected_pid" >&2
        return 1
      fi
    fi
    rm -rf "$LOCK_DIR"
  fi
}

status_lock() {
  if [[ -d "$LOCK_DIR" ]]; then
    local p r s
    p="$(read_owner_field pid || true)"
    r="$(read_owner_field role || true)"
    s="$(read_owner_field started_at || true)"
    if [[ -n "$p" ]] && pid_alive "$p"; then
      echo "LOCKED pid=$p role=${r:-unknown} started_at=${s:-unknown}"
      return 0
    fi
    echo "STALE pid=${p:-unknown} role=${r:-unknown} started_at=${s:-unknown}"
    return 2
  fi
  echo "UNLOCKED"
  return 0
}

cmd="${1:-status}"
shift || true
case "$cmd" in
  acquire) acquire_lock "${1:-manual}" "${2:-$$}" ;;
  release) release_lock "${1:-}" ;;
  status) status_lock ;;
  run)
    role="${1:-manual}"
    shift || true
    if [[ $# -eq 0 ]]; then
      echo "usage: lock.sh run <role> <command...>" >&2
      exit 64
    fi
    acquire_lock "$role" "$$"
    trap 'release_lock "$$" || true' EXIT INT TERM
    "$@"
    ;;
  *)
    echo "usage: lock.sh {acquire [role] [pid]|release [pid]|status|run <role> <command...>}" >&2
    exit 64
    ;;
esac
