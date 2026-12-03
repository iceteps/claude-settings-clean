#!/usr/bin/env python3
"""Rule merge check: when a rule goes in, ask whether an older one can be merged
or dropped (owner, 2026-12-03: "we should also set a hook that When a rule goes
in, ask whether an older one can be merged or dropped").

After a Write, Edit or MultiEdit adds a rule, this puts the question to the agent,
to be answered in its report to the owner, together with the two questions the
2026-12-03 rules lessons ask at the same moment: which existing rule the new one
touches and which wins, and how far it reaches. The owner approves the rule and
any merge or drop. The edit has already happened, so this never blocks anything.

What counts as a rule going in:
- a rule file grows by at least MIN_RULE_BYTES, or gains a bold bullet title
  ("- **"), the shape every rule in ~/.claude/CLAUDE.md takes. A rule file is
  every place Claude Code loads instructions from: a file named CLAUDE.md,
  CLAUDE.local.md or AGENTS.md, and any .md under a .claude/rules/ folder;
- a memory file (~/.claude/projects/<bucket>/memory/*.md, not the MEMORY.md
  index) that holds `type: feedback` is created, or grows the same way. A memory
  binds only sessions started in its bucket's folder, so it gets the reach
  question first.
MIN_RULE_BYTES is derived: the shortest rule in ~/.claude/CLAUDE.md on 2026-12-03
("No emojis. Anywhere.", 117 bytes). A rewording or a typo fix adds less; a status
note that long asks too.

Reads only the hook input: tool_input, and tool_response's originalFile when
Claude Code passes it (without it, a Write counts as all new text). Never the disk.
Any other file is left before its text is read, so a large write costs nothing.
An error is reported to the agent with the question, never swallowed.
Not covered: rules written through Bash, rule files with other names (an @-import),
a memory Edit when Claude Code passes no originalFile (its remote path), and a memory
whose only change is its type becoming feedback.
Disable: remove its PostToolUse entry from ~/.claude/settings.json.
"""
import json
import re
import sys
from pathlib import PurePosixPath

WRITERS = {"Write", "Edit", "MultiEdit"}
RULE_FILES = {"CLAUDE.md", "CLAUDE.local.md", "AGENTS.md"}
MIN_RULE_BYTES = 117
RULE_TITLE = re.compile(r"^[ \t]*- \*\*", re.MULTILINE)
FEEDBACK = re.compile(r"^[ \t]*type:\s*feedback\s*$", re.MULTILINE)

RULES_ASK = ("Before you report, answer for the owner in one item: which older rule can be "
             "merged into it or dropped (quote its first words, or say none and why); which "
             "existing rule it touches and which one wins; and its reach (~/.claude/CLAUDE.md "
             "and ~/.claude/rules/ bind every project; any other rule file binds the sessions "
             "started in its project folder or below it, so one in ~ or another parent folder "
             "binds every project under it). The owner approves the rule and any merge or drop.")
MEMORY_ASK = ("A memory binds only sessions started in its bucket's folder ({bucket}). Before you "
              "report, answer for the owner in one item: should this rule bind every project "
              "(then it belongs in ~/.claude/CLAUDE.md, with the owner's yes); which existing "
              "rule or memory it touches and which one wins; and which older rule or memory can "
              "be merged into it or dropped. The owner approves the rule and any merge or drop.")


def say(text: str) -> None:
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PostToolUse", "additionalContext": f"rule-merge-check: {text}"}}))
    sys.exit(0)


def size(text) -> int:
    return len(text.encode()) if isinstance(text, str) else 0


def change(tool: str, args: dict, original) -> tuple[str, str]:
    """The text the call removed and the text it added; a Write replaces the whole file.
    A replace_all edit counts once per occurrence in the original (approximate for
    MultiEdit, whose later edits see the earlier ones)."""
    if tool == "Write":
        return (original if isinstance(original, str) else ""), args.get("content") or ""
    removed, added = [], []
    for edit in (args.get("edits") or []) if tool == "MultiEdit" else [args]:
        old, new = edit.get("old_string") or "", edit.get("new_string") or ""
        times = 1
        if edit.get("replace_all") and old and isinstance(original, str):
            times = max(original.count(old), 1)
        removed.append(old * times)
        added.append(new * times)
    return "".join(removed), "".join(added)


