# CLI Compatibility & Probe Notes

Live CLI probes and skill discovery were verified on macOS (December 2026); the unit test suite and CLI `install`/`doctor`/`uninstall` lifecycle are CI-tested on macOS, Ubuntu Linux, and Windows (Python 3.9 & 3.13).

## Skill Discovery Paths

`runplan install` writes real file copies automatically (never external symlinks), covering user-level paths by default or `.claude/skills/run-planner` + `.agents/skills/run-planner` with `--project`:

| CLI | Tested version | Project path | User-level path | Notes |
|-----|----------------|--------------|-----------------|-------|
| **Claude Code** | `2.1.339` | `.claude/skills/run-planner` | `~/.claude/skills/run-planner` | Symlink or copy works; `.agents/skills/` is not scanned |
| **Antigravity (`agy`)** | `1.5.26` | `.agents/skills/run-planner` | `~/.gemini/config/skills/run-planner` | **Must be a real copy** inside the project — external symlinks are ignored even without `--sandbox` |
| **Codex** | `0.167.0` | `.agents/skills/run-planner` | `~/.codex/skills/run-planner` | Copy or symlink works |
| **Grok** | `1.0.106` | `.agents/skills/run-planner` or `.grok/skills/run-planner` | `~/.grok/skills/run-planner` | Headless mode requires `--trust` to load project skills and `AGENTS.md` (`--trust` marks the folder trusted permanently). Headless `--permission-mode plan` allows file-reading tools, not shell commands. |

CLIs not found on `PATH` are marked `not installed` and skipped automatically during routing.

## Zero-Cost Usage Probes

None of these probes spend model tokens, and `runplan` executes them in parallel:

| CLI | Command / Protocol | Data returned |
|-----|--------------------|---------------|
| **Claude Code** | `claude -p /usage --output-format json --no-session-persistence --strict-mcp-config --settings '{"disableAllHooks":true}'`: a reading saves no session, starts none of your MCP servers or connectors, and runs none of your user, project or plugin hooks (organization-managed hooks still run); checked on `2.1.346` (a claude without these flags stops at the first flag it does not know, and the probe fails soft with claude's own error and a note to update Claude Code) | Weekly % used (all models + Fable separately), session % used when present, and reset timestamps; footer usage tips are ignored |
| **Antigravity (`agy`)** | `agy usage --json` | Remaining fraction and ISO reset timestamps per bucket (`5h` and `weekly`) |
| **Codex** | `codex app-server` JSON-RPC `account/rateLimits/read` | `5h` and `weekly` % used, Unix reset timestamps, bought credit balance, and whether plan limits are exhausted |
| **Grok** | `grok agent --no-leader stdio` (ACP JSON-RPC) `_x.ai/billing`, no prompt sent; checked on `1.0.112` (a grok that does not know `--no-leader` stops at the flag, and the probe's error says to update) | Percent of the plan's current period used and the period's end; a pool still on `probe = manual` uses `runplan budget grok <percent>` (flagged as stale after 7 days) |

**Failure policy:** If a vendor changes its output format or a probe times out, `runplan` fails soft — it falls back to a manual budget if you set one, or marks the pool `usage unknown` with a warning rather than crashing.

## Measured Credit Reference (Codex)

Three tiny low-effort `gpt-6.2-sol` calls measured `0.7`, `0.95`, and `1.37` credits on 2026-12-08. Real full-context audits on heavier models (`gpt-6.2-astra`, weight 2) spend significantly more; `picks.example.ini` keeps a conservative `min_credits = 1000` floor per unit of weight that you can tune in `~/.config/run-planner/picks.ini`.
