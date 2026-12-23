#!/usr/bin/env python3
"""Adaptive SessionStart(compact) checkpoint injector for Claude Code.

Zero hardcoded paths, UTF-8 safe (BOM/CRLF tolerant), cross-platform (Windows/macOS/Linux).
Resolves `.claude/CURRENT_TASK.md` from CLAUDE_PROJECT_DIR -> hook stdin cwd ->
current working directory. Each is searched upward to its own repository root, never beyond
it, so a checkpoint belonging to an unrelated outer project is not injected.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

CHECKPOINT_REL = Path(".claude") / "CURRENT_TASK.md"
# Claude Code caps additionalContext at 10,000 characters; beyond that only a preview is
# injected. Leave room for the header and the truncation notice.
MAX_CHARS = 9500
HEADER = (
    "=== 上下文已压缩，请先核对以下独立任务检查点"
    "（.claude/CURRENT_TASK.md），缺失细节请调用 memory-recall ==="
)


def _configure_stdio() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _normalize_path(raw: str | None) -> Path | None:
    if not raw:
        return None
    text = raw.strip().strip('"').strip("'")
    if not text:
        return None
    # Convert MSYS/Git Bash drive paths (e.g. /c/Users/...) on native Windows Python.
    if os.name == "nt":
        match = re.match(r"^/([a-zA-Z])(?:/(.*))?$", text)
        if match:
            drive = match.group(1).upper()
            rest = match.group(2) or ""
            text = f"{drive}:/{rest}"
    try:
        return Path(text).expanduser().resolve()
    except Exception:
        try:
            return Path(text).expanduser()
        except Exception:
            return None


def _read_hook_cwd() -> str | None:
    if sys.stdin is None or sys.stdin.isatty():
        return None
    try:
        raw = sys.stdin.read()
        if not raw or not raw.strip():
            return None
        data = json.loads(raw)
        if isinstance(data, dict):
            cwd = data.get("cwd")
            if isinstance(cwd, str) and cwd.strip():
                return cwd
    except Exception:
        return None
    return None


def _search_dirs(seed: Path, home: Path | None) -> list[Path]:
    """Return seed..repository root, or only seed when it is not inside a repository.

    Looks for `.git` directly, so no git process is needed.
    """
    dirs: list[Path] = []
    for directory in (seed, *seed.parents):
        # Never treat ~/.claude/CURRENT_TASK.md as a project task checkpoint.
        if home is not None and directory == home:
            break
        dirs.append(directory)
        if (directory / ".git").exists():
            return dirs
    return dirs[:1]


def _find_checkpoint() -> Path | None:
    home = _normalize_path(str(Path.home()))
    for raw in (os.environ.get("CLAUDE_PROJECT_DIR"), _read_hook_cwd(), os.getcwd()):
        seed = _normalize_path(raw)
        if seed is None or not seed.is_dir():
            continue
        for directory in _search_dirs(seed, home):
            target = directory / CHECKPOINT_REL
            if target.is_file():
                return target
    return None


def _read_text_safely(path: Path) -> str:
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return path.read_text(encoding=encoding)
        except UnicodeDecodeError:
            continue
    return path.read_text(encoding="utf-8", errors="replace")


def _emit(payload: dict) -> None:
    text = json.dumps(payload, ensure_ascii=False)
    try:
        sys.stdout.buffer.write((text + "\n").encode("utf-8"))
        sys.stdout.buffer.flush()
    except Exception:
        print(text, flush=True)


def main() -> int:
    _configure_stdio()
    checkpoint = _find_checkpoint()
    if checkpoint is None:
        _emit({})
        return 0

    content = _read_text_safely(checkpoint).replace("\r\n", "\n").strip()
    if not content:
        _emit({})
        return 0

    if len(content) > MAX_CHARS:
        content = (
            content[:MAX_CHARS].rstrip()
            + "\n\n...（检查点内容过长已截断，建议保持 .claude/CURRENT_TASK.md 在 80 行以内）"
        )

    context = f"{HEADER}\n\n{content}"
    _emit(
        {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": context,
            }
        }
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        # Never block Claude Code session startup on unexpected hook errors.
        _emit({})
        raise SystemExit(0)
