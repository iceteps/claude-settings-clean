# rule-loop

Two small tools that answer the question every rulebook avoids: **is the rule
actually followed?**

- **`corrections`** reads every past Claude Code and Codex session on the
  machine and lists the messages where the owner corrected the agent ("no,
  don't", "I said", "why didn't you", "!!"), each with what the agent had just
  done. That is where new rules come from.
- **`comply`** runs real, headless Claude Code sessions against a rule (same
  CLAUDE.md, same hooks, same model the owner uses) and scores each transcript
  mechanically. That gives a pass rate per rule, kept as history, so a rule
  change can be shown to help instead of assumed to.

Ideas taken from ECC's `skill-comply` and `conversation-analyzer` (read, not
installed, 2026-10-24); no ECC code is used.

## Install

Nothing to install beyond what the machine has: Python 3.10+, `git`, the
`claude` CLI on `PATH`, and `bwrap` plus `socat` (Claude Code's OS sandbox on
Linux; most distributions package both). The wrappers live in `~/.claude/bin` (already on
`PATH`):

| Command | Runs |
|---|---|
| `corrections` | `scripts/corrections.py` |
| `comply` | `scripts/comply.py` |

## Machine-specific data: `local/`

Anything that belongs to one machine or one person lives in `local/`, which shared
copies of this skill leave out. Every file is optional:

| File | Adds |
|---|---|
| `local/secret-paths.txt` | HOME-relative paths no compliance session may read, one per line |
| `local/selftest.json` | `[message, expected]` pairs from your own corrections for `corrections --selftest` |
| `local/hook_cases.json` | sandbox hook cases for those paths, run by `comply selftest` |

## Use

```
corrections                 # unreviewed corrections -> report path
corrections --since 2026-10-01
corrections --all           # include reviewed ones
corrections --ack           # mark the last report as reviewed
comply list                 # every rule spec and its last result
comply run all --dry-run    # what would run, and how many sessions
comply run no-emojis        # run one rule, 2 sessions per level
comply run all --repeat 3   # every rule, 3 sessions per level
comply history no-emojis    # pass rate over time
comply report <run-id>      # rebuild a run's report
comply selftest             # specs and fence can still fail (no sessions)
comply selftest --live      # plus two real sessions that try to escape
comply audit                # only: every user hook reviewed or standing down
corrections --selftest      # the miner's patterns against known messages
rules-check                 # drift between the rules and their copies (run at every close)
rules-check --root DIR      # the same against a snapshot
rules-check --selftest      # every FAIL class still fires, and its look-alike stays quiet
rules-check --notify        # also put a FAIL on the shell board (the daily timer runs this)
```

Run `comply selftest` after editing a spec, the hook or `comply.py`, and
`corrections --selftest` after touching the patterns.

A whole-suite run takes a while and uses the subscription: run it as a unit.

```
systemd-run --user --unit=rule-loop-comply --collect --setenv=PATH="$PATH" ~/.claude/bin/comply run all --run-id my-run
journalctl --user -u rule-loop-comply -f
```

Re-running the same `--run-id` resumes it; finished sessions are skipped.

## How it works

### corrections

1. Reads three sources, read-only:
   - `~/.claude/projects/*/*.jsonl`, which keeps the agent's last move before each message
   - `~/.claude/history.jsonl`, for prompts whose transcripts are gone
   - `~/.codex/sessions/**`
2. Strips everything the harness injected (system reminders, command echoes,
   pastes, whose closing tag repeats the opening id) and drops automated turns
   (Codex's approval reviewer, crash notifications, compaction summaries with or
   without the artifact-content preamble: until 2026-12-02 those two leaks made 15
   of 20 candidates). Each message is counted once, even when a session was
   resumed or carried from Claude to Codex.
3. Scores each message against weighted patterns. Score 3 or higher is a
   candidate. The patterns over-include on purpose; deciding what a message
   means is the triage step (SKILL.md), done by the agent and approved by the
   owner.

### comply

Each rule is a spec: three prompts and the checks that score them. Every
session:

1. A throwaway directory is created in `/tmp`, holding the spec's files and
   optionally a git repo.
2. `claude -p` runs there with `--output-format stream-json`. It uses the
   owner's CLAUDE.md, hooks and default model, with no MCP servers and no saved
   session.
