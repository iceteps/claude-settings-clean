#!/usr/bin/env bash
# install.sh — install this Claude Code / Codex configuration.
#
#   ./install.sh                         show what would change (dry run)
#   ./install.sh --apply                 copy claude/ -> ~/.claude, codex/ -> ~/.codex
#   ./install.sh --apply --with-rules    also install the rule files
#
# The rule files (claude/CLAUDE.md, codex/AGENTS.md) are one person's working
# rules and load into every session, so they are installed only on request.
# Existing files that differ are kept as <file>.pre-install-<date>. Nothing
# in the target is deleted.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"

apply=0 rules=0
for arg in "$@"; do
  case "$arg" in
    --apply) apply=1 ;;
    --with-rules) rules=1 ;;
    *) echo "usage: ./install.sh [--apply] [--with-rules]" >&2; exit 2 ;;
  esac
done

stamp=$(date +%Y%m%d-%H%M%S)
flags=(-rlpt --itemize-changes --backup --suffix=".pre-install-$stamp")
[ "$apply" = 1 ] || flags+=(--dry-run)
[ "$rules" = 1 ] || flags+=(--exclude=/CLAUDE.md --exclude=/AGENTS.md)

mkdir -p "$HOME/.claude" "$HOME/.codex"
rsync "${flags[@]}" claude/ "$HOME/.claude/"
rsync "${flags[@]}" codex/ "$HOME/.codex/"

[ "$rules" = 1 ] || echo "rule files skipped; read claude/CLAUDE.md, then add --with-rules"
[ "$apply" = 1 ] && echo "installed; restart Claude Code" ||
  echo "dry run only; re-run with --apply"
