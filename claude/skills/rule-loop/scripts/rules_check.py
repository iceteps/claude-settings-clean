#!/usr/bin/env -S python3 -I
"""rules-check -- find drift between the rules and their copies, mechanically.

Every class here was found by hand in the 2026-12-02 rules review, after the owner reported
drift; the closing checklist runs this at every close so the next one shows up as a line,
not a feeling. FAIL classes are calibrated to zero false positives; WARN classes are advisory.

  FAIL dead-path     a local path cited by CLAUDE.md or the home memory does not exist
  FAIL hooks         a user hook is neither reviewed nor standing down (`comply audit`)
  FAIL toolkit       a skill the CLAUDE.md toolkit table says to load is missing, off, or
                     user-invocable-only without the row saying so
  FAIL memory-index  a MEMORY.md line that is not a pointer, a pointer to a missing file,
                     or a memory file the index does not list
  FAIL parsers       the commit gate (hooks/commit_target.py) and the launch guard
                     (hooks/agent-launch-guard.py) read shell text by different tables or by
                     different option()/handed_texts() code, or either one misses a shape of
                     PARITY or fires on one of PARITY_MENTIONS, so a form lets a commit or an
                     agent through (2026-12-03); a table, function or file missing, or a hook
                     that does not parse, is a FAIL too
  FAIL size          CLAUDE.md is larger than the size the owner last approved: a rule went
                     in without anything merged or dropped to make room (2026-12-03); a record
                     that is unreadable or has no why, or none where local/ exists, is a FAIL too
  FAIL codex         Codex can make a mess again (2026-12-04, owner 3a and 5a): its rules copy or
                     its managed hooks are stale (codex-rules / codex-hooks --check), ~/AGENTS.md
                     exists, a hook file is back in ~/.codex, a skill or agent copy is back where
                     Codex reads it, Codex Desktop's import sync is not off, or a Codex rule
                     always allows `gh` or `gh api`
  FAIL models        a modelSettings key no session ran on in 30 days, so its setting binds
                     nothing (2026-12-02, cause 6), unless models-ok.txt gives the reason; or an
                     agent file pins a model instead of inheriting the session's (cause 3b)
  WARN ledger-open   a decisions.md line still queued / pending / "not run yet" after 7 days
                     (strike the word through with the outcome once it is settled)
  WARN measured      the rules or the default model/effort changed since the last comply run,
                     or corrections went unreviewed for 14 days
  WARN vendored      a global file another repo keeps byte-identical has changed
  WARN toolkit       skillOverrides in ~/.claude/settings.local.json, which bind only sessions
                     started in ~ (the /skills menu saves there; 2026-12-03)
  WARN size          CLAUDE.md is smaller than the approved size (lower the record, or the
                     room gets refilled unasked), or there is no local/ to hold a record

Struck text (~~...~~, which may wrap lines but not cross a blank one) is history: skipped.
Machine-specific data lives in ../local/ (never shared in the public clone):
  rules-check-ok.txt  dead-path findings that are right (a path on another host, a file that
                      must NOT exist): a path, a tab, the reason; it covers that path and below
  vendored.json       global files another repo keeps byte-identical: {path: {sha256, copy}}
  secret-paths.txt    HOME-relative paths no tool may touch, shared with the comply fence
  claude-md-size.json the CLAUDE.md size in bytes the owner approved: {bytes, approved, why}
  models-ok.txt       modelSettings keys kept although no session runs them: a key, a tab, the reason
  codex-skills-ok.txt where the skill links Codex may read point (the OS's own): a path, a tab, the reason

Usage: rules-check [--root DIR] [--selftest] [--notify]
  DIR holds CLAUDE.md and the home memory under projects/ (default ~/.claude).
  --selftest plants one violation per FAIL class, and a look-alike that must stay quiet.
  --notify also puts a FAIL on the shell board (notify-send -u critical), for the daily timer.
Exit 1 on any FAIL (or a selftest miss), else 0.
"""
import argparse
import ast
import contextlib
import datetime as dt
import fnmatch
import importlib.util
import io
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

HOME = Path.home()
CLAUDE = HOME / ".claude"
SKILL = CLAUDE / "skills/rule-loop"
COMPLY = SKILL / "scripts/comply.py"
COMPLY_HISTORY = CLAUDE / "state/rule-loop/comply/history.jsonl"
CORRECTIONS_SEEN = CLAUDE / "state/rule-loop/corrections-seen.json"
LEDGER = CLAUDE / "docs/decisions.md"
NEVER_READ_FILE = SKILL / "local/secret-paths.txt"
OK_FILE = SKILL / "local/rules-check-ok.txt"
# A global file another repo keeps byte-identical: a change here needs the same change there,
# made in that project's own session; then record the new hash in this file.
VENDORED_FILE = SKILL / "local/vendored.json"
SIZE_FILE = SKILL / "local/claude-md-size.json"
MODELS_OK_FILE = SKILL / "local/models-ok.txt"
CODEX_SKILLS_OK_FILE = SKILL / "local/codex-skills-ok.txt"
AGENTS = CLAUDE / "agents"
GUARD = CLAUDE / "hooks/agent-launch-guard.py"
CODEX_RULES = CLAUDE / "skills/agent-tools/codex-rules"
CODEX_HOOKS = CLAUDE / "skills/agent-tools/codex-hooks"
COMMIT_TARGET = CLAUDE / "hooks/commit_target.py"
# The tables both hooks read shell text by. The guard's WRAPPERS also hold the shell keywords that
# commit_target.py keeps in KEYWORDS.
SHARED_TABLES = ("WRAPPERS", "VALUE_OPTIONS", "CODE_OPTIONS", "OWN_ARGUMENT", "PACKAGE_TOOLS", "PACKAGE_RUNS",
                 "HANDED_TEXT", "TMUX_GLOBAL", "TMUX_VALUES", "SHELLS", "STDIN_SHELL", "OPENER_REDIRECT")
