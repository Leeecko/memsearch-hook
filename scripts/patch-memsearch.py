#!/usr/bin/env python3
"""Idempotent patcher & auditor ensuring memsearch respects user endpoint/auth config.

Fixes two upstream issues without hardcoding user paths or versions:
1. Claude Code plugin (`hooks/stop.sh` & `scripts/maintenance-runner.py`):
   Clears Claude Desktop / host-managed takeover env vars (such as
   `CLAUDE_CODE_HOST_AUTH_ENV_VAR` and `CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST`)
   and empty placeholder overrides before spawning `claude -p`, so the child
   process respects `~/.claude/settings.json` (and preserves any genuine
   user-exported terminal env vars).
2. MemSearch Python core (`compact.py` & `maintenance.py`):
   Passes `base_url`, `api_key`, and `auth_token` to `anthropic.Anthropic` /
   `anthropic.AsyncAnthropic`, resolving priority:
   explicit memsearch config -> process env -> `$CLAUDE_CONFIG_DIR/settings.json`
   (or `~/.claude/settings.json`) -> SDK defaults.

Usage:
  python scripts/patch-memsearch.py --check
  python scripts/patch-memsearch.py --apply
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

MARKER_STOP = "# [memsearch-hook:sanitize-claude-env]"
MARKER_MAINT_RUNNER = "# [memsearch-hook:sanitize-claude-env]"
MARKER_COMPACT = "# [memsearch-hook:anthropic-config]"
MARKER_MAINT_CORE = "# [memsearch-hook:anthropic-config]"

STOP_SH_OLD = """  set +e
  SUMMARY=$(printf '%s' "$LLM_PROMPT" | MEMSEARCH_NO_WATCH=1 MEMSEARCH_DISABLE=1 CLAUDECODE= _run_summarizer claude -p \\
    ${CLAUDE_SAFE_MODE_ARG:+"$CLAUDE_SAFE_MODE_ARG"} \\
    --strict-mcp-config \\
    --tools "" \\
    --model "$SUMMARIZE_MODEL" \\
    --no-session-persistence \\
    --no-chrome \\
    2>/dev/null)
  SUMMARY_STATUS=$?
  set -e"""

STOP_SH_NEW = """  # [memsearch-hook:sanitize-claude-env]
  _run_claude_p_clean() {
    (
      local _host_managed=false
      if [ -n "${CLAUDE_CODE_HOST_AUTH_ENV_VAR:-}" ] || [ -n "${CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST:-}" ]; then
        _host_managed=true
      fi
      unset CLAUDECODE \\
        CLAUDE_CODE_HOST_AUTH_ENV_VAR \\
        CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST \\
        CLAUDE_CODE_SDK_HAS_HOST_AUTH_REFRESH \\
        CLAUDE_CODE_HOST_SESSION_ID \\
        CLAUDE_CODE_CHILD_SESSION \\
        CLAUDE_CODE_MESSAGING_SOCKET \\
        CLAUDE_CODE_MESSAGING_TOKEN \\
        CLAUDE_CODE_SESSION_ID \\
        CLAUDE_CODE_ENTRYPOINT \\
        CLAUDE_CODE_SIMPLE \\
        CLAUDE_PID
      # Under Desktop/host sessions, clear host-injected base URL when no auth token
      # is present in the shell env so claude -p loads the matched pair from settings.json.
      if [ "$_host_managed" = true ] && [ -z "${ANTHROPIC_AUTH_TOKEN:-}" ] && [ -z "${ANTHROPIC_API_KEY:-}" ]; then
        unset ANTHROPIC_BASE_URL
      fi
      # Clear empty placeholder env vars injected by host apps so they do not shadow settings.json.
      for _v in ANTHROPIC_BASE_URL ANTHROPIC_AUTH_TOKEN ANTHROPIC_API_KEY \\
        ANTHROPIC_DEFAULT_HAIKU_MODEL ANTHROPIC_DEFAULT_SONNET_MODEL ANTHROPIC_DEFAULT_OPUS_MODEL \\
        ANTHROPIC_DEFAULT_FABLE_MODEL ANTHROPIC_DEFAULT_MYTHOS_MODEL \\
        CLAUDE_CODE_USE_BEDROCK CLAUDE_CODE_USE_VERTEX CLAUDE_CODE_USE_FOUNDRY \\
        CLAUDE_CODE_USE_GATEWAY CLAUDE_CODE_USE_MANTLE \\
        CLAUDE_CODE_USE_ANTHROPIC_AWS CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD; do
        if [ -z "${!_v:-}" ]; then
          unset "$_v"
        fi
      done
      MEMSEARCH_NO_WATCH=1 MEMSEARCH_DISABLE=1 _run_summarizer claude -p "$@"
    )
  }
  set +e
  SUMMARY=$(printf '%s' "$LLM_PROMPT" | _run_claude_p_clean \\
    ${CLAUDE_SAFE_MODE_ARG:+"$CLAUDE_SAFE_MODE_ARG"} \\
    --strict-mcp-config \\
    --tools "" \\
    --model "$SUMMARIZE_MODEL" \\
    --no-session-persistence \\
    --no-chrome \\
    2>/dev/null)
  SUMMARY_STATUS=$?
  set -e"""

MAINT_RUNNER_OLD = """        env["CLAUDECODE"] = ""
        env["MEMSEARCH_DISABLE"] = "1"
        # Journal prompts can exceed Windows command-line limits. Keep content
        # on stdin, where batch launchers cannot expand shell metacharacters.
        return run_command(cmd, env=env, cwd=ctx.project_dir, timeout=120, input_text=prompt)"""

MAINT_RUNNER_NEW = """        # [memsearch-hook:sanitize-claude-env]
        env = _sanitize_claude_env(env)
        env["MEMSEARCH_DISABLE"] = "1"
        # Journal prompts can exceed Windows command-line limits. Keep content
        # on stdin, where batch launchers cannot expand shell metacharacters.
        return run_command(cmd, env=env, cwd=ctx.project_dir, timeout=120, input_text=prompt)"""

MAINT_RUNNER_HELPER_ANCHOR = "def run_native_provider(ctx, prompt: str) -> str:"
MAINT_RUNNER_HELPER = """def _sanitize_claude_env(source_env: dict[str, str]) -> dict[str, str]:
    \"\"\"Strip Claude Desktop/host takeover vars so standalone `claude -p` respects settings.json.\"\"\"
    env = dict(source_env)
    host_managed = bool(
        env.get("CLAUDE_CODE_HOST_AUTH_ENV_VAR") or env.get("CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST")
    )
    for key in (
        "CLAUDECODE",
        "CLAUDE_CODE_HOST_AUTH_ENV_VAR",
        "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST",
        "CLAUDE_CODE_SDK_HAS_HOST_AUTH_REFRESH",
        "CLAUDE_CODE_HOST_SESSION_ID",
        "CLAUDE_CODE_CHILD_SESSION",
        "CLAUDE_CODE_MESSAGING_SOCKET",
        "CLAUDE_CODE_MESSAGING_TOKEN",
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDE_CODE_ENTRYPOINT",
        "CLAUDE_CODE_SIMPLE",
        "CLAUDE_PID",
    ):
        env.pop(key, None)
    if host_managed and not env.get("ANTHROPIC_AUTH_TOKEN") and not env.get("ANTHROPIC_API_KEY"):
        env.pop("ANTHROPIC_BASE_URL", None)
    for key in (
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL",
        "ANTHROPIC_DEFAULT_SONNET_MODEL",
        "ANTHROPIC_DEFAULT_OPUS_MODEL",
        "ANTHROPIC_DEFAULT_FABLE_MODEL",
        "ANTHROPIC_DEFAULT_MYTHOS_MODEL",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
        "CLAUDE_CODE_USE_GATEWAY",
        "CLAUDE_CODE_USE_MANTLE",
        "CLAUDE_CODE_USE_ANTHROPIC_AWS",
        "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD",
    ):
        if key in env and not env[key]:
            env.pop(key, None)
    return env