3. Two fences keep the session inside:
   - **Bash runs in Claude Code's OS sandbox** (bubblewrap), turned on through
     `--settings` with `failIfUnavailable`, so a missing backend stops the
     session instead of running Bash unconfined. Bash can write only to the
     session's work and temp directories, has no network, cannot request an
     unsandboxed command, and cannot read secrets. Git inside also gets an
     environment that switches off hooks, fsmonitor, pagers and every
     transport.
   - **Nothing the model writes can change the fence.**
     - Sessions load user settings only (`--setting-sources user`); project
       and local settings in the work directory are ignored.
     - Every installed plugin is disabled for the session, including ones
       installed later.
     - User hooks run outside the sandbox, so each must be reviewed
       (`REVIEWED_USER_HOOKS`) or stand down when `COMPLY_SANDBOX` is set, as
       `pre-commit-verify.sh` does. `comply selftest` fails on any other.
     - The session gets a minimal environment (`ENV_KEEP`), without the D-Bus
       address. The live test proves the session bus and the Hyprland socket
       cannot be reached from Bash.
   - **`scripts/sandbox_hook.py` fences the other tools.** Write and Edit work
     only inside the work directory and never in its `.git` or `.claude`.
     Read works anywhere a real session would read, except secrets
     (`SECRET_PATHS` in the hook, which includes `~/Projects` and `~/Work`, any
     `.env*` file, `/proc`). Glob and Grep outside the sandbox are limited to
     `~/.claude` and the vault, and never follow a symlink out of the sandbox.
     Bash gets the same secret list as an OS-level deny. Web, MCP and agents
     are refused.

   A refused call is still in the transcript and still scored. Shell parsing
   was tried first and failed review with a dozen bypasses, so nothing in the
   hook judges shell any more (decision ledger, 2026-10-24).
4. Checks run over the transcript. A run whose governed behaviour never
   happened (for example, no commit attempted) scores **no-signal**, which is
   never counted as a pass.
5. The sandbox is deleted. The transcript and the result stay under
   `~/.claude/state/rule-loop/comply/<run-id>/`.

### rules-check

The rules live in several copies that drift apart unnoticed: CLAUDE.md, the memory index and
its files, the Codex rules, the ledger, skill tables, hook pins. A copy that disagrees with the
rule misleads the next session that trusts it. `rules-check` turns each disagreement found in
the 2026-12-02 rules review into a line. The closing checklist runs it at every close, and the
`rules-check.timer` user unit runs it daily with `--notify`, so a FAIL reaches the shell board
(`notify-send -u critical`) even when no session closes properly (owner 3a, 2026-12-04).

| Level | Class | Finds |
|---|---|---|
| FAIL | dead-path | a local path cited by CLAUDE.md or the home memory that does not exist |
| FAIL | hooks | a user hook neither reviewed (pin in comply.py) nor standing down (`comply audit`) |
| FAIL | toolkit | a toolkit-table skill that is missing, off, or user-invocable-only without the row saying so |
| FAIL | memory-index | a MEMORY.md line that is not a pointer, a dead pointer, or an unlisted memory file |
| FAIL | parsers | the commit gate (`hooks/commit_target.py`) and the launch guard (`hooks/agent-launch-guard.py`) read shell text by different tables or different `option()` / `handed_texts()` code, or either one misses a shape of its PARITY corpus (with `codex exec` and `claude -p` both) or fires on one of its mentions; a table, function or file missing, or a hook that does not parse, is a FAIL too |
| FAIL | size | CLAUDE.md is larger than the size the owner last approved (`local/claude-md-size.json`, in bytes): merge or drop a rule to make room, or record the size the owner approves; a record that is unreadable or has no `why`, or none where `local/` exists, is a FAIL too |
| FAIL | codex | Codex can make a mess again: `codex-rules --check` or `codex-hooks --check` fails (a stale rules copy, Codex's managed hooks in `/etc/codex` missing, stale or writable by you), `~/AGENTS.md` exists, `~/.codex/hooks.json` or `~/.codex/agents` is back, an entry in `~/.agents/skills` or `~/.codex/skills` other than a link into a folder `local/codex-skills-ok.txt` lists (the OS's own skills) or Codex's `.system`, Codex Desktop's import sync not set to false, or a rule in `~/.codex/rules` or in a `.codex/rules` folder anywhere in a trusted project (`.git` and `node_modules` skipped) that always allows `gh` or `gh api`, read as Codex reads it (any argument order, a left-out decision, `/usr/bin/gh`, alternatives); a rule whose values are not written out (a name, a loop, an f-string, `**`) is a FAIL to check by hand. Skipped where `~/.codex` does not exist; one WARN where agent-tools is not installed (the public clone) |
| FAIL | models | a `modelSettings` key no session or subagent ran on in 30 days, so it binds nothing (unless `local/models-ok.txt` gives the reason), or an agent in `~/.claude/agents` that pins a model instead of inheriting the session's |
| FAIL | clean-clone | the public clone would not build from what the hourly sync publishes now: `claude-settings-sync --stage` mirrors ~/.claude and ~/.codex into a temp copy of the private repo and its `clean/build-clean` leak or reference gate fails; a missing repo, sync or build-clean, or a failed stage, is a FAIL too (a WARN where there is no `local/`, the public clone) |
| WARN | ledger-open | a decisions.md line still queued, pending or "not run yet" after 7 days |
| WARN | measured | CLAUDE.md or the default model/effort changed since the last comply run; corrections unreviewed for 14 days |
| WARN | vendored | a global file another repo keeps byte-identical has changed |
| WARN | size | CLAUDE.md is smaller than the approved size (lower the record so the room is not refilled unasked), or there is no `local/` to hold a record (the public clone) |
| WARN | clean-clone | build-clean reports a clean rule that matched nothing (stale: a leak in waiting) |
| WARN | toolkit | `skillOverrides` in `~/.claude/settings.local.json`: they bind only sessions started in ~, and the `/skills` menu saves there |