# The functions both hooks carry verbatim, compared as code: equal tables did not make equal readers.
SHARED_FUNCTIONS = ("option", "handed_texts")
# Shell shapes both hooks must read, because equal tables do not make equal code (R1 review,
# 2026-12-03: 11 of 47 shapes differed). {X} becomes PARITY_COMMIT for the commit gate and each
# of PARITY_LAUNCHES for the launch guard. Every PARITY shape must fire in both, and every
# PARITY_MENTIONS shape in neither: agreeing is not enough, both can miss a form alike (R3 review).
PARITY_COMMIT, PARITY_LAUNCHES = "git commit -m x", ("codex exec hi", "claude -p hi")
PARITY = (
    "{X}", "env - {X}", "env -i {X}", "timeout 5 {X}", "timeout .5 {X}", "timeout inf {X}", "timeout -k 5 inf {X}",
    "time {{ {X}; }}", "coproc {{ {X}; }}", "nice -10 {X}", "nohup {X} &", "setsid --fork {X}", "stdbuf --output=L {X}",
    "exec -c {X}", "exec -l {X}", "command -p {X}", "builtin exec {X}", "sudo -E -- {X}", "sudo --chroot / {X}",
    "doas -u root {X}", "chrt -f 10 {X}", "taskset ff {X}", "flock /tmp/l {X}", "flock /tmp/l -c'{X}'",
    "unbuffer -p {X}", "xargs -r -- {X}", "xargs --delimiter x {X}", "watch -n 1 -- {X}", "watch -s /tmp/shots {X}",
    "watch -q 3 {X}", "env -a name {X}", "env -S'{X}'", "env -iS '{X}'", "env --split-string='{X}'",
    "script -q -c'{X}' /dev/null", "script -qc '{X}' /dev/null", "script -q /dev/null -- {X}",
    "systemd-run --user --pty {X}", "systemd-run --user -t -d {X}", "systemd-run --user --scope --job-mode replace {X}",
    "npx -c'{X}'", "pnpm exec {X}", "npm exec -c '{X}'", "yarn exec {X}", "pnpm dlx {X}", "bun x {X}",
    "eval \"{X}\"", "x='{X}'; eval \"$x\"", "x='{X}'; $x", "x='{X}'; bash -c \"$x\"", "sudo sh -c \"{X}\"", "bash -c '{X}'", "bash <<< '{X}'",
    "bash -s -- arg <<'EOF'\n{X}\nEOF", "bash -s <<'EOF'\n{X}\nEOF", "sh -s - <<'EOF'\n{X}\nEOF",
    "sudo bash <<'EOF'\n{X}\nEOF", "trap '{X}' EXIT", "trap -- '{X}' EXIT", "find . -ok {X} \\;",
    "find . -exec {X} {{}} \\; -print", "parallel --jobs 2 {X} ::: a", "parallel ::: '{X}'", "parallel {{}} ::: '{X}'",
    "tmux new-window '{X}'", "tmux new -d -c /w '{X}'", "tmux -c '{X}'", "tmux send-keys -t s -l '{X}'",
    "tmux split-window -p 50 '{X}'", "tmux split-window -f '{X}'", "tmux new-window -S '{X}'",
    "tmux run-shell -d 1 '{X}'", "{X} &", "( {X} )", "if true; then {X}; fi", "while false; do {X}; done",
    "case a in a) {X};; esac", "f() {{ {X}; }}; f", "! {X}", "{X} || true", "true && {X}", "echo $( {X} )",
    "echo `{X}`", "cat <<< \"$({X})\"",
    # R3 review, 2026-12-03.
    "find . -exec true \\; -exec {X} \\;", "tmux split-window -S bold '{X}'", "tmux split-window -s default '{X}'",
    "tmux new-window -d {X}", "tmux split-window -h -c '#{{pane_current_path}}' '{X}'", "taskset 2>/dev/null ff {X}",
    "flock 2>/dev/null /tmp/l {X}", "env -S {X}", "2>&1 {X}", "cat <<'EOF' | bash\n{X}\nEOF",
    "bash 2>/dev/null <<'EOF'\n{X}\nEOF", "coproc NAME {{ {X}; }}",
    # R5 review, 2026-12-03: tmux's several-word command, and a variable handed on.
    "tmux new-session -d -s w bash -c '{X}'", "x='{X}'; trap \"$x\" EXIT", "x='{X}'; watch \"$x\"",
    "x='{X}'; tmux new -d \"$x\"", "x='{X}'; parallel ::: \"$x\"", "x='{X}'; env -S \"$x\"",
    "x='{X}'; script -qc \"$x\" /dev/null", "x='{X}'; flock /tmp/l -c \"$x\"",
    # R6 review, 2026-12-03: a value spliced into single-quoted text as syntax hid what followed it.
    "t='#1'; script -qc 'echo $t; {X}' /dev/null", "t='#1'; flock /tmp/l -c 'echo $t; {X}'",
    "t='#1'; watch 'echo $t; {X}'", "t='#1'; env -S 'echo $t; {X}'", "t='#1'; bash -c 'echo $t; {X}'",
    "t='#1'; eval 'echo $t; {X}'", ">& /tmp/l {X}",
    # Not here: a variable inside a longer word (`bash -c "true; $x"`). The gate reads it, the guard does not
    # (a written limit in its docstring, 2026-12-03), so the shape would fail until the guard reads it too.
)
PARITY_MENTIONS = (
    "echo '{X}'", "grep -n '{X}' notes.md", "cat >> log <<'EOF'\n{X}\nEOF", "trap 'echo {X}' ERR",
    "parallel grep '{X}' ::: a b", "tmux display-message '{X}'", "tmux new -s '{X}' -d",
    "x=printf; $x '%s\\n' 'a; {X}'", "cat > deploy/sh <<'EOF'\n{X}\nEOF",
)
# Claude Code names a memory bucket after its directory, every character outside [A-Za-z0-9-] a "-".
MEMORY_REL = Path("projects") / re.sub(r"[^A-Za-z0-9-]", "-", str(HOME)) / "memory"

HOME_PREFIX = r"(?:~|" + re.escape(str(HOME)) + r")/"
PATH = re.compile(HOME_PREFIX + r"[A-Za-z0-9_.\-/]*[A-Za-z0-9_]")
QUOTED = re.compile(r"`(" + HOME_PREFIX + r"[^`]+)`")  # a quoted path may hold spaces
TEMPLATE_NEXT = set("<*{$")  # corrections-<date>.md, foo-*.json: a pattern, not a path
STRUCK = re.compile(r"~~(?:(?!\n[ \t]*\n).)*?~~", re.DOTALL)  # may wrap lines, never a blank one
OPEN_WORDS = re.compile(r"\b(queued|pending|not run yet)\b", re.IGNORECASE)
DATE = re.compile(r"\b(20\d\d-\d\d-\d\d)\b")
POINTER = re.compile(r"^- \[[^\]]+\]\(([^)/]+\.md)\)")
OPEN_AFTER_DAYS = 7
GH_RULE = "always allows `gh api`, which can change GitHub without asking (removed 2026-12-04, 5a): delete the rule"
UNREAD = "cannot tell what this rule allows (not written out as plain values): check by hand that it allows no `gh api`"
CORRECTIONS_AFTER_DAYS = 14
MODEL_DAYS = 30  # Claude Code keeps transcripts 30 days by default
TOOL_SECONDS = 300  # a check that hangs must not hold the daily timer
FRONTMATTER = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)

findings: list[tuple[str, str, str, str]] = []


def report(level: str, kind: str, where: str, message: str) -> None:
    findings.append((level, kind, where, message))


def live_lines(text: str) -> list[str]:
    """The text with struck spans blanked, line numbers kept."""
    return STRUCK.sub(lambda m: "\n" * m.group(0).count("\n"), text).splitlines()


def expand(path: str) -> str:
    return str(HOME) + path[1:] if path.startswith("~") else path


def under(path: str, prefixes: list[str]) -> bool:
    """True when path is one of prefixes or below one, on a path boundary."""
    return any(path == p or path.startswith(p + "/") for p in prefixes)


def listed(path: Path, home_relative: bool = False) -> list[str]:
    """Entries of a local list (first TAB-separated field), expanded; a reason is required
    unless the list is HOME-relative paths with no reasons, like secret-paths.txt."""
    if not path.exists():
        return []
    keep = []
    for line in path.read_text().splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        entry, _, reason = line.partition("\t")
        if not home_relative and not reason.strip():
            sys.exit(f"rules-check: {path.name}: '{entry}' has no reason")
        entry = entry.strip().rstrip("/")
        keep.append(str(HOME / entry) if home_relative else expand(entry))
    return keep


def check_dead_paths(files: list[Path], root: Path) -> None:
    ok, never = listed(OK_FILE), listed(NEVER_READ_FILE, home_relative=True)
    for file in files:
        for n, line in enumerate(live_lines(file.read_text(errors="replace")), 1):
            spans = [(q.start(1), q.end(1), q.group(1)) for q in QUOTED.finditer(line)]
            seen = set()
            for m in PATH.finditer(line):
                span = next((s for s in spans if s[0] <= m.start() < s[1]), None)
                if span and os.path.exists(expand(span[2].rstrip("/"))):
                    continue  # the whole quoted path exists, spaces and all
                cited = m.group(0)  # else judge the unspaced path: a quoted command or template
                if cited in seen or line[m.end():].lstrip("-._")[:1] in TEMPLATE_NEXT:
                    continue
                seen.add(cited)
                full = expand(cited)
                if under(full, never) or under(full, ok):
                    continue
                if not os.path.exists(full):
                    report("FAIL", "dead-path", f"{file.relative_to(root)}:{n}", cited)


