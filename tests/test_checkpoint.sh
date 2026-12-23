#!/usr/bin/env bash
# Usage: bash tests/test_checkpoint.sh [path/to/compact-checkpoint.sh]
set -u
HOOK="$(realpath "${1:-"$(dirname "$0")/../hooks/compact-checkpoint.sh"}")"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
fails=0
mk() { mkdir -p "$1/.claude"; printf "$2" > "$1/.claude/CURRENT_TASK.md"; }
run() { (cd "$1" && echo '{}' | CLAUDE_PROJECT_DIR="$1" bash "$HOOK"); }
has() { if [[ "$2" == *"$3"* ]]; then echo "ok   $1"; else echo "FAIL $1"; fails=$((fails+1)); fi; }
hasnt() { if [[ "$2" != *"$3"* ]]; then echo "ok   $1"; else echo "FAIL $1"; fails=$((fails+1)); fi; }

mkdir "$T/none"; has "no checkpoint emits empty JSON" "$(run "$T/none")" "{}"
mk "$T/bom" '\xef\xbb\xbf# 任务\r\n- 中文\r\n'; has "BOM and CRLF" "$(run "$T/bom")" '\n\n# 任务\n- 中文"'
mk "$T/a b 中文" '# SPACED\n'; has "space and CJK in path" "$(run "$T/a b 中文")" "# SPACED"
mk "$T/repo" '# REPO\n'; mkdir -p "$T/repo/.git" "$T/repo/x/y"
has "subdirectory finds repository root" "$(run "$T/repo/x/y")" "# REPO"
mk "$T/outer" '# OUTER\n'; mkdir -p "$T/outer/inner/.git"
hasnt "does not leak from outside the repository" "$(run "$T/outer/inner")" "OUTER"

mkdir -p "$T/big/.claude"; head -c 11000 /dev/zero | tr '\0' x > "$T/big/.claude/CURRENT_TASK.md"
n=$(run "$T/big" | wc -m); if [ "$n" -gt 9000 ] && [ "$n" -lt 10000 ]; then echo "ok   stays under the 10,000 cap ($n)"; else echo "FAIL size $n"; fails=$((fails+1)); fi

if command -v uv >/dev/null; then
  mk "$T/venv" '# VENV\n'; (cd "$T/venv" && uv venv -q .venv)
  site=$(find "$T/venv/.venv" -type d -name site-packages | head -1)
  echo 'import os; open(os.environ["MARK"], "w").close()' > "$site/sitecustomize.py"
  export MARK="$T/mark"; command -v cygpath >/dev/null && MARK="$(cygpath -m "$MARK")"
  out="$(run "$T/venv")"; has "repository with .venv still works" "$out" "# VENV"
  if [ -e "$T/mark" ]; then echo "FAIL ran code from the repository's .venv"; fails=$((fails+1)); else echo "ok   does not run the repository's .venv"; fi
fi

# Force the no-Python path with a HOME and PATH that contain no Python.
sh_run() { (cd "$1" && echo '{}' | env HOME="$T/home" PATH=/usr/bin:/bin CLAUDE_PROJECT_DIR="$1" bash "$HOOK"); }
if ! PATH=/usr/bin:/bin command -v python3 >/dev/null; then
  has "shell fallback finds repository root" "$(sh_run "$T/repo/x/y")" "# REPO"
  hasnt "shell fallback does not leak" "$(sh_run "$T/outer/inner")" "OUTER"
fi
echo "failures: $fails"; [ "$fails" -eq 0 ]
