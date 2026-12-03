#!/usr/bin/env bash
# ── THE COMMIT GUARDRAIL ────────────────────────────────────────────────────
# PreToolUse(Bash). Reads the tool call on stdin; if it is a `git commit`, runs
# the full verify chain and BLOCKS the commit when it fails. Anything else is
# waved straight through, so the hook costs nothing on ordinary commands.
#
# WHY THIS EXISTS (owner, 2026-08-30): the project had skills and gate scripts
# but no hook anywhere, so every check ran only because someone remembered to
# run it — and the gates' perimeter had never grown past src/, which is how the
# web app shipped ungated. A skill says what to check. This says it is not
# optional.
#
# Exit 0 = allow. Exit 2 = block, and stderr goes back to the agent as the reason.
set -uo pipefail

payload="$(cat)"
# Only guard real commits of THIS repo (an --amend excepted: the message-fix
# case on an already-verified tree). commit_target.py (copied beside this file
# by bootstrap.sh, byte-identical to ~/.claude/hooks/commit_target.py) parses the
# command: a text match ran the whole chain on every command that only MENTIONED
# git commit, and let one through behind a quote (MYAPP, 2026-12-01).
# Kept in step with ~/.claude/hooks/pre-commit-verify.sh and each repo's copy (MYAPP's scripts/hooks/).
err="$(mktemp 2>/dev/null)" || err=""
if ! targets="$(printf '%s' "$payload" | python3 -I "$(dirname "$0")/commit_target.py" 2>"${err:-/dev/null}")"; then
  # The parser could not run or failed on this command, so where a commit lands is unknown: block, never
  # let one through unread (the old text-match fallback passed `git -C /x commit`, 2026-12-03).
  reason="$([ -n "$err" ] && tail -n 1 "$err")"
  [ -n "$err" ] && rm -f "$err"
  case "$payload" in
    *git*commit*)
      echo "COMMIT BLOCKED: commit_target.py could not run or failed on this command, so the repo" >&2
      echo "this commit would land in is unknown. Parser: ${reason:-no message}" >&2
      echo "Its own check: python3 -I $(dirname "$0")/commit_target.py --self-test" >&2
      exit 2 ;;
    *) exit 0 ;;
  esac
fi
[ -n "$err" ] && rm -f "$err"
project="$(cd "${CLAUDE_PROJECT_DIR:-.}" 2>/dev/null && git rev-parse --show-toplevel 2>/dev/null)" || exit 0
ours=0
while IFS= read -r dir; do
  [ -n "$dir" ] || continue
  root="$(cd "$dir" 2>/dev/null && git rev-parse --show-toplevel 2>/dev/null)" || continue
  [ "$root" = "$project" ] && ours=1
done <<< "$targets"
[ "$ours" -eq 1 ] || exit 0

cd "$project" || exit 0
log="$(mktemp)"; trap 'rm -f "$log"' EXIT

fail=0
run() { # run <label> <cmd...>
  local label="$1"; shift
  if ! "$@" >>"$log" 2>&1; then
    echo "  ✗ $label" >&2
    fail=1
  fi
}

run "tsc"                  npx tsc --noEmit
run "eslint src/"          npx eslint src/ --max-warnings 0
run "i18n src/"            node scripts/i18n-check.mjs
run "hardcode src/"        node scripts/hardcode-check.mjs
run "rtl src/"             node scripts/rtl-check.mjs
# BOTH surfaces. web/ is a user-facing surface and is held to the same bar.
if [ -d web/src ]; then
  run "hardcode web/src"   node scripts/hardcode-check.mjs web/src
  run "rtl web/src"        node scripts/rtl-check.mjs web/src
fi
[ -f scripts/design-check.mjs ] && run "design tokens" node scripts/design-check.mjs
[ -f scripts/font-check.mjs ]   && run "font pairing"  node scripts/font-check.mjs
[ -d web ] && run "typecheck web" sh -c "cd web && npx tsc --noEmit"
[ -f scripts/net-errors-check.mjs ] && run "net error shapes" node scripts/net-errors-check.mjs
[ -f scripts/filemap-check.mjs ]    && run "filemap cited paths" node scripts/filemap-check.mjs

if [ "$fail" -ne 0 ]; then
  {
    echo ""
    echo "COMMIT BLOCKED — the verify chain failed. Details:"
    echo ""
    tail -60 "$log"
    echo ""
    echo "Fix the findings, or add a written suppression where one is genuinely"
    echo "sanctioned. Do not bypass this hook."
  } >&2
  exit 2
fi
exit 0
