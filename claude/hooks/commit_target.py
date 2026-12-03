#!/usr/bin/env -S python3 -I
"""Where a Bash tool call runs `git commit`: one directory per commit, nothing when there is none.

Reads a PreToolUse payload on stdin and prints the absolute directory each real
`git commit` (or `git commit-tree`, the WIP snapshot's plumbing commit: decisions.md
2026-11-28 17:19) in its command runs in, an --amend excepted. A commit gate asks
this instead of matching text, because both ways of matching text failed:
  - "git commit" matched in the raw JSON stopped at the first escaped quote, so
    a commit message written by a heredoc before the commit skipped the gate
    (2026-12-01, ~/.claude/hooks/pre-commit-verify.sh);
  - "git commit" matched in the decoded command fired on every command that only
    MENTIONED it (a grep, a log line, a heredoc body) and ran the whole bar each
    time: four 42-second runs in one MYAPP session (2026-12-01).
The shell text is read the way ~/.claude/hooks/agent-launch-guard.py reads it
(its `flatten`, reviewed over four rounds, D-021): quotes decide, a comment is
dropped, `$( )` and backticks run even inside double quotes, a heredoc body is
data unless a shell reads it. `cd` (scoped to its subshell), `git -C`, `bash -c`,
`eval`, wrappers (`sudo`, `systemd-run`, `script -c`, `watch` ...) and text handed
to a program to run (`trap`, `find -exec`, `parallel`, `tmux`) are followed, by
the guard's own tables: rules-check fails when the two files' tables differ. A
directory known only when the command runs stays the one it runs from. Text it
cannot read (an unbalanced quote, a heredoc that never closes) falls back to a
line match over the WHOLE text, naming every `cd` / `-C` directory too: it may
gate too much, never too little.

Copies of this file stay byte-identical: ~/.claude/hooks/commit_target.py (the
global commit hook) and scripts/hooks/commit_target.py in a repo whose own gate
uses it (MYAPP). Proof: `python3 -I commit_target.py --self-test`.
"""
import json
import os
import re
import shlex
import sys

ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
VARIABLE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
# How shell text runs a program. WRAPPERS through SHELLS are agent-launch-guard.py's own tables
# (its WRAPPERS also hold the KEYWORDS below): rules-check fails when the two files differ.
# Commands that run the next word as the command.
WRAPPERS = {"env", "nohup", "timeout", "exec", "command", "time", "nice", "ionice", "setsid", "stdbuf", "sudo",
            "npx", "pnpx", "bunx", "agent-scope", "run", "systemd-run", "xargs", "unbuffer", "script", "watch", "flock",
            "coproc", "busybox", "screen", "builtin", "doas", "chrt", "taskset"}
# Wrapper options that take a value, so the value is not mistaken for the program.
VALUE_OPTIONS = {
    "sudo": {"-u", "-g", "-h", "-p", "-C", "-r", "-t", "-T", "-U", "-D", "-R", "--user", "--group", "--host", "--prompt", "--chdir"},
    "doas": {"-u", "-C"},
    "env": {"-u", "-C", "--unset", "--chdir"},
    "exec": {"-a"},
    "timeout": {"-k", "-s", "--kill-after", "--signal"},
    "time": {"-o", "-f", "--output", "--format"},
    "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "-n", "-p", "--class", "--classdata", "--pid"},
    "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"},
    "xargs": {"-I", "-L", "-P", "-a", "-d", "-E", "-n", "-s"},
    "chrt": {"-T", "-P", "-D", "--sched-runtime", "--sched-period", "--sched-deadline"},
    "systemd-run": {"-u", "-p", "-E", "-M", "-H", "--unit", "--property", "--setenv", "--machine", "--host",
                    "--working-directory", "--description", "--slice", "--uid", "--gid", "--nice", "--service-type",
                    "--on-active", "--on-boot", "--on-startup", "--on-unit-active", "--on-unit-inactive",
                    "--on-calendar", "--path-property", "--socket-property", "--timer-property"},
    "npx": {"-p", "--package"},
    "watch": {"-n", "--interval"},
    "screen": {"-S", "-c", "-X", "-p", "-t", "-T", "-e", "-h", "-Logfile"},
    "flock": {"-w", "-E", "--wait", "--timeout", "--conflict-exit-code"},
    "script": {"-I", "-O", "-B", "-T", "-m", "-E", "-o", "--log-in", "--log-out", "--log-io", "--log-timing",
               "--logging-format", "--echo", "--output-limit"},
    # agent-scope run's own options; it limits resources and does not jail.
    "run": {"--name", "--mem", "--tasks"},
}
# Wrapper options whose value is itself shell text.
CODE_OPTIONS = {"env": {"-S", "--split-string"}, "script": {"-c", "--command"}, "flock": {"-c", "--command"},
                "npx": {"-c", "--call"}}
