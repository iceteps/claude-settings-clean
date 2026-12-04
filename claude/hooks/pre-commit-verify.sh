#!/usr/bin/env bash
# Global pre-commit gate — runs a project's OWN verification bar before any
# `git commit`, in every repo, without each repo having to remember to wire it.
#
# WHY THIS IS A HOOK AND NOT A HABIT. An npm script is something you run at the
# right moment; a hook runs at the ONLY moment that counts. The failure it exists
# to stop is specific and common: you run the checks, make one more small edit,
# and commit on the strength of a result that is no longer current.
#
# QUIET WHERE THERE IS NO BAR. Most repos have no verification chain, and this must
# stay out of the way there: it allows the commit unless it finds a bar to run and
# that bar fails (a source repo with no verify script gets a short note). A failed
# `npm run verify` blocks; a project gate blocks with exit 2, any other exit of it is
# only reported. When the command parser cannot run, nothing can say which repo a
# commit would land in, so any command naming git and then commit is blocked until
# the parser runs again (until 2026-12-03 only the literal `git commit` was gated
# there, and `git -C dir commit` passed unread).
# Order of preference — the project always wins:
#   1. scripts/hooks/pre-commit-gate.sh   (the project's own gate)
#   2. `npm run verify`                   (if package.json defines it)
#   3. nothing                            (silent pass)
#
# Disable: remove the PreToolUse entry from ~/.claude/settings.json.
set -uo pipefail

# Never inside a comply test session (rule-loop). Hooks run outside the OS
# sandbox, so running the test repo's own scripts here would execute code the
# test model wrote, unconfined. COMPLY_SANDBOX is set only by comply.py, in the
# claude process env, which the sandboxed model cannot change.
[ -n "${COMPLY_SANDBOX:-}" ] && exit 0

payload=$(cat)

# Where the command runs `git commit`: one directory per commit, none when it
# runs none (an --amend excepted: a message fix on an already-verified tree).
# A parser decides, never a text match: matching the raw JSON stopped at the
# first escaped quote and let a commit through unverified (2026-12-01); see
# commit_target.py for both failures.
# Kept in step with gate-scripts/scripts/pre-commit-gate.sh and MYAPP's scripts/hooks/pre-commit-gate.sh.
# codex-hooks (agent-tools) moves this $HOME/.claude/hooks/ path in Codex's copy: coupled, see its FILEMAP.md.
err=$(mktemp 2>/dev/null) || err=""
if ! targets=$(printf '%s' "$payload" | python3 -I "$HOME/.claude/hooks/commit_target.py" 2>"${err:-/dev/null}"); then
  # The parser could not run or failed on this command, so where a commit lands is unknown: block,
  # never let one through unread. Its own last error line says which (a crash on one command
  # passes --self-test, so the self-test alone pointed nowhere: R1 review, 2026-12-03).
  reason=$([ -n "$err" ] && tail -n 1 "$err")
  [ -n "$err" ] && rm -f "$err"
  case "$payload" in
    *git*commit*)
      echo "COMMIT BLOCKED: ~/.claude/hooks/commit_target.py could not run or failed on this command, so" >&2
      echo "the repo this commit would land in is unknown. Parser: ${reason:-no message}" >&2
      echo "Its own check: python3 -I ~/.claude/hooks/commit_target.py --self-test" >&2
      exit 2 ;;
    *) exit 0 ;;
  esac
fi
[ -n "$err" ] && rm -f "$err"
[ -n "$targets" ] || exit 0

project=$(cd "${CLAUDE_PROJECT_DIR:-/nonexistent}" 2>/dev/null && pwd -P) || project=""

# Runs the bar of the repo holding $1. Returns 0 to allow, 2 to block.
gate() {
  local root out status
  root=$(cd "$1" 2>/dev/null && git rev-parse --show-toplevel 2>/dev/null) || return 0
  cd "$root" || return 0

  # The project's own gate takes precedence — it knows its bar better than this does.
  if [ -x scripts/hooks/pre-commit-gate.sh ]; then
    # This session's project may wire that gate into its own settings; it then
    # runs on this same call, and running it here too doubled the bar's time.
    if [ "$root" = "$project" ] && grep -qs 'scripts/hooks/pre-commit-gate.sh' .claude/settings.json; then
      return 0
    fi
    # The gate reads its repo from CLAUDE_PROJECT_DIR: name the repo committed to,
    # not the session's project, or it judges (or skips) the wrong one.
    printf '%s' "$payload" | CLAUDE_PROJECT_DIR="$root" ./scripts/hooks/pre-commit-gate.sh
    status=$?
    # Codex blocks on exit 2 only with a reason on stderr, and a gate may block without one.
    [ "$status" -eq 2 ] && echo "COMMIT BLOCKED by $(basename "$root")'s scripts/hooks/pre-commit-gate.sh (exit 2)." >&2
    return $status
  fi

  [ -f package.json ] || return 0

  # NO BAR AT ALL — notice it, do not block it.
  #
  # bootstrap.sh stays a deliberate act because it WRITES INTO the repo, and a repo
  # you cloned but do not own must never silently grow your tooling. But a source
  # project with no verification chain should not be able to take a commit in
  # SILENCE either — that silence is how a project goes a year without one.
  #
  # One line, non-blocking. Opt out permanently with: touch .claude/no-gates
  if ! grep -q '"verify"[[:space:]]*:' package.json; then
    if [ ! -f .claude/no-gates ] && { [ -d src ] || [ -d lib ] || [ -d app ]; }; then
      echo "note: $(basename "$root") has no \`npm run verify\` chain." >&2
      echo "      Check it without touching the repo:  gates" >&2
      echo "      Install the chain into it (own repos): bootstrap.sh in the gate-scripts skill" >&2
      echo "      Silence for this repo:                 touch .claude/no-gates" >&2
    fi
    return 0
  fi

  out=$(npm run --silent verify 2>&1)
  status=$?
  [ $status -eq 0 ] && return 0

  {
    echo "COMMIT BLOCKED — \`npm run verify\` failed in $(basename "$root")."
    echo
    printf '%s\n' "$out" | tail -40
    echo
    echo "Fix the findings, or commit with --amend if this is only a message change"
    echo "on an already-verified tree. Do not bypass by disabling the hook."
  } >&2
  return 2
}

verdict=0 seen=
while IFS= read -r directory; do
  root=$(cd "$directory" 2>/dev/null && git rev-parse --show-toplevel 2>/dev/null) || continue
  case "$seen" in *"|$root|"*) continue ;; esac  # one bar per repo, however many commits it takes
  seen="$seen|$root|"
  ( gate "$root" ) </dev/null  # a bar that reads stdin must not eat the remaining targets
  case $? in 0) ;; 2) verdict=2 ;; *) [ "$verdict" -eq 2 ] || verdict=1 ;; esac
done <<< "$targets"
exit $verdict