def is_rule_file(path: PurePosixPath) -> bool:
    folders = path.parts[:-1]
    return path.name in RULE_FILES or (path.suffix == ".md" and any(
        pair == (".claude", "rules") for pair in zip(folders, folders[1:])))


def is_memory(path: PurePosixPath) -> bool:
    parts = path.parts
    return (len(parts) >= 5 and parts[-2] == "memory" and parts[-4] == "projects"
            and parts[-5] == ".claude" and path.suffix == ".md" and path.name != "MEMORY.md")


def check(payload: dict) -> None:
    tool = payload.get("tool_name")
    if tool not in WRITERS:
        return
    args = payload.get("tool_input") or {}
    path = PurePosixPath(args.get("file_path") or "")
    rule_file, memory = is_rule_file(path), is_memory(path)
    if not (rule_file or memory):
        return
    response = payload.get("tool_response")
    original = response.get("originalFile") if isinstance(response, dict) else None
    removed, added = change(tool, args, original)
    grew = size(added) - size(removed)
    titles = len(RULE_TITLE.findall(added)) - len(RULE_TITLE.findall(removed))
    rule_sized = grew >= MIN_RULE_BYTES or titles > 0
    if rule_file and rule_sized:
        now = f", now {size(original) + grew:,} bytes" if isinstance(original, str) else ""
        say(f"a rule went into {path} ({grew:+,} bytes{now}). {RULES_ASK}")
    if memory:
        after = added if tool == "Write" else (original if isinstance(original, str) else "") + added
        created = tool == "Write" and not isinstance(original, str)
        if FEEDBACK.search(after) and (created or rule_sized):
            say(f"{path.name} is a feedback memory, which is a rule. "
                + MEMORY_ASK.format(bucket=path.parts[-3]))


def main() -> None:
    try:
        check(json.load(sys.stdin))
    except SystemExit:
        raise
    except Exception as exc:  # a crashed check must not hide a rule going in
        say(f"could not check this edit ({type(exc).__name__}: {exc}). If it added a rule, "
            "ask the merge-or-drop question yourself: which older rule can be merged into it "
            "or dropped.")