# Programs that run text they are handed, where a bare name is too often a mere argument.
HANDED_TEXT = {"tmux", "parallel", "trap", "find"}
TMUX_RUNS = {"new", "new-session", "neww", "new-window", "splitw", "split-window", "respawn-window", "respawn-pane", "send", "send-keys", "run", "run-shell"}
TMUX_VALUES = {"-s", "-n", "-c", "-t", "-x", "-y", "-e", "-F", "-l", "-f", "-L", "-S"}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "fish"}
ATTACHED_SPLIT = re.compile(r"(?:-[i0v]*S|--split-string=)(.+)", re.S)
# Wrapper options that set the directory the program runs in.
CHDIR_OPTIONS = {"env": {"-C", "--chdir"}, "sudo": {"-D", "--chdir"}, "systemd-run": {"--working-directory"}}
# Wrappers whose first plain word is their own: flock's lock file, taskset's mask, script's log file.
OWN_ARGUMENT = {"flock", "taskset", "script"}
# Shell words that put a command after them: `if x; then git commit; fi` commits.
KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "{"}
DECLARERS = {"export", "declare", "local", "readonly", "typeset"}
# git's global options that take the next word as their value.
GIT_VALUE_OPTIONS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix"}
COMMITS = {"commit", "commit-tree"}
SUBST = "${__commit_target_%d__}"
SUBST_MARK = re.compile(r"\$\{__commit_target_(\d+)__\}")
HEREDOC = re.compile(r"<<-?[ \t]*(?:'([^'\n]*)'|\"([^\"\n]*)\"|\\?([^\s;&|<>()'\"`]+))")
# A heredoc opener whose command is a shell reading its script from stdin: the body is code.
STDIN_SHELL = re.compile(r"(?:^|[;&|(])\s*(?:\S*/)?(?:bash|sh|zsh|dash|ksh|fish)(?:\s+-(?![A-Za-z]*c)\S*)*\s*$")
ANSI_QUOTE_END = re.compile(r"(?:[^'\\]|\\.)*'", re.S)
FALLBACK_GIT = re.compile(r"(?:^|[\s(`])(?:\S*/)?git\b")
FALLBACK_DIRS = re.compile(r"(?:\b(?:cd|pushd)|\s-C)\s+(\"[^\"\n]*\"|'[^'\n]*'|[^\s;&|)]+)")
MAX_DEPTH = 3


def closing(text, start):
    """Where the $( or ( opened just before start closes, or the end of the text."""
    depth = 1
    for index in range(start, len(text)):
        depth += {"(": 1, ")": -1}.get(text[index], 0)
        if depth == 0:
            return index
    return len(text)