def check_hooks() -> None:
    try:
        proc = subprocess.run([sys.executable, "-I", str(COMPLY), "audit"], capture_output=True, text=True,
                              timeout=TOOL_SECONDS)
    except subprocess.TimeoutExpired:
        report("FAIL", "hooks", "comply audit", f"timed out after {TOOL_SECONDS} s")
        return
    if proc.returncode != 0:
        for line in proc.stdout.splitlines():
            if line.startswith("FAIL"):
                report("FAIL", "hooks", "settings.json", line[4:].strip())
        if not any(f[1] == "hooks" for f in findings):
            report("FAIL", "hooks", "comply audit", f"exit {proc.returncode}: {proc.stderr.strip()[:200]}")


def skill_overrides(root: Path) -> dict:
    """skillOverrides as a session started in ~ sees them. They live in settings.json, which every
    session reads (2026-12-03); ~/.claude/settings.local.json is the home project's local file, so
    an override left there applies only to sessions started in ~."""
    merged = {}
    for name in ("settings.json", "settings.local.json"):  # local wins
        path = root / name if (root / name).exists() else CLAUDE / name
        if path.exists():
            merged.update(json.loads(path.read_text()).get("skillOverrides", {}))
    return merged


def check_toolkit(claude_md: Path, root: Path) -> None:
    lines = claude_md.read_text().splitlines()
    try:
        start = next(i for i, l in enumerate(lines) if l.startswith("| Load |"))
    except StopIteration:
        report("FAIL", "toolkit", claude_md.name, "toolkit table ('| Load |') not found")
        return
    installed = sorted(p.parent.name for p in (CLAUDE / "skills").glob("*/SKILL.md"))
    overrides = skill_overrides(root)
    for n in range(start + 2, len(lines)):
        if not lines[n].startswith("|"):
            break
        cell = lines[n].split("|")[1]
        for name in re.findall(r"`([a-z0-9*-]+)`", cell):
            matches = fnmatch.filter(installed, name)
            where = f"{claude_md.name}:{n + 1}"
            if not matches:
                report("FAIL", "toolkit", where, f"`{name}` is not an installed skill")
            for skill in matches:
                state = overrides.get(skill)
                if state == "off":
                    report("FAIL", "toolkit", where, f"`{skill}` is turned off in skillOverrides")
                elif state == "user-invocable-only" and "user-invocable" not in cell:
                    report("FAIL", "toolkit", where,
                           f"`{skill}` is user-invocable-only, so the model cannot load it; say so in the row")


def check_local_overrides(root: Path) -> None:
    local = root / "settings.local.json"
    if local.exists() and json.loads(local.read_text()).get("skillOverrides"):
        report("WARN", "toolkit", local.name,
               "skillOverrides here bind only sessions started in ~ (/skills saves here): move them to settings.json")


def check_memory_index(memory: Path) -> None:
    index = memory / "MEMORY.md"
    listed_files = set()
    for n, line in enumerate(index.read_text().splitlines(), 1):
        if not line.startswith("- "):
            continue
        m = POINTER.match(line)
        if not m:
            report("FAIL", "memory-index", f"MEMORY.md:{n}", "not a pointer: the index holds '- [Title](file.md) — hook' lines only")
            continue
        listed_files.add(m.group(1))
        if not (memory / m.group(1)).exists():
            report("FAIL", "memory-index", f"MEMORY.md:{n}", f"points at missing {m.group(1)}")
    for f in sorted(memory.glob("*.md")):
        if f.name != "MEMORY.md" and f.name not in listed_files:
            report("FAIL", "memory-index", f.name, "memory file not listed in MEMORY.md")


def literal_tables(path: Path) -> dict:
    """A Python file's module-level literal assignments and re.compile() patterns, read without running it."""
    found = {}
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            value = node.value
            if (isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute) and value.func.attr == "compile"
                    and isinstance(value.func.value, ast.Name) and value.func.value.id == "re"):
                found[node.targets[0].id] = ast.unparse(value)
                continue
            try:
                found[node.targets[0].id] = ast.literal_eval(value)
            except ValueError:
                pass
    return found


def functions(path: Path) -> dict:
    """The SHARED_FUNCTIONS a Python file defines at module level, as code without its comments."""
    return {node.name: ast.unparse(node) for node in ast.parse(path.read_text()).body
            if isinstance(node, ast.FunctionDef) and node.name in SHARED_FUNCTIONS}


def load(path: Path):
    """Import a hook from its file without writing a bytecode cache beside it."""
    spec = importlib.util.spec_from_file_location(path.stem.replace("-", "_"), path)
    module = importlib.util.module_from_spec(spec)
    saved, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = saved
    return module


def guard_denies(guard, command: str) -> bool:
    out = io.StringIO()
    with contextlib.suppress(SystemExit), contextlib.redirect_stdout(out):
        guard.judge(command)
    return '"deny"' in out.getvalue()


def check_parity(guard: Path, target: Path) -> None:
    """Run the corpus through both hooks: a PARITY shape either one misses, or a mention either one fires on, is a FAIL."""
    try:
        launch_guard, commit_gate = load(guard), load(target)
    except Exception as error:
        report("FAIL", "parsers", f"{guard.name}, {target.name}", f"could not load: {type(error).__name__}: {error}")
        return
    for shape, fires in [(shape, True) for shape in PARITY] + [(shape, False) for shape in PARITY_MENTIONS]:
        try:
            payload = json.dumps({"tool_input": {"command": shape.format(X=PARITY_COMMIT)}, "cwd": "/repo"})
            wrong = [] if bool(commit_gate.targets(payload)) == fires else [
                f"the commit gate {'misses' if fires else 'gates'} it"]
            wrong += [f"the launch guard {'passes' if fires else 'denies'} it with {launch!r}"
                      for launch in PARITY_LAUNCHES if guard_denies(launch_guard, shape.format(X=launch)) != fires]
        except Exception as error:
            report("FAIL", "parsers", f"corpus {shape!r}", f"crashed: {type(error).__name__}: {error}")
            continue
        if wrong:
            report("FAIL", "parsers", f"corpus {shape!r}",
                   "; ".join(wrong) + (": both must read it" if fires else ": a mention, neither may fire"))
    # The corpus checks that a commit is found, not where: the gate's own self-test checks the directory. It is
    # called by name (commit_target.py's self_test()), so a gate without one is a FAIL, never a skip.
    if not hasattr(commit_gate, "self_test"):
        report("FAIL", "parsers", target.name, "has no self_test(): the directory a commit is gated in goes unchecked")
        return
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            failed = commit_gate.self_test()
    except Exception as error:
        report("FAIL", "parsers", target.name, f"its --self-test crashed: {type(error).__name__}: {error}")
        return
    if failed or any(line.startswith("FAIL") for line in out.getvalue().splitlines()):
        first = next((line for line in out.getvalue().splitlines() if line.startswith("FAIL")), "no FAIL line")
        report("FAIL", "parsers", target.name, f"its --self-test fails: {first}")


def difference(guard, target) -> str:
    if isinstance(guard, dict) and isinstance(target, dict):
        return "entries differ: " + ", ".join(sorted(k for k in guard.keys() | target.keys() if guard.get(k) != target.get(k)))
    if isinstance(guard, (set, frozenset)) and isinstance(target, (set, frozenset)):
        sides = [f"only the guard has {sorted(guard - target)}" if guard - target else "",
                 f"only the commit gate has {sorted(target - guard)}" if target - guard else ""]
        return "; ".join(side for side in sides if side)
    if isinstance(guard, str) and isinstance(target, str):
        return "the two patterns differ"
    return "missing from one file or not a literal"