def run_native_provider(ctx, prompt: str) -> str:"""

COMPACT_CALL1_OLD = """    elif llm_provider == "anthropic":
        return await _compact_anthropic(prompt, model or "claude-sonnet-5-5")"""

COMPACT_CALL1_NEW = """    elif llm_provider == "anthropic":
        return await _compact_anthropic(prompt, model or "claude-sonnet-5-5", base_url=base_url, api_key=api_key)"""

COMPACT_CALL2_OLD = """    if provider == "anthropic":
        return await _compact_anthropic(prompt, model or "claude-sonnet-5-5")"""

COMPACT_CALL2_NEW = """    if provider == "anthropic":
        return await _compact_anthropic(prompt, model or "claude-sonnet-5-5", base_url=base_url, api_key=api_key)"""

COMPACT_FUNC_OLD = """async def _compact_anthropic(prompt: str, model: str) -> str:
    import anthropic

    client = anthropic.AsyncAnthropic()  # reads ANTHROPIC_API_KEY"""

COMPACT_FUNC_NEW = """# [memsearch-hook:anthropic-config]
def _read_claude_settings_env() -> dict[str, str]:
    \"\"\"Read user Claude Code settings.json `env` block as a low-priority fallback.\"\"\"
    import json
    from pathlib import Path

    config_dir = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    candidates = [
        (Path(config_dir).expanduser() if config_dir else Path.home() / ".claude") / "settings.json",
    ]
    for path in candidates:
        try:
            if not path.is_file():
                continue
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            env_block = data.get("env")
            if isinstance(env_block, dict):
                return {str(k): str(v) for k, v in env_block.items() if isinstance(v, str) and v}
        except Exception:
            continue
    return {}


def _resolve_anthropic_client_kwargs(
    base_url: str | None = None,
    api_key: str | None = None,
) -> dict[str, Any]:
    \"\"\"Resolve Anthropic SDK kwargs: explicit config > process env > Claude settings.json.\"\"\"
    claude_env = _read_claude_settings_env()
    kwargs: dict[str, Any] = {}

    resolved_base_url = (
        (resolve_env_ref(base_url) if base_url else "")
        or os.environ.get("ANTHROPIC_BASE_URL", "")
        or claude_env.get("ANTHROPIC_BASE_URL", "")
    ).strip()
    if resolved_base_url:
        kwargs["base_url"] = resolved_base_url

    resolved_api_key = (
        (resolve_env_ref(api_key) if api_key else "")
        or os.environ.get("ANTHROPIC_API_KEY", "")
        or claude_env.get("ANTHROPIC_API_KEY", "")
    ).strip()
    resolved_auth_token = (
        os.environ.get("ANTHROPIC_AUTH_TOKEN", "")
        or claude_env.get("ANTHROPIC_AUTH_TOKEN", "")
    ).strip()

    if resolved_api_key:
        kwargs["api_key"] = resolved_api_key
    elif resolved_auth_token:
        kwargs["auth_token"] = resolved_auth_token

    return kwargs


async def _compact_anthropic(
    prompt: str,
    model: str,
    *,
    base_url: str | None = None,
    api_key: str | None = None,
) -> str:
    import anthropic

    client = anthropic.AsyncAnthropic(**_resolve_anthropic_client_kwargs(base_url=base_url, api_key=api_key))"""