def flatten(text):
    """(text shlex can read, code lifted out), or None when a heredoc never closes.

    Comments and heredoc bodies are dropped; a body a shell reads, `$( )` and backticks are lifted
    out as code and marked in place (double quotes do not protect them; single quotes do)."""
    out, lifted, pending = [], [], []
    index, quote, size = 0, None, len(text)

    def lift(code):
        lifted.append(code)
        return SUBST % (len(lifted) - 1)

    while index < size:
        char, pair = text[index], text[index:index + 2]
        if quote == "'":
            quote = None if char == "'" else quote
        elif char == "\\":
            out.append(text[index:index + 2])
            index += 2
            continue
        elif pair == "$(" and not text.startswith("$((", index):
            end = closing(text, index + 2)
            out.append(lift(text[index + 2:end]))
            index = end + 1
            continue
        elif char == "`":
            end = text.find("`", index + 1)
            end = size if end < 0 else end
            out.append(lift(text[index + 1:end]))
            index = end + 1
            continue
        elif quote == '"':
            quote = None if char == '"' else quote
        elif pair == "$'":
            found = ANSI_QUOTE_END.match(text, index + 2)
            out.append("_")
            index = found.end() if found else size
            continue
        elif char in "'\"":
            quote = char
        elif pair == "((" or text.startswith("$((", index):
            # Arithmetic: `<<` there is a shift, never a heredoc.
            start = index + (3 if char == "$" else 2)
            index = closing(text, start - 1) + 1
            out.append("_")
            continue
        elif char == "#" and (index == 0 or text[index - 1] in " \t\n;&|()"):
            found = text.find("\n", index)
            index = size if found < 0 else found
            continue
        elif text.startswith("<<<", index):
            out.append("<<<")
            index += 3
            continue
        elif pair == "<<":
            match = HEREDOC.match(text, index)
            if match:
                delimiter = next(group for group in match.groups() if group is not None).replace("\\", "")
                opener = "".join(out)
                opener = opener[opener.rfind("\n") + 1:]
                pending.append((delimiter, match.group(0).startswith("<<-"), bool(STDIN_SHELL.search(opener))))
                out.append(match.group(0))
                index = match.end()
                continue
        elif char == "\n" and pending:
            index += 1
            for delimiter, tabs_allowed, read_by_shell in pending:
                body = []
                while True:
                    if index >= size:
                        return None
                    end = text.find("\n", index)
                    end = size if end < 0 else end
                    line, index = text[index:end], end + 1
                    if (line.lstrip("\t") if tabs_allowed else line) == delimiter:
                        break
                    body.append(line)
                if read_by_shell:
                    out.append(" " + lift("\n".join(body)))
            pending = []
            out.append("\n")
            continue
        out.append(char)
        index += 1
    return None if pending else ("".join(out), lifted)


