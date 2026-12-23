#!/usr/bin/env bash
# Offline regression suite for memsearch config-respecting patches.
# Usage: bash tests/test_memsearch_env.sh
set -u

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PATCHER="$REPO_ROOT/scripts/patch-memsearch.py"
T="$(mktemp -d)"
trap 'rm -rf "$T"' EXIT
fails=0

ok() { echo "ok   $1"; }
fail() { echo "FAIL $1${2:+ ($2)}"; fails=$((fails+1)); }

# Resolve system uv Python or fallback python3 (never repo .venv)
PY=""
if command -v uv >/dev/null 2>&1; then
  UV_PY="$(uv python find --system --no-project --no-python-downloads 2>/dev/null || true)"
  if [ -n "$UV_PY" ]; then
    command -v cygpath >/dev/null 2>&1 && UV_PY="$(cygpath -u "$UV_PY" 2>/dev/null || printf '%s' "$UV_PY")"
    [ -f "$UV_PY" ] && PY="$UV_PY"
  fi
fi
[ -n "$PY" ] || PY="$(command -v python3 || command -v python)"

PATCHER_NATIVE="$PATCHER"
command -v cygpath >/dev/null 2>&1 && PATCHER_NATIVE="$(cygpath -w "$PATCHER")"

# 1. Verify live installed plugin + core pass `--check`
if "$PY" -I "$PATCHER_NATIVE" --check >/dev/null 2>&1; then
  ok "installed memsearch plugin & core pass --check"
else
  fail "installed memsearch plugin & core pass --check"
fi

# 2. Test idempotency on a copy of the installed plugin & core
PLUGIN_ROOT="$("$PY" -I -c '
import json, os
from pathlib import Path
cfg = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))
d = json.loads((cfg / "plugins" / "installed_plugins.json").read_text(encoding="utf-8-sig"))
for k, v in d.get("plugins", {}).items():
    if k.startswith("memsearch@") and v:
        print(v[0]["installPath"])
        break
')"
command -v cygpath >/dev/null 2>&1 && PLUGIN_ROOT_U="$(cygpath -u "$PLUGIN_ROOT")" || PLUGIN_ROOT_U="$PLUGIN_ROOT"

if [ -d "$PLUGIN_ROOT_U" ]; then
  # 3. Test stop.sh env sanitization using a mock `claude` binary
  MOCK_BIN="$T/mockbin"
  mkdir -p "$MOCK_BIN" "$T/repo/.git"
  cat > "$MOCK_BIN/claude" <<'MOCK'
#!/usr/bin/env bash
if [ "${1:-}" = "--help" ]; then
  echo "  --safe-mode"
  exit 0
fi
cat >/dev/null
printf 'HOST_AUTH=%s|MANAGED=%s|BASE=%s|TOKEN=%s|BEDROCK=%s|HAIKU=%s|CC=%s\n' \
  "${CLAUDE_CODE_HOST_AUTH_ENV_VAR-UNSET}" \
  "${CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST-UNSET}" \
  "${ANTHROPIC_BASE_URL-UNSET}" \
  "${ANTHROPIC_AUTH_TOKEN-UNSET}" \
  "${CLAUDE_CODE_USE_BEDROCK-UNSET}" \
  "${ANTHROPIC_DEFAULT_HAIKU_MODEL-UNSET}" \
  "${CLAUDECODE-UNSET}"
