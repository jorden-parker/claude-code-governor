# claude-code-governor (`cc-gov`)

A modular, plugin-based runtime harness for **Claude Code on AWS Bedrock** that governs **session cost, context continuity, and tool-output bloat**—without sacrificing **Opus** as your primary coding brain.

Zero external dependencies (Python 3 stdlib + WAL-mode SQLite).

---

## Architecture

Claude Code registers **one** lightweight dispatcher (`bin/cc-hook <EventName>`) per lifecycle hook (`SessionStart`, `PreToolUse`, `PostToolUse`, `PreCompact`, `Stop`, `statusLine`). Enabled plugins run in-process against a shared WAL-mode SQLite store (`~/.cache/claude-code-governor/state.db`), keeping hook latency low and eliminating file-lock races across parallel terminals.

### Built-in Plugins

| Plugin | Default | Hooks | What It Does |
|---|---|---|---|
| **`cost_guard`** | Enabled | `PostToolUse`, `statusLine` | Enforces interactive session & daily Bedrock USD caps, stops 5+ consecutive tool-error retry loops, and renders live `$spent/$cap` + context % with `/compact` nudges. |
| **`read_guard`** | Enabled | `PreToolUse` | Stack-agnostic rule packs (`lockfiles`, `build_artifacts`, `generated_code`, `large_assets`) plus unbounded >150 KB file guard. |
| **`read_dedup`** | Enabled | `PreToolUse`, `PostToolUse`, `PreCompact` | Soft-blocks redundant re-reads of unchanged files (`mtime` + range check) *once* within a recent turn window, returning a regex symbol/line outline. Auto-resets on `PreCompact` so post-compaction reads are never trapped. |
| **`output_compress`** | Enabled | `PreToolUse` | Transparently rewrites noisy `Bash` commands (`pytest`, `jest`, `vitest`, `playwright`, `cargo test`, `go test`, `tsc`, `eslint`, `biome`, `ruff`, `git diff/log`) via `updatedInput` to `bin/compact-cmd`, saving full raw logs to `/tmp/cc-governor-logs/` and logging bytes saved. |
| **`session_checkpoint`** | Enabled | `SessionStart`, `PostToolUse`, `PreCompact` | Maintains a per-branch progress ledger (goal, files edited, last test status, notes). Emits plain-text compaction guidance on `PreCompact` and restores context via `hookSpecificOutput.additionalContext` on `SessionStart` (after `/clear` or `/compact`). |
| **`fast_check`** | Disabled (opt-in) | `Stop` | Runs fast per-extension linters (`ruff`, `biome`, etc.) on files edited during the turn *after* Claude finishes its batch of edits (with a `stop_hook_active` guard to prevent loops). |

### Adding Your Own Plugin
1. Create `plugins/<your_plugin>/plugin.py` subclassing `core.plugin_base.GovernorPlugin` as `class Plugin(GovernorPlugin)`.
2. Add `"<your_plugin>": { "enabled": true }` under `"plugins"` in `config/governor.json`.
3. Verify with `cc-gov plugins`.

---

## One-Command Install (Never Overwrites Workplace Settings)

Because `bedrock.enabled` defaults to `"auto"`, `claude-code-governor` inherits whatever provider, AWS region, and Bedrock model IDs your machine already has configured—no Bedrock re-configuration required.

### Option A: Zero-Touch Overlay (Recommended for Work Machines)
Clones into `~/src/claude-code-governor`, adds `bin/` to your `PATH`, and leaves `~/.claude/settings.json` **completely untouched**:
```bash
curl -fsSL https://raw.githubusercontent.com/jorden-parker/claude-code-governor/main/install.sh | bash
```
Then reload your shell and launch:
```bash
source ~/.zshrc
cc-gov launch -P opusplan
```
`cc-gov launch` passes an additive `--settings ~/.cache/claude-code-governor/overlay-settings.json` overlay to `claude`, layering the governor's hooks on top of your workplace settings without touching `~/.claude/settings.json`. (Pass `--no-statusline` if your workplace already sets a custom statusLine.)

### Option B: Additive Install (So Plain `claude` Uses It Automatically)
Same one-liner, plus merges governor hooks, `plansDirectory`, and `opusplan` into `~/.claude/settings.json` while **preserving** any existing workplace keys (creates a timestamped backup first):
```bash
curl -fsSL https://raw.githubusercontent.com/jorden-parker/claude-code-governor/main/install.sh | bash -s -- --apply-profile opusplan
```
*(Or per-repo only into gitignored `.claude/settings.local.json`: `cc-gov install --settings .claude/settings.local.json --apply-profile opusplan`)*

---

## Daily Usage

```bash
# Hybrid: Opus in Plan Mode, Sonnet in execution, Haiku subagents, $6 cap
cc-gov launch -P opusplan

# Default: Opus (medium effort) + subagents forced to Haiku (low effort), $8 cap
cc-gov launch

# Heavy debugging/architecture: Opus (high effort) + Sonnet subagents, $15 cap
cc-gov launch -P opus-deep

# Routine work: Sonnet + Haiku subagents, $4 cap
cc-gov launch -P sonnet-lean

# Zero MCP tool-schema overhead
cc-gov launch --no-mcp

# List recent plan files (stored in ./plans via plansDirectory)
cc-gov plans

# Inspect resolved Bedrock env vars & command
cc-gov launch --dry-run

# Track branch goal / next step (auto-restored after /clear or /compact)
cc-gov checkpoint --goal "Migrate checkout API to v2" --note "Next: update retry tests"
cc-gov checkpoint

# Weekly spend by model, Bedrock cache hit rate %, and plugin savings
cc-gov report --days 7

# List plugins and subscribed hooks
cc-gov plugins

# Update claude-code-governor from anywhere (pulls latest + refreshes hooks/overlay/completions)
cc-gov update

# Print shell autocompletion script manually (auto-installed by install.sh)
cc-gov completion zsh   # or bash

# Bypass all hooks for one session if needed
CC_GOV_BYPASS=1 cc-gov launch

# Cleanly uninstall
cc-gov uninstall
```