def words_of(text):
    """Shell words and operators; a line break ends a command like ';'. Raises ValueError on an unbalanced quote."""
    lexer = shlex.shlex(text.replace("\\\n", " ").replace("\n", " ; "), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""  # flatten() already dropped the comments, quote-aware
    return list(lexer)


def is_separator(word):
    """';', '&&', '||', '|', '&', '(' and ')': not a redirection such as '>&' or '&>'."""
    if not set(word) <= set("();<>|&"):
        return False
    return any(ch in word for ch in ";|()") or word in ("&", "&&")


def simple_commands(words):
    """(command, the separator after it); a command may be empty, as before `(`."""
    current = []
    for word in words:
        if is_separator(word):
            yield current, word
            current = []
        else:
            current.append(word)
    yield current, ""


def expand(word, variables):
    def value(match):
        name = match.group(1) or match.group(2)
        return variables.get(name, os.environ.get(name, match.group(0)))
    return os.path.expanduser(VARIABLE.sub(value, word))


def resolve(base, path, variables):
    expanded = expand(path, variables)
    if "$" in expanded or "`" in expanded:
        return base  # known only when the command runs: keep the directory it runs from
    return os.path.normpath(os.path.join(base, expanded))


def takes(table, wrapper, word):
    """Whether this option, alone or last in a cluster such as -qc, is listed for the wrapper."""
    options = table.get(wrapper, ())
    if word in options or word.startswith("--"):
        return word in options
    for position, letter in enumerate(word[1:], 1):
        if f"-{letter}" in options:
            return position == len(word) - 1
    return False


def unwrap(command, i, directory, variables):
    """(index of the program word, the directory it runs in, shell text run instead of a program or None).

    Steps past redirections, wrappers, their options and their own arguments, the way program() in
    agent-launch-guard.py does."""
    start, wrapper, own = i, None, False
    while i < len(command):
        word = command[i]
        if wrapper == "watch" and not word.startswith("-"):
            return i, directory, " ".join(command[i:])  # watch hands its words to `sh -c`
        if wrapper == "script" and word == "--":
            wrapper = None  # script [file] -- program
        elif set(word) <= set("<>&") and ("<" in word or ">" in word):
            i += 1  # a redirection and its target
        elif word.isdigit() and command[i + 1:i + 2] and command[i + 1].startswith(("<", ">")):
            pass  # the descriptor of the redirection that follows
        elif word.startswith("-"):
            option, _, value = word.partition("=")
            split = ATTACHED_SPLIT.fullmatch(word) if wrapper == "env" and len(word) > 2 and not word.endswith("S") else None
            if split:
                return i, directory, split[1]
            if option.startswith("--") and value and option in CODE_OPTIONS.get(wrapper, ()):
                return i, directory, value
            if takes(CODE_OPTIONS, wrapper, word):
                return i, directory, command[i + 1] if i + 1 < len(command) else ""
            # The option that takes a value: --name[=value], or the first such letter of a cluster (-iC DIR, -C/e).
            if option.startswith("--"):
                flag, attached = option, value
            else:
                k = next((k for k, c in enumerate(word[1:], 1) if f"-{c}" in VALUE_OPTIONS.get(wrapper, ())), 0)
                flag, attached = (f"-{word[k]}", word[k + 1:]) if k else (word, "")
            if attached:
                value = attached
            elif flag in VALUE_OPTIONS.get(wrapper, ()) and i + 1 < len(command):
                value, i = command[i + 1], i + 1
            else:
                value = ""
            prop = value if wrapper == "systemd-run" and flag in ("-p", "--property") else ""
            if value and (flag in CHDIR_OPTIONS.get(wrapper, ()) or prop.startswith("WorkingDirectory=")):
                directory = resolve(directory, value.removeprefix("WorkingDirectory="), variables)
        elif ASSIGNMENT.match(word):
            pass
        elif wrapper in OWN_ARGUMENT and not own:
            own = True
        elif wrapper == "script" or (word[:1].isdigit() and i > start):
            pass  # script runs only its -c text or what follows `--`; a number is a wrapper's argument
        elif os.path.basename(word) in WRAPPERS:
            wrapper, own = os.path.basename(word), False
        else:
            break
        i += 1
    return i, directory, None


def commits(text, cwd, depth=0):
    """The directories `text` runs `git commit` in, in order."""
    read = flatten(text)
    if read is None:
        return fallback(text, cwd)
    flat, lifted = read
    try:
        words = words_of(flat)
    except ValueError:
        return fallback(text, cwd)
    found, variables, here, previous, subshells, pushed = [], {}, cwd, cwd, [], []
    for command, separator in simple_commands(words):
        for word in command:
            for number in SUBST_MARK.findall(word):
                if depth < MAX_DEPTH:
                    found += commits(lifted[int(number)], here, depth + 1)
        i, assignments, directory = 0, {}, here
        while i < len(command) and ASSIGNMENT.match(command[i]):
            name, _, value = command[i].partition("=")
            assignments[name] = expand(value, variables)
            i += 1
        if command and i == len(command):  # only assignments: they last for the rest of the command
            variables.update(assignments)
        while i < len(command) and command[i] in KEYWORDS | {"function"}:
            i += 2 if command[i] == "function" else 1
        i, directory, code = unwrap(command, i, directory, variables)
        if code is not None:
            if depth < MAX_DEPTH:
                found += commits(code, directory, depth + 1)
        elif i < len(command):
            name, args = os.path.basename(command[i]), command[i + 1:]
            if name in ("cd", "pushd"):
                target = next((arg for arg in args if not arg.startswith("-") or arg == "-"), "~")
                if name == "pushd":
                    pushed.append(here)
                here, previous = (previous, here) if target == "-" else (resolve(here, target, variables), here)
            elif name == "popd" and pushed:
                here = pushed.pop()
            elif name in DECLARERS:
                for arg in args:
                    if ASSIGNMENT.match(arg):
                        key, _, value = arg.partition("=")
                        variables[key] = expand(value, variables)
            elif name in SHELLS and depth < MAX_DEPTH:
                for j, arg in enumerate(args[:-1]):
                    if arg == "<<<" or (arg.startswith("-") and not arg.startswith("--") and "c" in arg):
                        found += commits(args[j + 1], directory, depth + 1)
                        break
            elif name == "eval" and depth < MAX_DEPTH:
                found += commits(" ".join(args), directory, depth + 1)
            elif name in HANDED_TEXT and depth < MAX_DEPTH:
                found += handed(name, args, directory, depth)
            elif name == "git":
                found += git_commit(args, directory, variables)
        for char in separator:
            if char == "(":
                subshells.append(here)
            elif char == ")" and subshells:
                here = subshells.pop()
    return found


def git_commit(args, here, variables):
    directory, k = here, 0
    while k < len(args) and args[k].startswith("-"):
        option = args[k]
        if option in GIT_VALUE_OPTIONS and k + 1 < len(args):
            if option == "-C":
                directory = resolve(directory, args[k + 1], variables)
            elif option == "--work-tree":
                directory = resolve(here, args[k + 1], variables)
            k += 2
            continue
        if option.startswith("--work-tree="):
            directory = resolve(here, option.partition("=")[2], variables)
        k += 1
    if k < len(args) and args[k] in COMMITS and "--amend" not in args[k + 1:]:
        return [directory]
    return []


def handed(name, args, here, depth):
    """Commits in the text a program runs later. Only the words each program runs count, so its other
    arguments stay mentions (handed() in agent-launch-guard.py); that text runs from `here`."""
    if name == "trap":
        texts = args[:1]
    elif name == "parallel":
        texts = [" ".join(args[:args.index(":::")] if ":::" in args else args)]
    elif name == "find":
        texts = [shlex.join(args[k + 1:]) for k, arg in enumerate(args) if arg in ("-exec", "-execdir", "-ok", "-okdir")]
    else:  # tmux
        words, k = [], 0
        while k < len(args):
            if args[k].startswith("-"):
                k += 2 if takes({"tmux": TMUX_VALUES}, "tmux", args[k]) else 1
            else:
                words.append(args[k])
                k += 1
        if not words or words[0] not in TMUX_RUNS:
            return []
        texts = words[1:] if words[0] in ("send", "send-keys") else [" ".join(words[1:])]
    return [directory for text in texts for directory in commits(text, here, depth + 1)]


def fallback(text, cwd):
    """Unreadable text: any line with git ... commit gates, in cwd and in every directory the text names."""
    for line in text.split("\n"):
        for segment in re.split(r"[;&|]", line):
            git = FALLBACK_GIT.search(segment)
            if git and re.search(r"\bcommit\b", segment[git.end():]) and "--amend" not in segment:
                return [cwd] + [resolve(cwd, word.strip("'\""), {}) for word in FALLBACK_DIRS.findall(text)]
    return []


def targets(raw):
    try:
        payload = json.loads(raw)
        command = (payload.get("tool_input") or {}).get("command", "")
        cwd = payload.get("cwd") or os.getcwd()
    except (ValueError, AttributeError):
        command, cwd = raw, os.getcwd()
    if not isinstance(command, str):
        return []
    unique = []
    for directory in commits(command, cwd):
        if directory not in unique:
            unique.append(directory)
    return unique


SELF_TEST = [
    # (command, expected directories, run from /repo)
    ('git commit -m "fix"', ["/repo"]),
    ("cat > m <<'EOF'\nretire \"x\"\nEOF\ngit add -u && git commit -q -F m", ["/repo"]),
    ("git commit --amend --no-edit", []),
    ('echo "git commit"', []),
    ("grep -n 'git commit' notes.md", []),
    ("cat >> log <<EOF\nthen git commit it\nEOF", []),
    ("cat >> log <<EOF\ngit commit -m inside\nEOF", []),
    ("if true; then git commit -m x; fi", ["/repo"]),
    ("for f in a; do git commit -m $f; done", ["/repo"]),
    ("! git commit -m x", ["/repo"]),
    ("{ git commit -m x; }", ["/repo"]),
    ("cat >> log <<-EOF\n\tgit commit\n\tEOF\ngit commit -m x", ["/repo"]),
    ("cd /other && git commit -m x", ["/other"]),
    ('cd "/a b" && git commit -m x', ["/a b"]),
    ("git -C sub commit -m x", ["/repo/sub"]),
    ('bash -c "cd /x && git commit -m y"', ["/x"]),
    ("GIT_AUTHOR_NAME=me git commit -m x", ["/repo"]),
    ("/usr/bin/git commit -m x", ["/repo"]),
    ("git log --grep commit", []),
    ("SP=/tmp/s && cd $SP && git commit -F m", ["/tmp/s"]),
    ("# commit it\ngit commit -m x", ["/repo"]),
    ("git status; git commit -am wip", ["/repo"]),
    ('case "$cmd" in *"git commit"*) echo y;; esac', []),
    ("echo don't && git commit -m x", ["/repo"]),
    ("git -C /a commit -m x && git -C /b commit -m y", ["/a", "/b"]),
    ('cat <<< "x" && git commit -m y', ["/repo"]),
    ("git -c user.name=x commit -m y", ["/repo"]),
    ("timeout 600 git commit -m x", ["/repo"]),
    ("git commit -F m > log 2>&1; echo done", ["/repo"]),
    ("(cd /sub && git commit -m x)", ["/sub"]),
    ("eval 'git commit -m x'", ["/repo"]),
    ("git add -A", []),
    # 2026-12-01 review: each of these let a real commit through, or gated the wrong repo
    ("git commit-tree abc -m wip", ["/repo"]),
    ('grep -n "<<EOF" notes\ngit commit -m x', ["/repo"]),
    ("x=$((1<<bits))\ngit commit -m x", ["/repo"]),
    ("cat > msg <<END-MSG\nfix\nEND-MSG\ngit commit -F msg", ["/repo"]),
    ("grep -n \"<<'EOF'\" f\ngit commit -m \"$(cat <<'EOF'\nfix\nEOF\n)\"", ["/repo"]),
    ("# what's staged\ncd /other && git commit -m x", ["/other"]),
    ("# Don't\ngit commit -m x\necho it\\'s", ["/repo"]),
    ("(cd /tmp && ls) && git commit -m x", ["/repo"]),
    ("n=$(cd /tmp && ls) && git commit -m x", ["/repo"]),
    ('git -C "$(git rev-parse --show-toplevel)" commit -m x', ["/repo"]),
    ("export R=/other; cd $R && git commit -m x", ["/other"]),
    ('out="$(git commit -m x 2>&1)"', ["/repo"]),
    ("echo `git commit -m x`", ["/repo"]),
    ("bash <<'EOF'\ngit commit -m x\nEOF", ["/repo"]),
    ('bash <<< "git commit -m x"', ["/repo"]),
    ("echo x | xargs git commit -m", ["/repo"]),
    ("sudo -u me git commit -m x", ["/repo"]),
    ("flock /tmp/l git commit -m x", ["/repo"]),
    ("cd /other && git commit -m $'don\\'t'", ["/other"]),
    ("cat >> log <<\\EOF\ngit commit -m inside\nEOF", []),
    ("npm run verify  # then: git add -A && git commit -m x", []),
    ("unbalanced 'quote\ncd /other && git commit -m x", ["/repo", "/other"]),
    ('cat <<< "x"\ngit commit -m y', ["/repo"]),
    ("git --work-tree=/w commit -m x", ["/w"]),
    ("git --work-tree /w commit -m x", ["/w"]),
    ("cat <<EOF\nbody never closed\ngit commit -m x", ["/repo"]),
    # 2026-12-03 review: wrappers and handed text the launch guard follows and this did not
    ("systemd-run --user --scope git commit -m x", ["/repo"]),
    ("systemd-run --user -d git commit -m x", ["/repo"]),
    ("systemd-run --user --description 'nightly wip' git commit -m x", ["/repo"]),
    ("systemd-run --user --working-directory=/w git commit -m x", ["/w"]),
    ("systemd-run --user --working-directory /w git commit -m x", ["/w"]),
    ("systemd-run --user -p WorkingDirectory=/w git commit -m x", ["/w"]),
    ("systemd-run --user --property=WorkingDirectory=/w git commit -m x", ["/w"]),
    ("script -qc 'git commit -m x' /dev/null", ["/repo"]),
    ("script -q /dev/null -c 'cd /o && git commit -m x'", ["/o"]),
    ("script --command='git commit -m x' /dev/null", ["/repo"]),
    ("script -q /dev/null -- git commit -m x", ["/repo"]),
    ("script -c ls /tmp/git", []),
    ("watch git commit -m x", ["/repo"]),
    ("watch -n 5 'git commit -m x'", ["/repo"]),
    ("watch -n 5 git status", []),
    ("flock /tmp/l -c 'git commit -m x'", ["/repo"]),
    ("flock --command='git commit -m x' /tmp/l", ["/repo"]),
    ("env -S 'git commit -m x'", ["/repo"]),
    ("env -S'git commit -m x'", ["/repo"]),
    ("env -C /e git commit -m x", ["/e"]),
    ("env --chdir=/e git commit -m x", ["/e"]),
    ("sudo -D /s git commit -m x", ["/s"]),
    ("sudo -iu me git commit -m x", ["/repo"]),
    ("taskset 03 git commit -m x", ["/repo"]),
    ("taskset ff git commit -m x", ["/repo"]),
    ("taskset -c 0-3 git commit -m x", ["/repo"]),
    ("taskset -p 700", []),
    ("chrt -f 10 git commit -m x", ["/repo"]),
    ("screen -dmS s git commit -m x", ["/repo"]),
    ("agent-scope run --name b --mem 8G -- git commit -m x", ["/repo"]),
    ("npx -c 'git commit -m x'", ["/repo"]),
    ("busybox sh -c 'git commit -m x'", ["/repo"]),
    ("fish -c 'git commit -m x'", ["/repo"]),
    ("2>/dev/null git commit -m x", ["/repo"]),
    ("> /tmp/o git commit -m x", ["/repo"]),
    ("exec 3>&1; git commit -m x", ["/repo"]),
    ("trap 'git commit -m x' EXIT", ["/repo"]),
    ("trap 'echo git commit failed' ERR", []),
    ("find . -name '*.md' -exec git commit -m x {} +", ["/repo"]),
    ("find . -exec sh -c 'cd /f && git commit -m x' \\;", ["/f"]),
    ("find . -name '*.md' -exec grep -l 'git commit' {} +", []),
    ("parallel -j4 git commit -m {} ::: a", ["/repo"]),
    ("parallel grep 'git commit' ::: a b", []),
    ("tmux send-keys 'git commit -m x' Enter", ["/repo"]),
    ("tmux new -d 'git commit -m x'", ["/repo"]),
    ("tmux display-message 'git commit done'", []),
]


def self_test():
    failures = 0
    for command, expected in SELF_TEST:
        got = targets(json.dumps({"tool_input": {"command": command}, "cwd": "/repo"}))
        if got != expected:
            failures += 1
            print(f"FAIL {command!r}: expected {expected}, got {got}")
    if targets("not json; git commit -m x") != [os.getcwd()]:
        failures += 1
        print("FAIL a payload that is not JSON is read as the command itself")
    print(f"commit_target self-test: {len(SELF_TEST) + 1 - failures} passed, {failures} failed")
    return 1 if failures else 0


def main():
    if sys.argv[1:] == ["--self-test"]:
        sys.exit(self_test())
    found = targets(sys.stdin.read())
    if found:
        print("\n".join(found))


if __name__ == "__main__":
    main()