def check_parsers(guard: Path = GUARD, target: Path = COMMIT_TARGET, parity: bool = True) -> None:
    missing = [path for path in (guard, target) if not path.exists()]
    for path in missing:
        report("FAIL", "parsers", path.name, "missing: the other hook's tables have nothing to be checked against")
    if missing:
        return
    try:
        a, b = literal_tables(guard), literal_tables(target)
    except (SyntaxError, TypeError, ValueError) as error:
        report("FAIL", "parsers", f"{guard.name}, {target.name}: {error}", f"does not parse ({type(error).__name__})")
        return
    if "WRAPPERS" in a:
        a["WRAPPERS"] = a["WRAPPERS"] - b.get("KEYWORDS", set())
    for name in SHARED_TABLES:
        absent = [path.name for path, tables in ((guard, a), (target, b)) if name not in tables]
        if absent:
            report("FAIL", "parsers", f"{target.name}:{name}", f"missing from {' and '.join(absent)}: both keep it")
        elif a[name] != b[name]:
            report("FAIL", "parsers", f"{target.name}:{name}",
                   f"differs from {guard.name} ({difference(a[name], b[name])}): change both")
    code_a, code_b = functions(guard), functions(target)
    for name in SHARED_FUNCTIONS:
        absent = [path.name for path, code in ((guard, code_a), (target, code_b)) if name not in code]
        if absent:
            report("FAIL", "parsers", f"{target.name}:{name}()", f"missing from {' and '.join(absent)}: both keep it")
        elif code_a[name] != code_b[name]:
            report("FAIL", "parsers", f"{target.name}:{name}()", f"differs from {guard.name}'s: change both")
    if parity:
        check_parity(guard, target)


def check_size(claude_md: Path) -> None:
    """CLAUDE.md never grows past the size the owner approved, in bytes; a new rule merges or drops an
    older one to make room, or comes with the owner's yes to a larger record (owner's 6a, 2026-12-03).
    Deleting the record would switch the gate off, so where local/ exists a missing record is a FAIL;
    the public clone ships no local/, so there it is a WARN."""
    if not SIZE_FILE.exists():
        report("FAIL" if SIZE_FILE.parent.is_dir() else "WARN", "size", SIZE_FILE.name,
               "no approved CLAUDE.md size is recorded: growth goes unchecked")
        return
    try:
        record = json.loads(SIZE_FILE.read_text())
        approved, why = record["bytes"], record["why"]
    except (OSError, ValueError, KeyError, TypeError) as error:
        report("FAIL", "size", SIZE_FILE.name, f"unreadable ({type(error).__name__}: {error}): it holds "
               '{"bytes": <whole number>, "approved": "YYYY-MM-DD", "why": "<the reason>"}')
        return
    if type(approved) is not int or not isinstance(why, str) or not why.strip():
        report("FAIL", "size", SIZE_FILE.name, f'"bytes" must be a whole number and "why" a reason: got {approved!r}, {why!r}')
        return
    size = claude_md.stat().st_size
    if size > approved:
        report("FAIL", "size", claude_md.name, f"{size:,} bytes, over the {approved:,} approved: merge or drop a "
               f"rule to fit, or record the size the owner approves in {SIZE_FILE.name}")
    elif size < approved:
        report("WARN", "size", claude_md.name, f"{size:,} bytes, under the {approved:,} approved: lower the "
               f"record in {SIZE_FILE.name} to {size}")


def check_ledger(today: dt.date) -> None:
    if not LEDGER.exists():
        return
    text = LEDGER.read_text()
    last_date = None
    for n, (line, live) in enumerate(zip(text.splitlines(), live_lines(text)), 1):
        dates = DATE.findall(line)
        if dates and (line.startswith(("- ", "## ")) or last_date is None):
            last_date = dates[0]
        word = OPEN_WORDS.search(live)
        if word and last_date and (today - dt.date.fromisoformat(last_date)).days > OPEN_AFTER_DAYS:
            report("WARN", "ledger-open", f"decisions.md:{n}", f"'{word.group(0)}' since {last_date}: settle it or strike it")


def check_measured(claude_md: Path, today: dt.date) -> None:
    runs = [json.loads(l) for l in COMPLY_HISTORY.read_text().splitlines() if l.strip()] if COMPLY_HISTORY.exists() else []
    if not runs:
        report("WARN", "measured", "comply", "no comply run recorded")
        return
    last = max(runs, key=lambda r: (r["date"], r["run"]))  # a resumed run may be recorded late
    edited = dt.date.fromtimestamp(claude_md.stat().st_mtime)
    if edited > dt.date.fromisoformat(last["date"]):
        report("WARN", "measured", claude_md.name, f"changed {edited} after the last comply run ({last['date']})")
    settings = json.loads((CLAUDE / "settings.json").read_text())
    now = (settings.get("model"), settings.get("modelSettings", {}), settings.get("effortLevel"))
    if "settings_model" not in last:
        report("WARN", "measured", "comply", f"the last run ({last['date']}) did not record the default model and effort")
    elif (last["settings_model"], last.get("model_settings"), last.get("effort_level")) != now:
        report("WARN", "measured", "settings.json",
               f"default model/effort is {now}, measured under "
               f"{(last['settings_model'], last.get('model_settings'), last.get('effort_level'))}")
    if CORRECTIONS_SEEN.exists():
        reviewed = dt.date.fromtimestamp(CORRECTIONS_SEEN.stat().st_mtime)
        if (today - reviewed).days > CORRECTIONS_AFTER_DAYS:
            report("WARN", "measured", "corrections", f"last reviewed {reviewed}: run corrections, triage, --ack")


def check_vendored() -> None:
    vendored = json.loads(VENDORED_FILE.read_text()) if VENDORED_FILE.exists() else {}
    for rel, entry in vendored.items():
        path = CLAUDE / rel
        if path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() != entry["sha256"]:
            report("WARN", "vendored", rel, f"changed: sync {entry['copy']}, then record the new hash in {VENDORED_FILE.name}")


def tool_check(tool: Path, kind: str) -> None:
    """Run a generator's --check; each line it prints to stderr is one finding."""
    if not tool.exists():
        report("FAIL", kind, tool.name, "missing: nothing proves Codex's copy is current")
        return
    try:
        proc = subprocess.run([str(tool), "--check"], capture_output=True, text=True, timeout=TOOL_SECONDS)
    except subprocess.TimeoutExpired:
        report("FAIL", kind, tool.name, f"--check timed out after {TOOL_SECONDS} s")
        return
    if proc.returncode != 0:
        lines = [l for l in proc.stderr.splitlines() if l.startswith(f"{tool.name}: ") and not l.endswith(":")]
        for line in lines or [f"exit {proc.returncode}: {proc.stderr.strip()[-200:]}"]:
            report("FAIL", kind, tool.name, line.removeprefix(f"{tool.name}: "))