MOCK
  chmod +x "$MOCK_BIN/claude"

  # Minimal transcript with 3 lines
  TRANS="$T/session.jsonl"
  cat > "$TRANS" <<'JSONL'
{"type":"user","uuid":"u1","message":{"content":"Please test memsearch hook sanitization."}}
{"type":"assistant","uuid":"a1","message":{"content":[{"type":"text","text":"Testing hook sanitization now."}]}}
{"type":"user","uuid":"u2","message":{"content":"Confirm settings.json is respected."}}
JSONL
  TRANS_NATIVE="$TRANS"
  command -v cygpath >/dev/null 2>&1 && TRANS_NATIVE="$(cygpath -w "$TRANS")"

  # 3a. Desktop App host-takeover env: host vars & empty placeholders & host-only BASE_URL cleared
  rm -rf "$T/repo/.memsearch"
  (
    cd "$T/repo"
    printf '{"transcript_path":"%s","stop_hook_active":false}' "${TRANS_NATIVE//\\/\\\\}" | \
      env PATH="$MOCK_BIN:$PATH" \
      CLAUDE_PROJECT_DIR="$T/repo" \
      CLAUDECODE="1" \
      CLAUDE_CODE_HOST_AUTH_ENV_VAR="HOST_SECRET" \
      CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST="1" \
      CLAUDE_CODE_SDK_HAS_HOST_AUTH_REFRESH="1" \
      ANTHROPIC_BASE_URL="https://host.invalid" \
      ANTHROPIC_DEFAULT_HAIKU_MODEL="" \
      CLAUDE_CODE_USE_BEDROCK="" \
      bash "$PLUGIN_ROOT_U/hooks/stop.sh" >/dev/null
  )
  MEM_OUT="$(cat "$T/repo/.memsearch/memory/"*.md 2>/dev/null || true)"
  if [[ "$MEM_OUT" == *"HOST_AUTH=UNSET|MANAGED=UNSET|BASE=UNSET|TOKEN=UNSET|BEDROCK=UNSET|HAIKU=UNSET|CC=UNSET"* ]]; then
    ok "stop.sh strips Desktop host takeover vars & empty placeholders"
  else
    fail "stop.sh strips Desktop host takeover vars & empty placeholders" "$MEM_OUT"
  fi

  # 3b. Genuine user terminal env vars must be preserved untouched
  rm -rf "$T/repo/.memsearch"
  (
    cd "$T/repo"
    printf '{"transcript_path":"%s","stop_hook_active":false}' "${TRANS_NATIVE//\\/\\\\}" | \
      env -u CLAUDE_CODE_HOST_AUTH_ENV_VAR \
      -u CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST \
      PATH="$MOCK_BIN:$PATH" \
      CLAUDE_PROJECT_DIR="$T/repo" \
      ANTHROPIC_BASE_URL="https://custom.relay.example" \
      ANTHROPIC_AUTH_TOKEN="user-token-xyz" \
      CLAUDE_CODE_USE_BEDROCK="1" \
      ANTHROPIC_DEFAULT_HAIKU_MODEL="my-haiku" \
      bash "$PLUGIN_ROOT_U/hooks/stop.sh" >/dev/null
  )
  MEM_OUT2="$(cat "$T/repo/.memsearch/memory/"*.md 2>/dev/null || true)"
  if [[ "$MEM_OUT2" == *"HOST_AUTH=UNSET|MANAGED=UNSET|BASE=https://custom.relay.example|TOKEN=user-token-xyz|BEDROCK=1|HAIKU=my-haiku|CC=UNSET"* ]]; then
    ok "stop.sh preserves genuine user terminal env vars"
  else
    fail "stop.sh preserves genuine user terminal env vars" "$MEM_OUT2"
  fi

  # 4. Test maintenance-runner.py _sanitize_claude_env
  RUNNER_PY="$PLUGIN_ROOT_U/scripts/maintenance-runner.py"
  command -v cygpath >/dev/null 2>&1 && RUNNER_PY_NATIVE="$(cygpath -w "$RUNNER_PY")" || RUNNER_PY_NATIVE="$RUNNER_PY"
  if "$PY" -I - "$RUNNER_PY_NATIVE" <<'PYTEST'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("mr", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

desktop = {
    "PATH": "/usr/bin",
    "CLAUDECODE": "1",
    "CLAUDE_CODE_HOST_AUTH_ENV_VAR": "X",
    "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST": "1",
    "ANTHROPIC_BASE_URL": "https://host.invalid",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "",
    "CLAUDE_CODE_USE_BEDROCK": "",
}
cleaned = mod._sanitize_claude_env(desktop)
for k in ("CLAUDECODE", "CLAUDE_CODE_HOST_AUTH_ENV_VAR", "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST",
          "ANTHROPIC_BASE_URL", "ANTHROPIC_DEFAULT_HAIKU_MODEL", "CLAUDE_CODE_USE_BEDROCK"):
    assert k not in cleaned, f"{k} should be stripped"

terminal = {
    "PATH": "/usr/bin",
    "ANTHROPIC_BASE_URL": "https://user.relay",
    "ANTHROPIC_AUTH_TOKEN": "tok",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "custom-haiku",
    "CLAUDE_CODE_USE_BEDROCK": "1",
}
kept = mod._sanitize_claude_env(terminal)
assert kept["ANTHROPIC_BASE_URL"] == "https://user.relay"
assert kept["ANTHROPIC_AUTH_TOKEN"] == "tok"
assert kept["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "custom-haiku"
assert kept["CLAUDE_CODE_USE_BEDROCK"] == "1"
PYTEST
  then
    ok "maintenance-runner.py _sanitize_claude_env handles Desktop and CLI envs"
  else
    fail "maintenance-runner.py _sanitize_claude_env handles Desktop and CLI envs"
  fi
else
  fail "locate installed memsearch plugin root"
fi

# 5. Test memsearch Python core anthropic base_url / api_key / auth_token resolution
MEM_TOOL_DIR="$(uv tool dir 2>/dev/null || true)"
MEM_PY=""
if [ -n "$MEM_TOOL_DIR" ]; then
  command -v cygpath >/dev/null 2>&1 && MEM_TOOL_DIR="$(cygpath -u "$MEM_TOOL_DIR")"
  for rel in Scripts/python.exe bin/python bin/python3; do
    if [ -f "$MEM_TOOL_DIR/memsearch/$rel" ]; then
      MEM_PY="$MEM_TOOL_DIR/memsearch/$rel"
      break
    fi
  done
fi

if [ -n "$MEM_PY" ]; then
  T_NATIVE="$T"
  command -v cygpath >/dev/null 2>&1 && T_NATIVE="$(cygpath -w "$T")"
  if "$MEM_PY" - "$T_NATIVE" <<'PYTEST'
import asyncio, json, os, sys, types
from pathlib import Path
from memsearch.compact import _resolve_anthropic_client_kwargs, compact_chunks, summarize_text
from memsearch.config import LLMProviderConfig
from memsearch.maintenance import _run_anthropic_with_tools

tmp = Path(sys.argv[1])
cfg_dir = tmp / "claude_cfg"
cfg_dir.mkdir(parents=True, exist_ok=True)
(cfg_dir / "settings.json").write_text(
    json.dumps({
        "env": {
            "ANTHROPIC_BASE_URL": "https://settings.relay.example",
            "ANTHROPIC_AUTH_TOKEN": "settings-tok",
        }
    }),
    encoding="utf-8",
)

# Clear process env for deterministic testing
for k in ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
    os.environ.pop(k, None)
os.environ["CLAUDE_CONFIG_DIR"] = str(cfg_dir)

# Priority 3: falls back to Claude settings.json
kw = _resolve_anthropic_client_kwargs()
assert kw == {"base_url": "https://settings.relay.example", "auth_token": "settings-tok"}, kw

# Priority 2: process env overrides settings.json
os.environ["ANTHROPIC_BASE_URL"] = "https://env.relay.example"
os.environ["ANTHROPIC_API_KEY"] = "env-key"
kw = _resolve_anthropic_client_kwargs()
assert kw == {"base_url": "https://env.relay.example", "api_key": "env-key"}, kw

# Priority 1: explicit memsearch config overrides process env
kw = _resolve_anthropic_client_kwargs(base_url="https://cfg.relay.example", api_key="cfg-key")
assert kw == {"base_url": "https://cfg.relay.example", "api_key": "cfg-key"}, kw

# Verify compact_chunks, summarize_text, and _run_anthropic_with_tools pass kwargs to anthropic SDK
captured = []

class FakeBlock:
    type = "text"
    text = "ok-summary"

class FakeResp:
    content = [FakeBlock()]

class FakeAsyncMessages:
    async def create(self, **kwargs):
        return FakeResp()

class FakeSyncMessages:
    def create(self, **kwargs):
        return FakeResp()

class FakeAsyncAnthropic:
    def __init__(self, **kwargs):
        captured.append(("async", kwargs))
        self.messages = FakeAsyncMessages()

class FakeAnthropic:
    def __init__(self, **kwargs):
        captured.append(("sync", kwargs))
        self.messages = FakeSyncMessages()

fake_mod = types.ModuleType("anthropic")
fake_mod.AsyncAnthropic = FakeAsyncAnthropic
fake_mod.Anthropic = FakeAnthropic
sys.modules["anthropic"] = fake_mod

res1 = asyncio.run(compact_chunks([{"content": "hello"}], llm_provider="anthropic", base_url="https://custom.1", api_key="k1"))
assert res1 == "ok-summary"
res2 = asyncio.run(summarize_text("hello", llm_provider="anthropic", base_url="https://custom.2", api_key="k2"))
assert res2 == "ok-summary"
res3 = _run_anthropic_with_tools(None, "hello", "claude-haiku-5-5", LLMProviderConfig(type="anthropic", base_url="https://custom.3", api_key="k3"))
assert res3 == "ok-summary"

assert captured == [
    ("async", {"base_url": "https://custom.1", "api_key": "k1"}),
    ("async", {"base_url": "https://custom.2", "api_key": "k2"}),
    ("sync", {"base_url": "https://custom.3", "api_key": "k3"}),
], captured
PYTEST
  then
    ok "memsearch compact.py & maintenance.py respect base_url/api_key/auth_token & settings.json"
  else
    fail "memsearch compact.py & maintenance.py respect base_url/api_key/auth_token & settings.json"
  fi
else
  fail "locate memsearch uv tool Python"
fi

echo "failures: $fails"
[ "$fails" -eq 0 ]
