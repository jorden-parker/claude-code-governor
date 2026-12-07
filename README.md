# claude-code-governor (`cc-gov`)

A modular, plugin-based runtime harness for **Claude Code** (Anthropic API, AWS Bedrock, or Vertex) that keeps **session costs low while using Opus for planning**—via `opusplan` (Opus in Plan Mode, Sonnet in execution), Haiku subagents, context continuity across `/clear`, and tool-output compression.

Zero external dependencies (Python 3 stdlib + WAL-mode SQLite).

---

## Architecture

Claude Code registers **one** lightweight dispatcher (`bin/cc-hook <EventName>`) per lifecycle hook (`SessionStart`, `PreToolUse`, `PostToolUse`, `PostToolUseFailure`, `PreCompact`, `Stop`, `statusLine`). Enabled plugins run in-process against a shared WAL-mode SQLite store (`~/.cache/claude-code-governor/state.db`), keeping hook latency low and eliminating file-lock races across parallel terminals.

### Built-in Plugins

| Plugin | Default | Hooks | What It Does |
|---|---|---|---|
| **`cost_guard`** | Enabled | `PreToolUse`, `PostToolUse`, `PostToolUseFailure`, `statusLine` | Enforces interactive session & daily USD caps via hard stops (`continue: false`), stops 5+ consecutive tool-error retry loops (including `PostToolUseFailure`), emits one-shot budget warnings via `additionalContext`, and renders live `$spent/$cap` + context % with `/compact` nudges. |
| **`read_guard`** | Enabled | `PreToolUse` | Stack-agnostic rule packs (`lockfiles`, `build_artifacts`, `generated_code`, `large_assets`) matched repo-relatively, plus an unbounded >150 KB file guard requiring explicit `limit`. |
| **`read_dedup`** | Enabled | `PreToolUse`, `PostToolUse`, `PreCompact` | Soft-blocks redundant re-reads of unchanged files (`mtime` + 2,000-line truncation-aware range check) *once* within a recent tool window, returning a regex symbol/line outline. Auto-resets on `PreCompact`. |
| **`output_compress`** | Enabled | `PreToolUse` | Rewrites noisy `Bash` commands (`pytest`, `jest`, `vitest`, `playwright`, `cargo test`, `go test`, `tsc`, `eslint`, `biome`, `ruff`, `git diff/log`) via `updatedInput` (without bypassing permission prompts) to `bin/compact-cmd`, saving full raw logs under `~/.cache/claude-code-governor/logs/` (auto-pruned) and logging bytes saved. |
| **`session_checkpoint`** | Enabled | `SessionStart`, `PostToolUse`, `PostToolUseFailure`, `PreCompact` | Maintains a per-branch progress ledger (goal, files edited, last test status, notes) and discovers recent plan files (in `plansDirectory` or `~/.claude/plans`). Emits plain-text compaction guidance on `PreCompact` and restores context via `hookSpecificOutput.additionalContext` on `SessionStart` (after `/clear` or `/compact`). |
| **`fast_check`** | Disabled (opt-in) | `Stop` | Runs fast per-extension linters (`ruff`, `biome`, etc.) in the project `cwd` on files edited during the turn *after* Claude finishes its batch of edits (with a `stop_hook_active` guard to prevent loops). |

### Customizing Without Breaking `cc-gov update`
Put personal overrides in `~/.config/claude-code-governor/config.json` (deep-merged on top of `config/governor.json`) so `cc-gov update` never hits git conflicts.

### Adding Your Own Plugin
1. Create `plugins/<your_plugin>/plugin.py` subclassing `core.plugin_base.GovernorPlugin` as `class Plugin(GovernorPlugin)`.
2. Add `"<your_plugin>": { "enabled": true }` under `"plugins"` in `~/.config/claude-code-governor/config.json`.
3. Verify with `cc-gov plugins`.

---

## Recommended Low-Cost Opus-Planning Workflow

