#!/usr/bin/env bash
# Adaptive launcher for SessionStart(compact) checkpoint injection.
# Priority: uv-managed Python -> python3 -> python -> py -3 -> pure shell fallback.
# Zero hardcoded user/system paths; cross-platform (Windows Git Bash / macOS / Linux).

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY_SCRIPT="$SCRIPT_DIR/compact-checkpoint.py"

# Ensure common user bin directories are discoverable in minimal hook environments.
for p in "$HOME/.local/bin" "$HOME/.cargo/bin" "$HOME/bin" "/usr/local/bin"; do
  if [ -d "$p" ] && [[ ":$PATH:" != *":$p:"* ]]; then
    export PATH="$p:$PATH"
  fi
done

# Capture stdin once (with a short deadline) so fallbacks can reuse the exact payload.
HOOK_INPUT=""
if [ ! -t 0 ]; then
  if command -v timeout >/dev/null 2>&1; then
    HOOK_INPUT="$(timeout 2 cat 2>/dev/null || true)"
  elif command -v perl >/dev/null 2>&1; then
    HOOK_INPUT="$(perl -e 'alarm 2; local $/; $_ = <STDIN>; print if defined' 2>/dev/null || true)"
  else
    HOOK_INPUT="$(cat 2>/dev/null || true)"
  fi
fi

# Convert script path to Windows-native form when running under MSYS/Git Bash.
PY_SCRIPT_NATIVE="$PY_SCRIPT"
if [[ "${OSTYPE:-}" == msys* || "${OSTYPE:-}" == cygwin* ]] && command -v cygpath >/dev/null 2>&1; then
  PY_SCRIPT_NATIVE="$(cygpath -w "$PY_SCRIPT" 2>/dev/null || printf '%s' "$PY_SCRIPT")"
fi

_run_with_python() {
  local out
  if out="$(printf '%s' "$HOOK_INPUT" | "$@" -I "$PY_SCRIPT_NATIVE" 2>/dev/null)" && [ -n "$out" ]; then
    printf '%s\n' "$out"
    return 0
  fi
  return 1
}

_is_real_python3() {
  "$@" -I -c 'import sys; sys.exit(0 if sys.version_info[0] == 3 else 1)' </dev/null >/dev/null 2>&1
}

# 1. Prefer uv-managed Python. --system --no-project is required: without it uv returns the
#    current repository's .venv, which would run repository-controlled code.
if command -v uv >/dev/null 2>&1; then
  UV_PY="$(uv python find --system --no-project --no-python-downloads 2>/dev/null || true)"
  if [ -n "$UV_PY" ]; then
    if [[ "${OSTYPE:-}" == msys* || "${OSTYPE:-}" == cygwin* ]] && command -v cygpath >/dev/null 2>&1; then
      UV_PY_EXEC="$(cygpath -u "$UV_PY" 2>/dev/null || printf '%s' "$UV_PY")"
    else
      UV_PY_EXEC="$UV_PY"
    fi
    if [ -x "$UV_PY_EXEC" ] || [ -f "$UV_PY_EXEC" ]; then
      if _is_real_python3 "$UV_PY_EXEC" && _run_with_python "$UV_PY_EXEC"; then
        exit 0
      fi
    fi
  fi
fi

# 2. Fallback to PATH python3 / python (automatically skips Windows Store stub & Python 2).
for candidate in python3 python; do
  if py_bin="$(command -v "$candidate" 2>/dev/null)" && _is_real_python3 "$py_bin"; then
    if _run_with_python "$py_bin"; then
      exit 0
    fi
  fi
done

# 3. Fallback to Windows Python launcher `py -3`.
if py_launcher="$(command -v py 2>/dev/null)" && _is_real_python3 "$py_launcher" -3; then
  if _run_with_python "$py_launcher" -3; then
    exit 0
  fi
fi

# 4. Ultimate zero-Python POSIX shell fallback.
# Searches upward to the repository root only, matching compact-checkpoint.py.
_find_checkpoint_shell() {
  local base start dir found home_norm
  home_norm="$(cd "$HOME" 2>/dev/null && pwd -P || printf '%s' "$HOME")"
  for base in "${CLAUDE_PROJECT_DIR:-}" "$(pwd)"; do
    [ -n "$base" ] && [ -d "$base" ] || continue
    start="$(cd "$base" 2>/dev/null && pwd -P)" || continue
    [ "$start" != "$home_norm" ] || continue
    dir="$start"
    found=""
    while [ "$dir" != "$home_norm" ]; do
      if [ -z "$found" ] && [ -f "$dir/.claude/CURRENT_TASK.md" ]; then
        found="$dir/.claude/CURRENT_TASK.md"
      fi
      if [ -e "$dir/.git" ]; then
        [ -n "$found" ] && { printf '%s\n' "$found"; return 0; }
        break
      fi
      [ "$dir" != "$(dirname "$dir")" ] || break
      dir="$(dirname "$dir")"
    done
    if [ -f "$start/.claude/CURRENT_TASK.md" ]; then
      printf '%s\n' "$start/.claude/CURRENT_TASK.md"
      return 0
    fi
  done
  return 1
}

if CP_FILE="$(_find_checkpoint_shell)" && [ -s "$CP_FILE" ]; then
  printf '%s\n\n' '=== 上下文已压缩，请先核对以下独立任务检查点（.claude/CURRENT_TASK.md），缺失细节请调用 memory-recall ==='
  sed '1s/^\xef\xbb\xbf//' "$CP_FILE" 2>/dev/null || cat "$CP_FILE"
  printf '\n'
fi

exit 0