def check_codex(home: Path = HOME, rules_tool: Path = CODEX_RULES, hooks_tool: Path = CODEX_HOOKS) -> None:
    """Every Codex mess so far, as a state that must not come back (owner 3a, 2026-12-04)."""
    codex = home / ".codex"
    if not codex.is_dir():
        return  # Codex was never set up here: nothing for it to read or run
    if not rules_tool.parent.is_dir():  # the public clone ships without agent-tools
        report("WARN", "codex", rules_tool.parent.name, "not installed: Codex's copies go unchecked")
        return
    tool_check(rules_tool, "codex")
    tool_check(hooks_tool, "codex")
    if (home / "AGENTS.md").exists():
        report("FAIL", "codex", "~/AGENTS.md", "exists: Claude Code loads it in every session started in ~ and "
               "Codex reads it; Codex Desktop's import recreated it on 2026-11-10: delete it")
    if (codex / "hooks.json").exists():
        report("FAIL", "codex", "~/.codex/hooks.json", "Codex's guards are managed in /etc/codex (codex-hooks): a "
               "copy here goes stale and runs beside them; move it out")
    if (codex / "agents").exists():
        report("FAIL", "codex", "~/.codex/agents", "agent copies Codex reads go stale (retired 2026-12-03, 11a): remove it")
    links = listed(CODEX_SKILLS_OK_FILE)
    for folder in (home / ".agents/skills", codex / "skills"):
        for entry in sorted(folder.iterdir()) if folder.is_dir() else []:
            if entry.is_symlink() and under(os.readlink(entry), links):
                continue
            if entry.name == ".system" and folder == codex / "skills":
                continue  # Codex's own bundled skills
            report("FAIL", "codex", f"~/{entry.relative_to(home)}", "a skill copy Codex reads goes stale "
                   f"(retired 2026-12-03, 6a): only links {CODEX_SKILLS_OK_FILE.name} lists belong here")
    config, settings = codex / "config.toml", {}
    if config.exists():
        try:
            settings = tomllib.loads(config.read_text())
            sync = settings.get("desktop", {}).get("external-agent-import-sync-enabled")
        except (OSError, tomllib.TOMLDecodeError) as error:
            sync = f"unreadable ({type(error).__name__})"
        if sync is not False:
            report("FAIL", "codex", "~/.codex/config.toml", f"[desktop] external-agent-import-sync-enabled is {sync!r}: "
                   "it copied Claude's transcripts into Codex (2026-11-10); set it to false")
    trusted = [Path(path) for path, project in settings.get("projects", {}).items()
               if isinstance(project, dict) and project.get("trust_level") == "trusted"]
    for rules in codex_rule_files(codex, trusted, home):
        shown = f"~/{rules.relative_to(home)}" if rules.is_relative_to(home) else str(rules)
        try:
            found = gh_allows(rules.read_text(errors="replace"))
        except (SyntaxError, ValueError, MemoryError, RecursionError) as error:
            report("FAIL", "codex", shown, f"cannot be read as Codex rules (line {getattr(error, 'lineno', None)}): "
                   "check by hand what it allows")
            continue
        for n, kind in found:
            report("FAIL", "codex", f"{shown}:{n}", GH_RULE if kind == "allow" else UNREAD)


def codex_rule_files(codex: Path, trusted: list[Path], home: Path) -> list[Path]:
    """Every .rules file Codex can load: its own, and any in a .codex/rules folder inside a trusted
    project, since Codex reads each one from the folder it starts in up to the project's root.
    A root holding home is read at its top only: walking all of home would take minutes."""
    folders = {codex / "rules"}
    for root in trusted:
        folders.add(root / ".codex/rules")
        if root == home or root in home.parents:
            continue
        for folder, dirs, _ in os.walk(root):
            dirs[:] = [d for d in dirs if d not in (".git", "node_modules")]
            if folder.endswith("/.codex/rules"):
                folders.add(Path(folder))
    return sorted({file for folder in folders if folder.is_dir() for file in folder.glob("*.rules")})


def gh_allows(text: str) -> list[tuple[int, str]]:
    """(line, "allow") for each prefix_rule call that always allows `gh` or `gh api`, read as Codex
    reads it (execpolicy/src/parser.rs): pattern and decision by position or name, "allow" when the
    decision is left out, a list in the pattern being alternatives for that word. (line, "unread")
    for a call, or a use of prefix_rule, whose values are not written out (a name, a loop, an
    f-string, **), since Codex evaluates those and this check cannot."""
    tree, found = ast.parse(text), []
    called = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "prefix_rule" and id(node) not in called:
            found.append((node.lineno, "unread"))  # an alias: its calls are not read here
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "prefix_rule"):
            continue
        try:
            if any(keyword.arg is None for keyword in node.keywords):
                raise ValueError("** arguments")
            given = dict(zip(("pattern", "decision"), node.args)) | {k.arg: k.value for k in node.keywords}
            pattern = ast.literal_eval(given["pattern"])
            decision = ast.literal_eval(given["decision"]) if "decision" in given else "allow"
            words = [[w] if isinstance(w, str) else [a for a in w if isinstance(a, str)] for w in pattern]
        except (KeyError, ValueError, TypeError, SyntaxError):
            found.append((node.lineno, "unread"))
            continue
        if (decision == "allow" and words and any(os.path.basename(w) == "gh" for w in words[0])
                and (len(words) == 1 or "api" in words[1])):
            found.append((node.lineno, "allow"))
    return found


def models_run(keys: set, projects: Path, today: dt.date) -> set:
    """The keys some transcript of the last MODEL_DAYS days ran on, newest first, stopping once all are seen."""
    since = dt.datetime.combine(today - dt.timedelta(days=MODEL_DAYS), dt.time()).timestamp()
    recent = []
    for file in projects.rglob("*.jsonl") if projects.is_dir() else []:  # subagents' transcripts too
        with contextlib.suppress(OSError):  # a link to a deleted transcript
            if file.stat().st_mtime >= since:
                recent.append((file.stat().st_mtime, file))
    seen, needles = set(), {key: f'"model":"{key}"'.encode() for key in keys}
    for _, file in sorted(recent, reverse=True):
        try:
            data = file.read_bytes()
        except OSError:
            continue
        seen |= {key for key, needle in needles.items() if key not in seen and needle in data}
        if seen == keys:
            break
    return seen


def check_models(settings: Path, projects: Path, agents: Path, today: dt.date) -> None:
    """A model setting must bind a model sessions run on, and agents inherit the session's model."""
    keys = set(json.loads(settings.read_text()).get("modelSettings", {})) if settings.exists() else set()
    keys -= set(listed(MODELS_OK_FILE))
    for key in sorted(keys - models_run(keys, projects, today)):
        report("FAIL", "models", f"settings.json modelSettings.{key}", f"no session in {MODEL_DAYS} days ran on {key}, "
               f"so the setting binds nothing: key it to the id sessions run on (transcripts say \"model\"), or "
               f"give the reason in {MODELS_OK_FILE.name}")
    for agent in sorted(agents.glob("*.md")) if agents.is_dir() else []:
        head = FRONTMATTER.match(agent.read_text(errors="replace"))
        for line in head.group(1).splitlines() if head else []:
            name, _, value = line.partition(":")
            if name.strip() == "model" and value.strip().strip("'\"") not in ("", "inherit"):
                report("FAIL", "models", f"agents/{agent.name}", f"pins model {value.strip()}: an agent inherits the "
                       "session's model, or the pin goes stale (2026-12-02, cause 3b); remove the line")


def notify(fails: list) -> None:
    """Put the FAIL lines on the shell board: a critical notify-send waits there until opened."""
    body = "\n".join(f"{kind} {where}: {message}"[:160] for _, kind, where, message in fails[:3])
    more = f"\n... and {len(fails) - 3} more" if len(fails) > 3 else ""
    try:
        done = subprocess.run(["notify-send", "-u", "critical", f"rules-check: {len(fails)} FAIL",
                               f"{body}{more}\nRun rules-check in a Claude session to see and fix them."], timeout=30)
        if done.returncode != 0:
            print(f"rules-check: could not notify: notify-send exited {done.returncode}", file=sys.stderr)
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f"rules-check: could not notify: {error}", file=sys.stderr)