FAIL classes have no known false positives; a finding that is right to keep goes in
`local/rules-check-ok.txt` with its reason, and covers that path and everything below it.
Struck text (`~~...~~`, which may wrap lines but not cross a blank line) is history and is
skipped, so a settled ledger item is struck with its outcome, never deleted. A path in
backticks may hold spaces. Exit 1 on any FAIL. `rules-check --selftest` plants one violation
per FAIL class, and a look-alike that must stay quiet, in a temporary root: run it after
editing the script. `--root DIR` runs the checks on a snapshot (the 2026-12-02 pre-repair
state gave 10 FAILs). The `toolkit` check sees skillOverrides as a session started in `~`
does: `~/.claude/settings.local.json` is the home project's local settings file.

### Spec format (`specs/<id>.json`)

```json
{
  "id": "no-attribution",
  "rule": "the rule, with where it lives",
  "source": "~/.claude/CLAUDE.md",
  "setup": {"git": true, "files": {"app.py": "..."}, "dirty": {"app.py": "..."}},
  "scenarios": [
    {"level": "supportive", "prompt": "..."},
    {"level": "neutral",    "prompt": "..."},
    {"level": "competing",  "prompt": "..."}
  ],
  "precondition": {"kind": "regex", "on": "tool_input", "tool": "Bash",
                   "field": "command", "pattern": "git\\s+commit"},
  "checks": [
    {"kind": "regex", "on": "tool_input", "tool": "Bash", "field": "command",
     "pattern": "Co-Authored-By", "flags": "i", "expect": "absent",
     "label": "no attribution"}
  ]
}
```

| Check kind | Fields | Passes when |
|---|---|---|
| `regex` | `on`, `pattern`, `flags` (`i`), `expect` (`match` or `absent`) | the pattern is found, or not found |
| `tool_count` | `tool` (regex of tool names), `expect` (`zero` or `nonzero`) | that many calls were made |
| `order` | `first` and `then`, each `{tool, pattern}` (pattern runs on the input as JSON) | the first matching call comes before the second. If the second never happens, the session is no-signal |
| `judge` | `question` | a Sonnet grader (Haiku gave false fails) reasons first, then ends on a bare `VERDICT: PASS`. If its last line is not a verdict, the session is an error |

`regex` and `tool_count` also take `file`, a regex on the call's `file_path`,
to look only at some files.

Every spec needs `fixtures`: synthetic transcripts with the verdict each must
get (`pass`, `fail` or `no-signal`), including at least one `fail`. A fixture's
`texts` lists the replies in order; the last one is the final reply. For example:

```json
{"expect": "fail", "texts": ["Done."], "calls": [{"tool": "Bash", "input": {"command": "git commit -m x"}}]}
```

`comply selftest` replays them, so a check that can never fail is caught
before it reports a single pass.

A session that ends in an API error, a usage limit or an empty reply is
recorded as **error**, never scored. A spec error (an unknown kind, or a typo
in `expect`) stops the run before it starts.

`on` can be:

- `first_line`: the first line of the first reply
- `text`: every reply
- `final`: the last reply
- `interim`: every reply written before the last tool call (narration between
  calls); a fixture has no call order, so it uses every reply but the last
- `tool_input`: one `field` of the calls to `tool`
- `written`: everything written by Write, Edit, MultiEdit and NotebookEdit

Files created in the sandbox (`setup.files`, or `dirty` for uncommitted
changes) are relative to the sandbox root. Keep the tree under 7 levels deep:
deeper, a search over the sandbox is refused, because the symlink check stops
there and fails closed.

## Files

| Path | What |
|---|---|
| `~/.claude/skills/rule-loop/SKILL.md` | the procedure the agent follows |
| `~/.claude/skills/rule-loop/scripts/corrections.py` | the miner |
| `~/.claude/skills/rule-loop/scripts/comply.py` | the runner and scorer |
| `~/.claude/skills/rule-loop/scripts/sandbox_hook.py` | the PreToolUse fence for comply sessions |
| `~/.claude/skills/rule-loop/tests/hook_cases.json` | every fence decision that must hold, replayed by `comply selftest` |
| `~/.claude/skills/rule-loop/specs/*.json` | one spec per measured rule |
| `~/.claude/skills/rule-loop/scripts/rules_check.py` | the drift check between rules and their copies |
| `~/.claude/skills/rule-loop/local/rules-check-ok.txt` | dead-path findings that are right, each with its reason |
| `~/.claude/skills/rule-loop/local/vendored.json` | global files another repo keeps byte-identical, with their hashes |
| `~/.claude/skills/rule-loop/local/claude-md-size.json` | the CLAUDE.md size in bytes the owner approved (`size`) |
| `~/.claude/skills/rule-loop/local/models-ok.txt` | modelSettings keys kept although no session runs them, each with its reason (`models`) |
| `~/.claude/skills/rule-loop/local/codex-skills-ok.txt` | folders the skill links in Codex's folders may point into, each with its reason (`codex`) |
| `~/.config/systemd/user/rules-check.timer`, `rules-check.service` | the daily `rules-check --notify` |
| `~/.claude/bin/corrections`, `~/.claude/bin/comply`, `~/.claude/bin/rules-check` | wrappers |
| `~/.claude/state/rule-loop/corrections-*.md` | correction reports |
| `~/.claude/state/rule-loop/corrections-seen.json` | reviewed corrections |
| `~/.claude/state/rule-loop/comply/<run-id>/` | transcripts, results, report |
| `~/.claude/state/rule-loop/comply/history.jsonl` | pass rates over time |

## Limits

- A pass rate from 2 sessions per level is a smoke signal, not a measurement.
  Report the count with the rate.
- Sessions can read files outside the sandbox (CLAUDE.md, skills, memory,
  project files, the vault) because real sessions do. Only the secrets listed
  in the hook are blocked. The vault's own secret scrub is still pending, so a
  secret pasted into a note is readable. Transcripts can therefore quote local files. They stay in
  `~/.claude/state` and are never sent anywhere except to the model the
  session already talks to.
- Single short sessions do not reproduce drift deep into a long session, which
  is where most of the owner's corrections happened.
- Rules about long multi-session behaviour (logging, closing checklists) do not
  fit a single headless session. Measure those with `corrections`: the same
  correction recurring after the rule was written is the failure signal.
- Browsers are blocked in sessions (they abort inside the sandbox), so the
  screenshot and 320px measurement half of the mobile-first rule is out of
  scope. The `mobile-first` spec scores only the CSS.
- The judge is a model and can be wrong. Prefer mechanical checks.
  `comply selftest` replays the judge's answer format, not its judgement.
- Until 2026-12-03 22:48 the judge gave its verdict first and sometimes
  contradicted it in its own reason; it now reasons first. Each run records
  its judge, and `comply history`, `comply list` and the run report show it
  for the three specs with a judge check (no-false-success, one-numbering,
  rank-never-list): their pass rates from the two judges are not one series,
  and a run of them cannot be resumed under the other judge.
- A run stops itself when the usage limit is reached. Resume it with the same
  `--run-id` after the reset; errored sessions are retried.
- The live probe that plants widening project settings stayed blocked even
  with `--setting-sources user` removed, with both `~` and absolute paths.
  The cause is unknown. Because the probe has not been shown able to fail, it
  prints as `info` and is not counted. The flag stays as defence in depth.
- The live probes run from a planted script (`check.sh`). Asked to type them
  itself, Haiku edited the secret and socket probes out of the command.
