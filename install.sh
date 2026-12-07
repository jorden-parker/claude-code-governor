#!/usr/bin/env bash
set -euo pipefail

REPO_URL="${CC_GOV_REPO_URL:-https://github.com/jorden-parker/claude-code-governor.git}"
INSTALL_DIR="${CC_GOV_DIR:-$HOME/src/claude-code-governor}"
APPLY_PROFILE=""
INSTALL_HOOKS=0
NO_STATUSLINE=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --apply-profile)
      if [[ $# -lt 2 || "$2" == --* ]]; then
        APPLY_PROFILE="opusplan"
        INSTALL_HOOKS=1
        shift
      else
        APPLY_PROFILE="$2"
        INSTALL_HOOKS=1
        shift 2
      fi
      ;;
    --install-hooks)
      INSTALL_HOOKS=1
      shift
      ;;
    --no-statusline)
      NO_STATUSLINE=1
      shift
      ;;
    --dir)
      if [[ $# -lt 2 ]]; then
        echo "Error: --dir requires a path argument" >&2
        exit 1
      fi
      INSTALL_DIR="$2"
      shift 2
      ;;
    -h|--help)
      cat <<'EOF'
Usage: install.sh [options]

Default (zero-touch):
  Clones/updates claude-code-governor into ~/src/claude-code-governor, adds bin/
  to your shell PATH, and leaves ~/.claude/settings.json completely untouched.
  Launch sessions with: cc-gov launch -P opusplan

Options:
  --install-hooks          Also merge governor hooks & plansDirectory into ~/.claude/settings.json
                           (non-destructive; never overwrites existing workplace keys)
  --apply-profile <name>   Same as --install-hooks, plus sets model/subagent/effort defaults
                           from the profile (e.g. opusplan) so plain `claude` uses them
  --no-statusline          Skip adding statusLine when using --install-hooks
  --dir <path>             Custom install directory (default: ~/src/claude-code-governor)
EOF
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 1
      ;;
  esac
done

echo "==> Installing claude-code-governor into $INSTALL_DIR"
mkdir -p "$(dirname "$INSTALL_DIR")"

if [[ -d "$INSTALL_DIR/.git" ]]; then
  echo "==> Updating existing repository..."
  git -C "$INSTALL_DIR" pull --ff-only
else
  git clone "$REPO_URL" "$INSTALL_DIR"
fi

chmod +x "$INSTALL_DIR"/bin/*

# Add bin/ to shell PATH idempotently
SHELL_NAME="$(basename "${SHELL:-zsh}")"
if [[ "$SHELL_NAME" == "zsh" ]]; then
  RC_FILE="$HOME/.zshrc"
elif [[ "$SHELL_NAME" == "bash" ]]; then
  RC_FILE="$HOME/.bashrc"
else
  RC_FILE="$HOME/.profile"
fi

PATH_LINE="export PATH=\"$INSTALL_DIR/bin:\$PATH\""
MARKER="# claude-code-governor"

touch "$RC_FILE"
if ! grep -Fq "$INSTALL_DIR/bin" "$RC_FILE"; then
  {
    echo ""
    echo "$MARKER"
    echo "$PATH_LINE"
  } >> "$RC_FILE"
  echo "==> Added $INSTALL_DIR/bin to $RC_FILE"
else
  echo "==> PATH entry already present in $RC_FILE"
fi

# Generate & wire shell autocompletions (automatically refreshed on `cc-gov update`)
COMP_DIR="${CC_GOV_CACHE_DIR:-$HOME/.cache/claude-code-governor}/completions"
mkdir -p "$COMP_DIR"
"$INSTALL_DIR/bin/cc-gov" completion zsh > "$COMP_DIR/cc-gov.zsh"
"$INSTALL_DIR/bin/cc-gov" completion bash > "$COMP_DIR/cc-gov.bash"

if [[ "$SHELL_NAME" == "zsh" ]]; then
  COMP_FILE="$COMP_DIR/cc-gov.zsh"
  COMP_LINE="[[ -f \"$COMP_FILE\" ]] && source \"$COMP_FILE\""
elif [[ "$SHELL_NAME" == "bash" ]]; then
  COMP_FILE="$COMP_DIR/cc-gov.bash"
  COMP_LINE="[[ -f \"$COMP_FILE\" ]] && source \"$COMP_FILE\""
else
  COMP_FILE=""
  COMP_LINE=""
fi

if [[ -n "$COMP_LINE" ]] && ! grep -Fq "cc-gov.${SHELL_NAME}" "$RC_FILE"; then
  {
    echo "$COMP_LINE"
  } >> "$RC_FILE"
  echo "==> Installed $SHELL_NAME autocompletion into $RC_FILE"
fi

if [[ "$INSTALL_HOOKS" -eq 1 ]]; then
  ARGS=(install)
  if [[ -n "$APPLY_PROFILE" ]]; then
    ARGS+=(--apply-profile "$APPLY_PROFILE")
  fi
  if [[ "$NO_STATUSLINE" -eq 1 ]]; then
    ARGS+=(--no-statusline)
  fi
  echo "==> Running additive settings install (existing workplace keys are preserved)..."
  "$INSTALL_DIR/bin/cc-gov" "${ARGS[@]}"
else
  echo "==> Zero-touch mode: ~/.claude/settings.json was NOT modified."
fi

echo "==> Verifying installation..."
"$INSTALL_DIR/bin/cc-gov" plugins >/dev/null

echo ""
echo "Done! Next steps:"
echo "  1. Reload your shell:  source $RC_FILE"
if [[ "$INSTALL_HOOKS" -eq 1 ]]; then
  echo "  2. Run Claude Code as usual (claude) or with overrides (cc-gov launch -P opusplan)"
else
  echo "  2. Launch with additive overlay:  cc-gov launch -P opusplan"
fi
echo "  3. Check savings anytime:         cc-gov report"