Prompt caches are **per-model**, so toggling back and forth between Plan Mode (Opus) and execution (Sonnet) in the same session repeatedly invalidates the cache (1.25× cache write each switch):

1. Launch with the default `opusplan` profile (`cc-gov launch` — Opus in Plan Mode, Sonnet in execution, Haiku subagents at low effort, `$6` cap).
2. Plan in **one consolidated Plan Mode pass** so Opus writes the plan file.
3. Approve the plan with **`/clear` ("Clear context and auto-accept edits")** so Sonnet executes from the plan file with a tiny fresh cache—`session_checkpoint` automatically restores your branch goal, edited files, and active plan path on `SessionStart`.

---

## One-Command Install (Never Overwrites Workplace Settings)

Because `bedrock.enabled` defaults to `"auto"`, `claude-code-governor` inherits whatever provider, AWS region, and model IDs your machine already has configured—no Bedrock re-configuration required.

### Option A: Zero-Touch Overlay (Recommended for Work Machines)
Clones into `~/src/claude-code-governor`, adds `bin/` to your `PATH`, and leaves `~/.claude/settings.json` **completely untouched**:
```bash
curl -fsSL https://raw.githubusercontent.com/jorden-parker/claude-code-governor/main/install.sh | bash
```
Then reload your shell and launch:
```bash
source ~/.zshrc
cc-gov launch
```
`cc-gov launch` passes an additive `--settings ~/.cache/claude-code-governor/overlay-settings.json` overlay to `claude`, layering the governor's hooks on top of your workplace settings without touching `~/.claude/settings.json`. (If hooks are already installed in `~/.claude/settings.json`, `cc-gov launch` automatically skips the overlay so hooks never fire twice.)

### Option B: Additive Install (So Plain `claude` Uses It Automatically)
Same one-liner, plus merges governor hooks and `opusplan` into `~/.claude/settings.json` while **preserving** any existing workplace keys (creates a timestamped backup first):
```bash
curl -fsSL https://raw.githubusercontent.com/jorden-parker/claude-code-governor/main/install.sh | bash -s -- --apply-profile opusplan
```
*(Or per-repo only into gitignored `.claude/settings.local.json`: `cc-gov install --settings .claude/settings.local.json --apply-profile opusplan`)*

---

## Daily Usage

```bash
# Default (opusplan): Opus in Plan Mode, Sonnet in execution, Haiku subagents, $6 cap
cc-gov launch

# Full Opus (medium effort) + Haiku subagents (low effort), $8 cap
cc-gov launch -P opus-lean

# Heavy debugging/architecture: Opus (high effort) + Sonnet subagents, $15 cap
cc-gov launch -P opus-deep

# Routine work: Sonnet + Haiku subagents, $4 cap
cc-gov launch -P sonnet-lean

# Zero MCP tool-schema overhead
cc-gov launch --no-mcp

# Merge native permissions.deny Read(...) rules for lockfiles/artifacts into a repo
cc-gov init-repo .

# List recent plan files (~/.claude/plans or configured plansDirectory)
cc-gov plans

# Inspect resolved env vars & command
cc-gov launch --dry-run

# Track branch goal / next step (auto-restored after /clear or /compact)
cc-gov checkpoint --goal "Migrate checkout API to v2" --note "Next: update retry tests"
cc-gov checkpoint

# Weekly spend by model, cache hit rate %, and plugin savings
cc-gov report --days 7

# List plugins and subscribed hooks
cc-gov plugins

# Update claude-code-governor from anywhere (pulls latest + refreshes hooks/overlay/completions)
cc-gov update

# Print shell autocompletion script manually (auto-installed by install.sh)
cc-gov completion zsh   # or bash

# Bypass all hooks for one session if needed
CC_GOV_BYPASS=1 cc-gov launch

# Cleanly uninstall hooks (add --remove-profile to also remove model/env defaults)
cc-gov uninstall
cc-gov uninstall --remove-profile
```