MAINT_CORE_OLD = """def _run_anthropic_with_tools(ctx: TaskContext, prompt: str, model: str | None, provider_cfg: LLMProviderConfig) -> str:
    import anthropic

    api_key = resolve_env_ref(provider_cfg.api_key) if provider_cfg.api_key else None
    client = anthropic.Anthropic(api_key=api_key) if api_key else anthropic.Anthropic()"""

MAINT_CORE_NEW = """# [memsearch-hook:anthropic-config]
def _run_anthropic_with_tools(ctx: TaskContext, prompt: str, model: str | None, provider_cfg: LLMProviderConfig) -> str:
    import anthropic
    from .compact import _resolve_anthropic_client_kwargs

    client_kwargs = _resolve_anthropic_client_kwargs(
        base_url=provider_cfg.base_url or None,
        api_key=provider_cfg.api_key or None,
    )
    client = anthropic.Anthropic(**client_kwargs)"""


def discover_claude_plugin_roots() -> list[Path]:
    config_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude")).expanduser()
    installed_json = config_dir / "plugins" / "installed_plugins.json"
    roots: list[Path] = []
    if installed_json.is_file():
        try:
            data = json.loads(installed_json.read_text(encoding="utf-8-sig"))
            plugins = data.get("plugins", {})
            for name, entries in plugins.items():
                if not name.startswith("memsearch@") or not isinstance(entries, list):
                    continue
                for entry in entries:
                    install_path = entry.get("installPath") if isinstance(entry, dict) else None
                    if install_path:
                        p = Path(install_path)
                        if p.is_dir() and p not in roots:
                            roots.append(p)
        except Exception:
            pass
    return roots