# What plant_codex_and_models() must find, exactly: every planted mess once at its level, no look-alike.
SKILL_COPY = "a skill copy Codex reads goes stale (retired 2026-12-03, 6a): only links codex-skills-ok.txt lists belong here"
EXACT = sorted([
    ("FAIL", "codex", "failing-tool", "planted"),
    ("FAIL", "codex", "silent-tool", "exit 3: boom"),
    ("FAIL", "codex", "gone-tool", "missing: nothing proves Codex's copy is current"),
    ("WARN", "codex", "no-agent-tools", "not installed: Codex's copies go unchecked"),
    ("FAIL", "codex", "~/AGENTS.md", "exists: Claude Code loads it in every session started in ~ and Codex reads it; "
                                     "Codex Desktop's import recreated it on 2026-11-10: delete it"),
    ("FAIL", "codex", "~/.codex/hooks.json", "Codex's guards are managed in /etc/codex (codex-hooks): a copy here goes "
                                             "stale and runs beside them; move it out"),
    ("FAIL", "codex", "~/.codex/agents", "agent copies Codex reads go stale (retired 2026-12-03, 11a): remove it"),
    ("FAIL", "codex", "~/.agents/skills/copied", SKILL_COPY),
    ("FAIL", "codex", "~/.codex/skills/linked-elsewhere", SKILL_COPY),
    ("FAIL", "codex", "~/.codex/config.toml", "[desktop] external-agent-import-sync-enabled is True: it copied Claude's "
                                              "transcripts into Codex (2026-11-10); set it to false"),
    *[("FAIL", "codex", f"~/.codex/rules/default.rules:{n}", GH_RULE) for n in (1, 2, 3, 4, 5, 6, 7)],
    ("FAIL", "codex", "~/trusted/.codex/rules/repo.rules:1", GH_RULE),
    ("FAIL", "codex", "~/trusted/apps/x/.codex/rules/nested.rules:1", GH_RULE),
    *[("FAIL", "codex", f"~/.codex/rules/clever.rules:{n}", UNREAD) for n in (2, 3, 4, 5)],
    ("FAIL", "codex", "~/trusted/.codex/rules/broken.rules", "cannot be read as Codex rules (line 1): check by hand "
                                                             "what it allows"),
    ("FAIL", "models", "settings.json modelSettings.model-unused", f"no session in {MODEL_DAYS} days ran on "
     "model-unused, so the setting binds nothing: key it to the id sessions run on (transcripts say \"model\"), or "
     "give the reason in models-ok.txt"),
    ("FAIL", "models", "agents/pinned.md", "pins model sonnet: an agent inherits the session's model, or the pin goes "
                                           "stale (2026-12-02, cause 3b); remove the line"),
])


def plant_codex_and_models(root: Path) -> None:
    """Plant every codex and models violation beside a look-alike that must stay quiet."""
    global MODELS_OK_FILE, CODEX_SKILLS_OK_FILE
    home, clean, bare = root / "home", root / "clean-home", root / "no-codex-home"
    for folder in (".codex/rules", ".codex/skills/.system", ".codex/agents", ".agents/skills/copied",
                   "trusted/.codex/rules", "untrusted/.codex/rules"):
        (home / folder).mkdir(parents=True)
    (home / "AGENTS.md").write_text("planted\n")
    (home / ".codex/hooks.json").write_text("{}\n")
    CODEX_SKILLS_OK_FILE = root / "codex-skills-ok.txt"
    CODEX_SKILLS_OK_FILE.write_text("/usr/share/the-os\tplanted: the OS's own skills\n")
    os.symlink("/usr/share/the-os/skills/fine", home / ".agents/skills/os-link")
    os.symlink("/usr/share/the-os-elsewhere/skill", home / ".codex/skills/linked-elsewhere")  # a prefix, not a folder
    (home / ".codex/config.toml").write_text(
        "[desktop]\nexternal-agent-import-sync-enabled = true\n\n"
        f'[projects."{home / "trusted"}"]\ntrust_level = "trusted"\n\n'
        f'[projects."{home / "untrusted"}"]\ntrust_level = "untrusted"\n')
    # Seven spellings Codex reads as an allow for `gh api` (lines 1-7), then four it does not.
    (home / ".codex/rules/default.rules").write_text(
        'prefix_rule(pattern=["gh", "api"], decision="allow")\n'
        'prefix_rule(pattern=["gh", "api", "graphql"], decision="allow")\n'
        "prefix_rule(decision='allow', pattern=['gh', 'api'])\n"
        'prefix_rule(pattern=["/usr/bin/gh", "api"])\n'
        'prefix_rule(["gh", ["api", "pr"]], "allow")\n'
        'prefix_rule(pattern=["gh"], decision="allow")\n'
        'prefix_rule(\n    pattern=["gh", "api"],\n    decision="allow",\n)\n'
        'prefix_rule(pattern=["gh", "pr", "view"], decision="allow")\n'
        'prefix_rule(pattern=["gh", "api"], decision="prompt")\n'
        'prefix_rule(pattern=["ghx", "api"], decision="allow")\n'
        'prefix_rule(pattern=[["git", "gh"], "status"], decision="allow")\n')
    (home / "trusted/.codex/rules/repo.rules").write_text('prefix_rule(pattern=["gh", "api"])\n')
    (home / "trusted/.codex/rules/broken.rules").write_text('prefix_rule(pattern=["gh", "api"\n')
    (home / "untrusted/.codex/rules/repo.rules").write_text('prefix_rule(pattern=["gh", "api"])\n')
    # Starlark Codex evaluates and this check cannot: a name, a non-string word, an alias, a ** call.
    (home / ".codex/rules/clever.rules").write_text(
        'GH = "gh"\nprefix_rule(pattern=[GH, "api"], decision="allow")\nprefix_rule(pattern=["sleep", 5])\n'
        'allow = prefix_rule\nprefix_rule(["gh", "pr", "view"], **OPTIONS)\n')
    for folder in ("trusted/apps/x/.codex/rules", "trusted/node_modules/pkg/.codex/rules"):
        (home / folder).mkdir(parents=True)
        (home / folder / "nested.rules").write_text('prefix_rule(pattern=["gh", "api"])\n')  # node_modules: pruned
    failing, silent, passing = root / "failing-tool", root / "silent-tool", root / "passing-tool"
    failing.write_text("#!/bin/sh\necho 'failing-tool: planted' >&2\necho 'failing-tool: how to fix it:' >&2\nexit 1\n")
    silent.write_text("#!/bin/sh\necho boom >&2\nexit 3\n")
    passing.write_text("#!/bin/sh\nexit 0\n")
    for tool in (failing, silent, passing):
        tool.chmod(0o755)
    check_codex(home, failing, passing)
    (clean / ".codex").mkdir(parents=True)
    (clean / ".codex/config.toml").write_text("[desktop]\nexternal-agent-import-sync-enabled = false\n")
    check_codex(clean, passing, passing)
    check_codex(clean, silent, passing)  # a failure with no line of its own still shows
    check_codex(clean, root / "gone-tool", passing)  # a missing tool: FAIL
    check_codex(clean, root / "no-agent-tools" / "codex-rules", failing)  # no agent-tools at all: one WARN
    bare.mkdir()
    check_codex(bare, failing, failing)  # no ~/.codex: not checked at all
    settings, projects, agents = root / "settings.json", root / "transcripts", root / "agents"
    settings.write_text(json.dumps({"modelSettings": {"model-used": {}, "model-unused": {}, "model-listed": {},
                                                      "model-by-subagent": {}}}))
    (projects / "p/session/subagents").mkdir(parents=True)
    (projects / "p/now.jsonl").write_text('{"message":{"model":"model-used"}}\n')
    (projects / "p/session/subagents/agent.jsonl").write_text('{"message":{"model":"model-by-subagent"}}\n')
    old = projects / "p/old.jsonl"
    old.write_text('{"message":{"model":"model-unused"}}\n')
    os.utime(old, (0, 0))  # older than MODEL_DAYS: does not count
    os.symlink(projects / "p/gone.jsonl", projects / "p/dangling.jsonl")
    agents.mkdir()
    (agents / "pinned.md").write_text("---\nname: pinned\nmodel: sonnet\n---\nbody\n")
    (agents / "inherits.md").write_text("---\nname: inherits\nmodel: inherit\n---\nbody\n")
    (agents / "quoted.md").write_text('---\nname: quoted\nmodel: "inherit"\n---\nbody\n')
    (agents / "mentions.md").write_text("---\nname: mentions\n---\nmodel: sonnet, as text only\n")
    MODELS_OK_FILE = root / "models-ok.txt"
    MODELS_OK_FILE.write_text("model-listed\tplanted reason\n")
    check_models(settings, projects, agents, dt.date.today())


