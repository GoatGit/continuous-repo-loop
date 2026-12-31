#!/usr/bin/env bash
# Atomic directory lock for continuous-repo-loop (macOS & Linux safe, no flock needed).
# Uses atomic owner metadata writes, a recovery mutex for stale-PID cleanup, and
# strict owner verification on release.
set -euo pipefail

BASE_DIR="${REPO_LOOP_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
LOCK_DIR="$BASE_DIR/runner.lock"
RECOVER_DIR="$BASE_DIR/runner.recover.lock"
META_FILE="$LOCK_DIR/owner"

pid_alive() {
  local pid="$1"
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  local err=""
  if kill -0 "$pid" 2>/dev/null; then
    return 0
  fi
  err="$(LC_ALL=C kill -0 "$pid" 2>&1 || true)"
  # EPERM means the process exists under another user — do not treat as dead.
  [[ "$err" == *"Operation not permitted"* || "$err" == *"not permitted"* ]]
}

read_owner_field() {
  local key="$1"
  [[ -f "$META_FILE" ]] || return 1
  awk -F= -v k="$key" '$1 == k { print substr($0, length(k) + 2); exit }' "$META_FILE"
}

write_owner_atomic() {
  local owner_pid="$1"
  local role="$2"
  local tmp="$LOCK_DIR/owner.tmp.$$"
  printf 'pid=%s\nrole=%s\nstarted_at=%s\n' \
    "$owner_pid" "$role" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$tmp"
  mv -f "$tmp" "$META_FILE"
}

try_recover_stale() {
  # Serialize stale-lock cleanup so two waiters cannot delete a fresh lock.
  mkdir "$RECOVER_DIR" 2>/dev/null || return 1
  trap 'rmdir "$RECOVER_DIR" 2>/dev/null || true' RETURN

  if [[ ! -d "$LOCK_DIR" ]]; then
    return 0
  fi
  local existing_pid=""
  existing_pid="$(read_owner_field pid || true)"
  if [[ -n "$existing_pid" ]] && ! pid_alive "$existing_pid"; then
    local existing_role=""
    existing_role="$(read_owner_field role || true)"
    echo "WARN: recovering stale lock from dead pid=$existing_pid role=${existing_role:-unknown}" >&2
    rm -rf "$LOCK_DIR"
    return 0
  fi
  return 1
}

acquire_lock() {
  local role="${1:-manual}"
  local owner_pid="${2:-}"
  if [[ -z "$owner_pid" ]]; then
    echo "ERROR: acquire requires an explicit live owner PID (e.g. \$\$)" >&2
    return 64
  fi
  mkdir -p "$BASE_DIR" "$BASE_DIR/logs"

  if mkdir "$LOCK_DIR" 2>/dev/null; then
    write_owner_atomic "$owner_pid" "$role"
    return 0
  fi

  if try_recover_stale; then
    if mkdir "$LOCK_DIR" 2>/dev/null; then
      write_owner_atomic "$owner_pid" "$role"
      return 0
    fi
  fi

  echo "BUSY: lock held by pid=$(read_owner_field pid || echo unknown) role=$(read_owner_field role || echo unknown) since $(read_owner_field started_at || echo unknown)" >&2
  return 10
}

release_lock() {
  local expected_pid="${1:-}"
  if [[ ! -d "$LOCK_DIR" ]]; then
    return 0
  fi
  if [[ -z "$expected_pid" ]]; then
    echo "REFUSED: release requires an explicit owner PID (use force-unlock to clear a stuck lock)" >&2
    return 64
  fi
  local current_pid=""
  current_pid="$(read_owner_field pid || true)"
  if [[ -z "$current_pid" || "$current_pid" != "$expected_pid" ]]; then
    echo "REFUSED: lock owned by pid=${current_pid:-missing}, not $expected_pid" >&2
    return 1
  fi
  rm -rf "$LOCK_DIR"
}

force_unlock() {
  rm -rf "$LOCK_DIR" "$RECOVER_DIR"
  echo "FORCE_UNLOCKED"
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
    echo "STALE pid=${p:-missing} role=${r:-unknown} started_at=${s:-unknown}"
    return 2
  fi
  echo "UNLOCKED"
  return 0
}

cmd="${1:-status}"
shift || true
case "$cmd" in
  acquire)
    acquire_lock "${1:-manual}" "${2:-}"
    ;;
  release)
    release_lock "${1:-}"
    ;;
  force-unlock)
    force_unlock
    ;;
  status)
    status_lock
    ;;
  run)
    role="${1:-manual}"
    shift || true
    if [[ $# -eq 0 ]]; then
      echo "usage: lock.sh run <role> <command...>" >&2
      exit 64
    fi
    acquire_lock "$role" "$$"
    trap 'ec=$?; release_lock "$$" || true; exit "$ec"' EXIT
    trap 'release_lock "$$" || true; exit 130' INT
    trap 'release_lock "$$" || true; exit 143' TERM
    "$@"
    ;;
  *)
    echo "usage: lock.sh {acquire <role> <pid>|release <pid>|force-unlock|status|run <role> <command...>}" >&2
    exit 64
    ;;
esac