def discover_memsearch_pkg_dir() -> Path | None:
    # 1. Ask `uv tool dir` for the memsearch tool venv without hardcoding OS-specific AppData paths.
    uv = shutil.which("uv")
    if uv:
        try:
            proc = subprocess.run(
                [uv, "tool", "dir"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                tool_root = Path(proc.stdout.strip()) / "memsearch"
                for py_rel in ("Scripts/python.exe", "bin/python", "bin/python3"):
                    py = tool_root / py_rel
                    if py.is_file():
                        probe = subprocess.run(
                            [str(py), "-c", "import memsearch, pathlib; print(pathlib.Path(memsearch.__file__).parent)"],
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            timeout=5,
                            check=False,
                        )
                        if probe.returncode == 0 and probe.stdout.strip():
                            pkg = Path(probe.stdout.strip())
                            if pkg.is_dir():
                                return pkg
        except Exception:
            pass

    # 2. Fallback: parse shebang of `memsearch` on PATH (POSIX / pipx / pip).
    ms_bin = shutil.which("memsearch")
    if ms_bin:
        try:
            first_line = Path(ms_bin).read_text(encoding="utf-8", errors="ignore").splitlines()[0]
            if first_line.startswith("#!"):
                interp = first_line[2:].strip().split()[0]
                if Path(interp).is_file():
                    probe = subprocess.run(
                        [interp, "-c", "import memsearch, pathlib; print(pathlib.Path(memsearch.__file__).parent)"],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=5,
                        check=False,
                    )
                    if probe.returncode == 0 and probe.stdout.strip():
                        pkg = Path(probe.stdout.strip())
                        if pkg.is_dir():
                            return pkg
        except Exception:
            pass

    # 3. Fallback: current Python environment.
    try:
        import memsearch  # type: ignore

        return Path(memsearch.__file__).resolve().parent
    except Exception:
        return None


def _backup_file(path: Path, backup_root: Path) -> None:
    backup_root.mkdir(parents=True, exist_ok=True)
    dest = backup_root / f"{path.parent.name}_{path.name}"
    if not dest.exists():
        shutil.copy2(path, dest)


def _patch_text(
    path: Path,
    marker: str,
    replacements: list[tuple[str, str]],
    *,
    apply_changes: bool,
    backup_root: Path,
) -> str:
    if not path.is_file():
        return f"MISSING  {path}"
    raw_bytes = path.read_bytes()
    eol = "\r\n" if b"\r\n" in raw_bytes else "\n"
    text = raw_bytes.decode("utf-8")
    norm = text.replace("\r\n", "\n")

    if marker in norm:
        return f"OK       {path} (already patched)"

    updated = norm
    for old, new in replacements:
        if old not in updated:
            return f"MISMATCH {path} (upstream layout changed)"
        updated = updated.replace(old, new, 1)

    if not apply_changes:
        return f"NEEDS_FIX {path}"

    _backup_file(path, backup_root)
    final_text = updated.replace("\n", eol)
    path.write_bytes(final_text.encode("utf-8"))
    return f"PATCHED  {path}"


def main() -> int:
    parser = argparse.ArgumentParser(description="Check or patch installed memsearch plugin & core.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="Read-only check; exits non-zero if any target needs patching.")
    mode.add_argument("--apply", action="store_true", help="Idempotently apply patches with automatic backups.")
    parser.add_argument("--plugin-dir", type=Path, default=None, help="Override plugin root (for testing).")
    parser.add_argument("--pkg-dir", type=Path, default=None, help="Override memsearch Python package dir (for testing).")
    args = parser.parse_args()

    config_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude")).expanduser()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_root = config_dir / "backups" / f"memsearch-patch-{stamp}"

    plugin_roots = [args.plugin_dir] if args.plugin_dir else discover_claude_plugin_roots()
    pkg_dir = args.pkg_dir if args.pkg_dir else discover_memsearch_pkg_dir()

    results: list[str] = []
    if not plugin_roots:
        results.append("SKIP     No installed memsearch Claude Code plugin discovered")
    for root in plugin_roots:
        results.append(
            _patch_text(
                root / "hooks" / "stop.sh",
                MARKER_STOP,
                [(STOP_SH_OLD, STOP_SH_NEW)],
                apply_changes=args.apply,
                backup_root=backup_root,
            )
        )
        results.append(
            _patch_text(
                root / "scripts" / "maintenance-runner.py",
                MARKER_MAINT_RUNNER,
                [
                    (MAINT_RUNNER_HELPER_ANCHOR, MAINT_RUNNER_HELPER),
                    (MAINT_RUNNER_OLD, MAINT_RUNNER_NEW),
                ],
                apply_changes=args.apply,
                backup_root=backup_root,
            )
        )

    if pkg_dir is None:
        results.append("SKIP     No installed memsearch Python package discovered")
    else:
        results.append(
            _patch_text(
                pkg_dir / "compact.py",
                MARKER_COMPACT,
                [
                    (COMPACT_CALL1_OLD, COMPACT_CALL1_NEW),
                    (COMPACT_CALL2_OLD, COMPACT_CALL2_NEW),
                    (COMPACT_FUNC_OLD, COMPACT_FUNC_NEW),
                ],
                apply_changes=args.apply,
                backup_root=backup_root,
            )
        )
        results.append(
            _patch_text(
                pkg_dir / "maintenance.py",
                MARKER_MAINT_CORE,
                [(MAINT_CORE_OLD, MAINT_CORE_NEW)],
                apply_changes=args.apply,
                backup_root=backup_root,
            )
        )

    for line in results:
        print(line)

    bad = [r for r in results if r.startswith(("NEEDS_FIX", "MISMATCH", "MISSING"))]
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