FEEDBACK_HEAD = "---\nname: x\nmetadata:\n  type: feedback\n---\n"
MEMORY = "/h/.claude/projects/-home-x/memory/"
# (expected, tool, path, tool_input, tool_response); "ask" means the full question is put.
SELFTEST = [
    ("ask", "Edit", "/h/.claude/CLAUDE.md", {"old_string": "a", "new_string": "a\n- **Short.** Do it.\n"}, None),
    ("ask", "Edit", "/p/MYAPP/CLAUDE.md", {"old_string": "a", "new_string": "a" + "y" * 130}, None),
    ("quiet", "Edit", "/h/.claude/CLAUDE.md", {"old_string": "old words", "new_string": "new wording"}, None),
    ("quiet", "Edit", "/h/.claude/CLAUDE.md", {"old_string": "z" * 300, "new_string": "z"}, None),
    ("quiet", "Edit", "/p/README.md", {"old_string": "a", "new_string": "a" + "y" * 500}, None),
    ("ask", "Write", "/p/new/CLAUDE.md", {"content": "# Rules\n" + "y" * 200}, {"type": "create", "originalFile": None}),
    ("quiet", "Write", "/p/CLAUDE.md", {"content": "same size text"}, {"type": "update", "originalFile": "same size txt!"}),
    ("ask", "MultiEdit", "/p/.claude/CLAUDE.md", {"edits": [{"old_string": "a", "new_string": "a" + "y" * 70},
                                                            {"old_string": "b", "new_string": "b" + "y" * 70}]}, None),
    ("ask", "Edit", "/h/.claude/CLAUDE.md", {"old_string": "x", "new_string": "y" * 60, "replace_all": True},
     {"originalFile": "x x x"}),
    ("ask", "Edit", "/p/AGENTS.md", {"old_string": "a", "new_string": "a\n- **Rule.** x\n"}, {"originalFile": "a"}),
    ("ask", "Write", MEMORY + "feedback_new.md", {"content": FEEDBACK_HEAD + "rule"}, {"type": "create", "originalFile": None}),
    ("quiet", "Write", MEMORY + "project_x.md", {"content": "---\nmetadata:\n  type: project\n---\n" + "y" * 300},
     {"type": "create", "originalFile": None}),
    ("quiet", "Edit", MEMORY + "MEMORY.md", {"old_string": "a", "new_string": "a" + "y" * 300}, {"originalFile": "a"}),
    ("ask", "Edit", MEMORY + "feedback_old.md", {"old_string": "end", "new_string": "end\nUpdate: " + "y" * 150},
     {"originalFile": FEEDBACK_HEAD + "end"}),
    ("quiet", "Edit", MEMORY + "feedback_old.md", {"old_string": "teh", "new_string": "the"},
     {"originalFile": FEEDBACK_HEAD + "teh"}),
    ("quiet", "Read", "/h/.claude/CLAUDE.md", {}, None),
    ("ask", "Edit", "/p/CLAUDE.local.md", {"old_string": "a", "new_string": "a\n- **Mine.** x\n"}, {"originalFile": "a"}),
    ("ask", "Write", "/h/.claude/rules/style/units.md", {"content": "- **Say the unit.** x\n"}, {"type": "create", "originalFile": None}),
    ("quiet", "Write", "/p/docs/rules/units.md", {"content": "- **Say the unit.** x\n"}, {"type": "create", "originalFile": None}),
    ("ask", "Edit", "/p/CLAUDE.md", {"old_string": "a", "new_string": "a" + "y" * 117}, {"originalFile": "a"}),
    ("quiet", "Edit", "/p/CLAUDE.md", {"old_string": "a", "new_string": "a" + "y" * 116}, {"originalFile": "a"}),
    ("quiet", "Write", MEMORY + "MEMORY.md", {"content": FEEDBACK_HEAD + "y" * 200}, {"type": "create", "originalFile": None}),
    ("quiet", "Write", "/p/notes.txt", {"content": "\ud800"}, {"type": "create", "originalFile": None}),
    ("quiet", "Write", "/p/app/projects/b/memory/feedback_a.md", {"content": FEEDBACK_HEAD + "rule"}, {"type": "create", "originalFile": None}),
    ("quiet", "Write", "/h/.claude/plans/b/memory/feedback_a.md", {"content": FEEDBACK_HEAD + "rule"}, {"type": "create", "originalFile": None}),
]
# Every word a full question carries; a crashed check ("crash") carries the first two.
QUESTION = ("merged", "dropped", "wins", "bind")


def selftest() -> None:
    import io
    from contextlib import redirect_stdout
    cases = [(want, json.dumps({"tool_name": tool, "tool_input": {"file_path": path, **args},
                                "tool_response": response}), f"{tool} {path}")
             for want, tool, path, args, response in SELFTEST]
    cases += [("crash", "[]", "a payload that is not an object"), ("crash", "", "an empty payload")]
    bad = 0
    for want, stdin, label in cases:
        sys.stdin = io.StringIO(stdin)
        out = io.StringIO()
        with redirect_stdout(out):
            try:
                main()
            except SystemExit:
                pass
        got = "quiet"
        if out.getvalue():
            spec = json.loads(out.getvalue())["hookSpecificOutput"]
            text = spec["additionalContext"]
            got = "crash" if "could not check" in text else "ask"
            words = QUESTION[:2] if got == "crash" else QUESTION
            if (spec["hookEventName"] != "PostToolUse" or not text.startswith("rule-merge-check: ")
                    or not all(word in text for word in words)):
                got = "malformed"
        if got != want:
            bad += 1
            print(f"FAIL  want {want}, got {got}: {label}")
    print(f"rule-merge-check selftest: {len(cases) - bad}/{len(cases)}")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    selftest() if sys.argv[1:] == ["--selftest"] else main()