def selftest() -> int:
    """Each FAIL class must fire on a planted violation and stay quiet on its look-alike."""
    global OK_FILE, COMPLY, SIZE_FILE, MODELS_OK_FILE, CODEX_SKILLS_OK_FILE
    saved = OK_FILE, COMPLY, SIZE_FILE, MODELS_OK_FILE, CODEX_SKILLS_OK_FILE
    # Each pair reads one side wrong, so every shape on that side is one finding (the oracle pair: none).
    pairs = {("deny_all.py", "deaf.py"): len(PARITY) + len(PARITY_MENTIONS), ("oracle_guard.py", "oracle_gate.py"): 0,
             ("oracle_guard.py", "deaf.py"): len(PARITY), ("oracle_guard.py", "gate_all.py"): len(PARITY_MENTIONS),
             ("codex_oracle.py", "oracle_gate.py"): len(PARITY), ("deny_everything.py", "oracle_gate.py"): len(PARITY_MENTIONS),
             ("oracle_guard.py", "failing_gate.py"): 1, ("oracle_guard.py", "no_self_test.py"): 1,
             ("oracle_guard.py", "raising_self_test.py"): 1, ("oracle_guard.py", "unloadable.py"): 1,
             ("oracle_guard.py", "crashing_gate.py"): len(PARITY) + len(PARITY_MENTIONS),
             ("oracle_guard.py", "fail_line_gate.py"): 1}
    counts = []
    with tempfile.TemporaryDirectory(prefix="rules-check-selftest-", dir=CLAUDE / "state") as box:
        root, cite = Path(box), "~/" + str(Path(box).relative_to(HOME))
        memory = root / MEMORY_REL
        memory.mkdir(parents=True)
        (root / "has space").mkdir()
        (root / "tool").touch()
        hidden = sorted(p.parent.name for p in (CLAUDE / "skills").glob("*/SKILL.md"))[0]
        (root / "settings.local.json").write_text(json.dumps({"skillOverrides": {hidden: "user-invocable-only"}}))
        (root / "CLAUDE.md").write_text(
            f"| Load | When |\n|---|---|\n| `{hidden}` | hidden, row silent |\n"
            f"| `{hidden}` (user-invocable only) | hidden, row says so |\n| `no-such-skill-xyz` | missing |\n\n"
            f"Dead: {cite}/never-existed.md\n"
            f"~~an old plan lived at\n{cite}/struck-and-wrapped.md until deleted~~\n"
            f"Spaced: `{cite}/has space/`, command: `{cite}/tool --flag`, template: `{cite}/tool-<date>`\n"
            f"Suppressed: {cite}/kept-elsewhere/inside.md but not {cite}/kept-elsewhere-sibling.md\n"
            "Sized in bytes, not characters: \u2014\n")
        (memory / "MEMORY.md").write_text("- [Kept](kept.md) — fine\n- raw content line\n- [Gone](gone.md) — dead\n")
        (memory / "kept.md").write_text("kept\n")
        (memory / "unlisted.md").write_text("unlisted\n")
        (root / "ok.txt").write_text(f"{cite}/kept-elsewhere\tplanted suppression\n")
        rest = "".join(f"{name} = set()\n" for name in SHARED_TABLES if name not in ("WRAPPERS", "STDIN_SHELL"))
        rest += 'STDIN_SHELL = re.compile(r"sh")\n'
        rest += "def option(word):\n    return None\n\n\ndef handed_texts(name, args):\n    return []\n"
        (root / "guard.py").write_text('WRAPPERS = {"sudo", "watch", "if"}\n' + rest)
        (root / "target.py").write_text('WRAPPERS = {"sudo"}\nKEYWORDS = {"if"}\n' + rest)
        (root / "twin.py").write_text('WRAPPERS = {"sudo", "watch"}\nKEYWORDS = {"if"}\n' + rest)
        (root / "lacking.py").write_text('WRAPPERS = {"sudo", "watch"}\nKEYWORDS = {"if"}\n' + rest.replace("PACKAGE_RUNS = set()\n", ""))
        (root / "no_fn.py").write_text(('WRAPPERS = {"sudo", "watch"}\nKEYWORDS = {"if"}\n' + rest).split("def handed_texts")[0])
        (root / "drift.py").write_text('WRAPPERS = {"sudo", "watch"}\nKEYWORDS = {"if"}\n'
                                       + rest.replace("    return []\n", "    return [(args, None)]\n"))
        (root / "broken.py").write_text("WRAPPERS = {\n")
        (root / "deny_all.py").write_text("import json, sys\ndef judge(command):\n    if 'codex' in command:\n"
                                          "        print(json.dumps({'hookSpecificOutput': {'permissionDecision': 'deny'}}))\n"
                                          "        sys.exit(0)\n")
        passing = "def self_test():\n    return 0\n"
        (root / "deaf.py").write_text("def targets(raw):\n    return []\n" + passing)
        (root / "gate_all.py").write_text("def targets(raw):\n    return ['/repo']\n" + passing)
        (root / "crashing_gate.py").write_text("def targets(raw):\n    raise ValueError('planted')\n" + passing)
        (root / "unloadable.py").write_text("raise ImportError('planted')\n")
        (root / "deny_everything.py").write_text("import json, sys\ndef judge(command):\n"
                                                 "    print(json.dumps({'hookSpecificOutput': {'permissionDecision': 'deny'}}))\n"
                                                 "    sys.exit(0)\n")
        # An oracle pair that fires on exactly the PARITY shapes: the corpus must stay quiet on it.
        (root / "oracle_guard.py").write_text(
            f"import json, sys\nFIRE = {sorted({s.format(X=l) for s in PARITY for l in PARITY_LAUNCHES})!r}\n"
            "def judge(command):\n    if command in FIRE:\n"
            "        print(json.dumps({'hookSpecificOutput': {'permissionDecision': 'deny'}}))\n        sys.exit(0)\n")
        (root / "oracle_gate.py").write_text(
            f"import json\nFIRE = {sorted({s.format(X=PARITY_COMMIT) for s in PARITY})!r}\n"
            "def targets(raw):\n    return ['/repo'] if json.loads(raw)['tool_input']['command'] in FIRE else []\n")
        (root / "no_self_test.py").write_text((root / "oracle_gate.py").read_text())
        (root / "oracle_gate.py").write_text((root / "oracle_gate.py").read_text() + passing)
        (root / "raising_self_test.py").write_text((root / "oracle_gate.py").read_text()
                                                   + "def self_test():\n    raise RuntimeError('planted')\n")
        # The same oracle with only the first launch: the corpus must check every launch.
        (root / "codex_oracle.py").write_text(
            f"import json, sys\nFIRE = {sorted({s.format(X=PARITY_LAUNCHES[0]) for s in PARITY})!r}\n"
            "def judge(command):\n    if command in FIRE:\n"
            "        print(json.dumps({'hookSpecificOutput': {'permissionDecision': 'deny'}}))\n        sys.exit(0)\n")
        (root / "failing_gate.py").write_text((root / "oracle_gate.py").read_text()
                                              + "def self_test():\n    print('FAIL planted')\n    return 1\n")
        (root / "fail_line_gate.py").write_text((root / "oracle_gate.py").read_text()
                                                + "def self_test():\n    print('FAIL planted')\n    return 0\n")
        stale = root / "comply.py"
        stale.write_text(re.sub(r'("agent-launch-guard\.py": ")[0-9a-f]{64}', r"\g<1>" + "0" * 64, COMPLY.read_text()))
        OK_FILE, COMPLY = root / "ok.txt", stale
        try:
            findings.clear()
            check_dead_paths([root / "CLAUDE.md", *sorted(memory.glob("*.md"))], root)
            check_toolkit(root / "CLAUDE.md", root)
            check_memory_index(memory)
            planted = (root / "CLAUDE.md").stat().st_size
            # Over: FAIL; at the record: quiet; under: WARN; unreadable: FAIL; missing: FAIL, or WARN with no local/.
            whole = {"approved": "2026-12-03", "why": "selftest"}
            for record, content in ((root / "size-over.json", {**whole, "bytes": planted - 1}),
                                    (root / "size-at.json", {**whole, "bytes": planted}),
                                    (root / "size-under.json", {**whole, "bytes": planted + 1}),
                                    (root / "size-bad.json", {**whole, "bytes": "x"}),
                                    (root / "size-no-why.json", {"approved": "2026-12-03", "bytes": planted}),
                                    (root / "size-missing.json", None), (root / "no-local" / "size.json", None)):
                SIZE_FILE = record
                if content is not None:
                    SIZE_FILE.write_text(json.dumps(content))
                check_size(root / "CLAUDE.md")
            check_hooks()
            plant_codex_and_models(root)
            check_parsers(root / "guard.py", root / "target.py", parity=False)  # `watch` missing: one finding
            check_parsers(root / "guard.py", root / "twin.py", parity=False)  # the same tables: quiet
            check_parsers(root / "guard.py", root / "lacking.py", parity=False)  # a table absent: one finding
            check_parsers(root / "guard.py", root / "gone.py", parity=False)  # a hook missing: one finding
            check_parsers(root / "guard.py", root / "broken.py", parity=False)  # does not parse: one finding
            check_parsers(root / "guard.py", root / "drift.py", parity=False)  # handed_texts() differs: one finding
            check_parsers(root / "guard.py", root / "no_fn.py", parity=False)  # handed_texts() absent: one finding
            before = len(findings)
            for pair in pairs:
                start = len(findings)
                check_parity(root / pair[0], root / pair[1])
                counts.append(len(findings) - start)
            del findings[before:]
        finally:
            OK_FILE, COMPLY, SIZE_FILE, MODELS_OK_FILE, CODEX_SKILLS_OK_FILE = saved
        exact = sorted((level, kind, where.replace(str(root / "home"), "~"), message)
                       for level, kind, where, message in findings if kind in ("codex", "models"))
        got = [(kind, message.replace(cite, "~BOX")) for level, kind, _, message in findings
               if level == "FAIL" and kind not in ("codex", "models")]
        size_warns = [(where, message) for level, kind, where, message in findings if level == "WARN" and kind == "size"]
    want = [
        ("dead-path", "~BOX/never-existed.md"),
        ("dead-path", "~BOX/kept-elsewhere-sibling.md"),
        ("toolkit", f"`{hidden}` is user-invocable-only, so the model cannot load it; say so in the row"),
        ("toolkit", "`no-such-skill-xyz` is not an installed skill"),
        ("memory-index", "not a pointer: the index holds '- [Title](file.md) — hook' lines only"),
        ("memory-index", "points at missing gone.md"),
        ("memory-index", "memory file not listed in MEMORY.md"),
        ("size", f"{planted:,} bytes, over the {planted - 1:,} approved: merge or drop a rule to fit, "
                 f"or record the size the owner approves in size-over.json"),
        ("size", '"bytes" must be a whole number and "why" a reason: got \'x\', \'selftest\''),
        ("size", 'unreadable (KeyError: \'why\'): it holds {"bytes": <whole number>, "approved": "YYYY-MM-DD", '
                 '"why": "<the reason>"}'),
        ("size", "no approved CLAUDE.md size is recorded: growth goes unchecked"),
        ("parsers", "differs from guard.py (only the guard has ['watch']): change both"),
        ("parsers", "missing from lacking.py: both keep it"),
        ("parsers", "missing: the other hook's tables have nothing to be checked against"),
        ("parsers", "does not parse (SyntaxError)"),
        ("parsers", "differs from guard.py's: change both"),
        ("parsers", "missing from no_fn.py: both keep it"),
    ]
    hooks = [g for g in got if g[0] == "hooks"]
    got = [g for g in got if g[0] != "hooks"]
    bad = 0
    for item in want:
        if item not in got:
            print(f"FAIL  missed: {item}")
            bad += 1
    for item in got:
        if item not in want:
            print(f"FAIL  false finding: {item}")
            bad += 1
    want_warns = [("CLAUDE.md", f"{planted:,} bytes, under the {planted + 1:,} approved: lower the record in "
                                f"size-under.json to {planted}"),
                  ("size.json", "no approved CLAUDE.md size is recorded: growth goes unchecked")]
    if size_warns != want_warns:
        print(f"FAIL  size: the WARN branches gave {size_warns}, want {want_warns}")
        bad += 1
    if len(hooks) != 1:
        print(f"FAIL  hooks: a stale pin gave {len(hooks)} findings, want 1")
        bad += 1
    for item in sorted(set(exact) | set(EXACT)):
        if exact.count(item) != EXACT.count(item):
            print(f"FAIL  {item[1]} {item[0]}: {item[2]}: found {exact.count(item)} times, want {EXACT.count(item)}: {item[3]}")
            bad += 1
    for (guard, gate), want_count, count in zip(pairs, pairs.values(), counts):
        if count != want_count:
            print(f"FAIL  parsers: the corpus gave {count} findings on {guard} + {gate}, want {want_count}")
            bad += 1
    print(f"rules-check selftest: {'PASS' if not bad else f'{bad} failure(s)'}")
    return 1 if bad else 0


def check_all(root: Path) -> None:
    claude_md, memory = root / "CLAUDE.md", root / MEMORY_REL
    today = dt.date.today()

    check_dead_paths([claude_md, *sorted(memory.glob("*.md"))], root)
    check_hooks()
    check_toolkit(claude_md, root)
    check_local_overrides(root)
    check_size(claude_md)
    check_memory_index(memory)
    check_parsers()
    check_ledger(today)
    check_measured(claude_md, today)
    check_vendored()
    check_codex()
    check_models(CLAUDE / "settings.json", CLAUDE / "projects", AGENTS, today)


def main() -> None:
    ap = argparse.ArgumentParser(prog="rules-check", description=__doc__.split("\n\n")[0])
    ap.add_argument("--root", type=Path, default=CLAUDE, help="folder holding CLAUDE.md and the home memory")
    ap.add_argument("--selftest", action="store_true", help="prove every FAIL class still fires")
    ap.add_argument("--notify", action="store_true", help="also put a FAIL on the shell board (the daily timer)")
    args = ap.parse_args()
    if args.selftest:
        sys.exit(selftest())
    try:
        check_all(args.root.expanduser())
    except (Exception, SystemExit) as error:  # the daily timer must not fail silently: a crash goes on the board too
        if args.notify:
            text = str(error) if isinstance(error, SystemExit) else f"{type(error).__name__}: {error}"
            notify([("FAIL", "crashed", "rules-check", text)])
        raise
    ordered = sorted(findings, key=lambda f: (f[0] != "FAIL", f[1], f[2]))
    for level, kind, where, message in ordered:
        print(f"{level}  {kind:<12} {where}: {message}")
    fails = [f for f in ordered if f[0] == "FAIL"]
    print(f"rules-check: {len(fails)} FAIL, {len(findings) - len(fails)} WARN")
    if args.notify and fails:
        notify(fails)
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
