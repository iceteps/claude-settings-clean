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
the guard's own tables and code: rules-check fails when the tables, option() or
handed_texts() differ. A
directory known only when the command runs stays the one it runs from. Text it
cannot read (an unbalanced quote, a heredoc that never closes) falls back to a
line match over the WHOLE text, naming every `cd` / `-C` / `-D` / `--chdir` directory
too: it may gate too much, never too little.

Limits, each a directory known only when the text runs, so the commit is gated where
the text starts: keys typed into a tmux pane (send-keys) or a screen window run in
that pane's directory; a trap runs in the directory current when it fires (`trap ...
EXIT; cd /o` commits in /o); `find -execdir` runs in each match's directory;
systemd-run without --scope, -d or --working-directory runs in HOME (user) or /
(system); `sudo cd X` runs an external cd, read here as a real one. Two more gate too
much, never too little: a directory that does not exist when the hook runs (a cd that
will fail, a `%h` specifier, a repo the command itself creates) is gated where the text
starts, and a heredoc whose opener ends in a shell name is read as code, so a commit in
`ssh host bash <<EOF` or `echo sh <<EOF` runs the local bar. Not followed at all: tmux
commands other than new/split/respawn/run/send (if-shell, popup, pipe-pane), their
abbreviations and chained commands, parallel's value options before its command, and
parallel inputs run through `{1}` or `sh -c {}`.
The fallback matches text: `gi''t commit` slips past it, and a path such as
git/commitlint gates.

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
# How shell text runs a program. WRAPPERS through OPENER_REDIRECT are agent-launch-guard.py's own tables
# (its WRAPPERS also hold the KEYWORDS below): rules-check fails when the two files differ or the
# two read its corpus differently.
# Commands that run the next word as the command.
WRAPPERS = {"env", "nohup", "timeout", "exec", "command", "time", "nice", "ionice", "setsid", "stdbuf", "sudo",
            "npx", "pnpx", "bunx", "agent-scope", "run", "systemd-run", "xargs", "unbuffer", "script", "watch", "flock",
            "coproc", "busybox", "screen", "builtin", "doas", "chrt", "taskset"}
# Wrapper options that take a value, so the value is not mistaken for the program.
VALUE_OPTIONS = {
    "sudo": {"-u", "-g", "-h", "-p", "-C", "-r", "-t", "-T", "-U", "-D", "-R", "--user", "--group", "--host", "--prompt", "--chdir",
             "--chroot", "--close-from", "--command-timeout", "--other-user", "--role", "--type"},
    "doas": {"-u", "-C"},
    "env": {"-u", "-C", "-a", "--unset", "--chdir", "--argv0", "--env0-from"},
    "exec": {"-a"},
    "timeout": {"-k", "-s", "--kill-after", "--signal"},
    "time": {"-o", "-f", "--output", "--format"},
    "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "-n", "-p", "--class", "--classdata", "--pid"},
    "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"},
    # Not --eof, --replace or --max-lines: their value is optional, so it must be attached with "=".
    "xargs": {"-I", "-L", "-P", "-a", "-d", "-E", "-n", "-s", "--arg-file", "--delimiter", "--max-args", "--max-procs",
              "--max-chars", "--process-slot-var"},
    "chrt": {"-T", "-P", "-D", "--sched-runtime", "--sched-period", "--sched-deadline"},
    "systemd-run": {"-u", "-p", "-E", "-M", "-H", "--unit", "--property", "--setenv", "--machine", "--host",
                    "--working-directory", "--description", "--slice", "--uid", "--gid", "--nice", "--service-type",
                    "--on-active", "--on-boot", "--on-startup", "--on-unit-active", "--on-unit-inactive",
                    "--on-calendar", "--path-property", "--socket-property", "--timer-property", "-C", "--capsule",
                    "--expand-environment", "--root-directory", "--output", "--json", "--job-mode", "--background"},
    "npx": {"-p", "--package"},
    "watch": {"-n", "-q", "-s", "--interval", "--equexit", "--shotsdir"},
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
# Wrappers whose first plain word is their own: flock's lock file, taskset's mask (ff is a mask, not a
# program), script's log file, timeout's duration (.5 and inf too).
OWN_ARGUMENT = {"flock", "taskset", "script", "timeout"}
# `pnpm exec X`, `yarn dlx X`, `bun x X` run X as npx would.
PACKAGE_TOOLS = {"npm", "pnpm", "yarn", "bun"}
PACKAGE_RUNS = {"exec", "dlx", "x"}
# Programs that run text they are handed, where a bare name is too often a mere argument.
HANDED_TEXT = {"tmux", "parallel", "trap", "find"}
# tmux's own options before its command; -c's value is shell text tmux runs.
TMUX_GLOBAL = {"-c", "-f", "-L", "-S", "-T"}
# The tmux commands that run shell text, each with the options that take a value (tmux(1) 3.8): a flag in
# one is a value in another (split-window -f, new-window -S, send-keys -l), so each has its own.
TMUX_VALUES = {
    "new": {"-c", "-e", "-f", "-F", "-n", "-s", "-t", "-x", "-y"},
    "new-session": {"-c", "-e", "-f", "-F", "-n", "-s", "-t", "-x", "-y"},
    "neww": {"-c", "-e", "-F", "-n", "-t"},
    "new-window": {"-c", "-e", "-F", "-n", "-t"},
    "splitw": {"-B", "-c", "-e", "-F", "-l", "-m", "-p", "-R", "-s", "-S", "-t", "-T"},
    "split-window": {"-B", "-c", "-e", "-F", "-l", "-m", "-p", "-R", "-s", "-S", "-t", "-T"},
    "respawnw": {"-c", "-e", "-t"},
    "respawn-window": {"-c", "-e", "-t"},
    "respawnp": {"-c", "-e", "-t"},
    "respawn-pane": {"-c", "-e", "-t"},
    "run": {"-c", "-d", "-t"},
    "run-shell": {"-c", "-d", "-t"},
    "send": {"-c", "-N", "-t"},
    "send-keys": {"-c", "-N", "-t"},
}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "fish"}
# A heredoc opener whose command is a shell reading its script from stdin: the body is code.
STDIN_SHELL = re.compile(r"""(?:^|[;&|(\s"'])(?:\S*/)?(?:bash|sh|zsh|dash|ksh|fish)(?:\s+-\w*s\b.*|(?:\s+-(?![A-Za-z]*c)\S*)*)\s*$""")
# A redirection in that opener line, dropped first: `bash 2>/dev/null <<EOF` is read by bash, `cat > x/sh <<EOF` is not.
OPENER_REDIRECT = re.compile(r"\d*[<>]+&?\s*\S+")
# Wrapper options that set the directory the program runs in.
CHDIR_OPTIONS = {"env": {"-C", "--chdir"}, "sudo": {"-D", "--chdir"}, "systemd-run": {"--working-directory"}}
# Shell words that put a command after them: `if x; then git commit; fi` commits.
KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "{"}
DECLARERS = {"export", "declare", "local", "readonly", "typeset"}
# git's global options that take the next word as their value.
GIT_VALUE_OPTIONS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix"}
COMMITS = {"commit", "commit-tree"}
SUBST = "${__commit_target_%d__}"
SUBST_MARK = re.compile(r"\$\{__commit_target_(\d+)__\}")
HEREDOC = re.compile(r"<<-?[ \t]*(?:'([^'\n]*)'|\"([^\"\n]*)\"|\\?([^\s;&|<>()'\"`]+))")
ANSI_QUOTE_END = re.compile(r"(?:[^'\\]|\\.)*'", re.S)
FALLBACK_GIT = re.compile(r"(?:^|[\s(`])(?:\S*/)?git\b")
FALLBACK_DIRS = re.compile(r"(?:\b(?:cd|pushd)\s+|\s-[CD]\s*|\s--(?:chdir|working-directory)(?:=|\s+))(\"[^\"\n]*\"|'[^'\n]*'|[^\s;&|)]+)")
MAX_DEPTH = 3
DESCRIPTOR = re.compile(r"\d+(?=[<>])")
FD_MARK = "__commit_target_fd__"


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
        elif char.isdigit() and (index == 0 or text[index - 1] in " \t\n;&|(") and DESCRIPTOR.match(text, index):
            out.append(FD_MARK)  # 2>/dev/null: the descriptor of the redirection that follows
            index = DESCRIPTOR.match(text, index).end()
            continue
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
                end = text.find("\n", match.end())
                # The shell that reads the body opens the line (`bash <<EOF`) or follows it (`cat <<EOF | bash`).
                around = (opener[opener.rfind("\n") + 1:], text[match.end():size if end < 0 else end])
                shell = any(STDIN_SHELL.search(OPENER_REDIRECT.sub("", part.replace(FD_MARK, ""))) for part in around)
                pending.append((delimiter, match.group(0).startswith("<<-"), shell))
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


# Kept identical to agent-launch-guard.py's: rules-check (SHARED_FUNCTIONS) compares the code.
def option(word, values, code=()):
    """(the option, its attached value or None) when `word` takes a value by `values` or `code`, else None.

    getopt's rule: in a cluster such as -qc or -qcTEXT the first letter that takes a value takes the rest
    of the word, or the next word when nothing follows it; --name=value carries its own."""
    if word.startswith("--"):
        flag, equals, attached = word.partition("=")
        return (flag, attached if equals else None) if flag in values or flag in code else None
    for position, letter in enumerate(word[1:], 1):
        if f"-{letter}" in values or f"-{letter}" in code:
            return f"-{letter}", word[position + 1:] or None
    return None


# Kept identical to agent-launch-guard.py's: rules-check (SHARED_FUNCTIONS) compares the code.
def handed_texts(name, args):
    """The shell text a HANDED_TEXT program runs, as (text, the directory it starts in or None). Only these
    words count, so the program's other arguments stay mentions."""
    if name == "trap":
        args = args[1:] if args[:1] == ["--"] else args
        return [(args[0], None)] if args else []
    if name == "parallel":
        end = args.index(":::") if ":::" in args else len(args)
        template = [word for word in args[:end] if not word.startswith("-") and not word.isdigit()]
        if template in ([], ["{}"]):
            # No command of its own: each input is a command.
            return [(word, None) for word in args[end + 1:] if not word.startswith(":::")]
        return [(" ".join(args[:end]), None)]
    if name == "find":
        texts, current = [], None
        for word in args:
            if word in ("-exec", "-execdir", "-ok", "-okdir"):
                # Each starts its own text: the guard reads `\;` as a placeholder, so an open one ends here too.
                texts += [(shlex.join(current), None)] if current else []
                current = []
            elif current is None:
                continue
            elif word == ";" or (word == "+" and current[-1:] == ["{}"]):
                texts.append((shlex.join(current), None))
                current = None
            else:
                current.append(word)
        return texts + ([(shlex.join(current), None)] if current else [])
    # tmux: its own -c runs shell text; a command in TMUX_VALUES runs the rest, send-keys each word.
    texts, command, words, start, k = [], None, [], None, 0
    while k < len(args):
        word = args[k]
        if words:
            words.append(word)  # tmux reads no option after the command's first argument
        elif word.startswith("-") and len(word) > 1:
            found = option(word, TMUX_VALUES.get(command, ()) if command else TMUX_GLOBAL)
            if found:
                value = found[1]
                if value is None and k + 1 < len(args):
                    k += 1
                    value = args[k]
                if found[0] == "-c" and command is None:
                    texts.append((value or "", None))
                elif found[0] == "-c" and command not in ("send", "send-keys"):
                    start = value
        elif command is None:
            command = word
        else:
            words.append(word)
        k += 1
    if command not in TMUX_VALUES or not words:
        return texts
    if command in ("send", "send-keys"):
        return texts + [(word, None) for word in words]
    # One word is shell text tmux hands to sh -c; several run directly as a program and its arguments. Both
    # readings, because the lexer cannot tell tmux's own redirections (2>&1) from the command's words.
    return texts + [(text, start) for text in dict.fromkeys([" ".join(words), shlex.join(words) if len(words) > 1 else ""]) if text]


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
        elif word == FD_MARK:
            pass  # the descriptor of the redirection that follows (flatten() marked it)
        elif word.startswith("-"):
            # The option that takes a value: --name[=value], or the first such letter of a cluster (-iC DIR, -C/e).
            code = CODE_OPTIONS.get(wrapper, ())
            found = option(word, VALUE_OPTIONS.get(wrapper, ()), code)
            flag, value = found or (word, None)
            if found and value is None and i + 1 < len(command):
                value, i = command[i + 1], i + 1
            if flag in code:
                rest = command[i + 1:] if wrapper == "env" else []  # env -S's words come before its other operands
                return i, directory, " ".join([value or "", shlex.join(rest)])
            prop = value if wrapper == "systemd-run" and flag in ("-p", "--property") else ""
            if value and (flag in CHDIR_OPTIONS.get(wrapper, ()) or prop.startswith("WorkingDirectory=")):
                directory = resolve(directory, value.removeprefix("WorkingDirectory="), variables)
        elif ASSIGNMENT.match(word) or word in KEYWORDS:
            pass  # `time { git commit; }`, `coproc { ...; }`
        elif wrapper == "coproc" and command[i + 1:i + 2] == ["{"]:
            pass  # `coproc NAME { ...; }`: the name its braces run under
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
                # A mark from an outer reading (eval "$(...)" re-read here) was followed there already.
                if depth < MAX_DEPTH and int(number) < len(lifted):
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
                found += reread(code, variables, directory, depth)  # env -S "$x", watch "$x"
        elif i < len(command):
            name, args = os.path.basename(command[i]), command[i + 1:]
            program = expand(command[i], variables)
            if program != command[i] and VARIABLE.fullmatch(command[i]) and depth < MAX_DEPTH:
                # `$cmd args`: the variable's words run, and its arguments stay arguments.
                found += commits(" ".join([program, shlex.join(args)]), directory, depth + 1)
            elif name in ("cd", "pushd"):
                target = next((arg for arg in own_arguments(args) if not arg.startswith("-") or arg == "-"), "~")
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
                        found += reread(args[j + 1], variables, directory, depth)
                        break
            elif name == "eval" and depth < MAX_DEPTH:
                found += reread(" ".join(args), variables, directory, depth)
            elif name in PACKAGE_TOOLS and args[:1] and args[0] in PACKAGE_RUNS and depth < MAX_DEPTH:
                found += commits(shlex.join(["npx", *args[1:]]), directory, depth + 1)
            elif name in HANDED_TEXT and depth < MAX_DEPTH:
                found += handed(name, args, directory, depth, variables)
            elif name == "git":
                found += git_commit(own_arguments(args), directory, variables)
        for char in separator:
            if char == "(":
                subshells.append(here)
            elif char == ")" and subshells:
                here = subshells.pop()
    return found


def reread(code, variables, here, depth):
    """Commits in shell text a program runs: read with its variables expanded (the outer shell did, "$x") and as
    written (its own shell does, '$x'), because the lexer dropped the quotes and a value spliced in as text can
    hide what follows it (`t='#1'; script -qc 'echo $t; git commit' f` commits)."""
    return [directory for text in dict.fromkeys([expand(code, variables), code])
            for directory in commits(text, here, depth + 1)]


def own_arguments(args):
    """A program's own arguments: a redirection (its descriptor mark, operator and target) is the shell's."""
    own, k = [], 0
    while k < len(args):
        if set(args[k]) <= set("<>&") and ("<" in args[k] or ">" in args[k]):
            k += 2  # git 2>/dev/null commit, cd 2>/dev/null /o
            continue
        if args[k] != FD_MARK:
            own.append(args[k])
        k += 1
    return own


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


def handed(name, args, here, depth, variables):
    """Commits in the text a program runs later (handed_texts); it runs from `here`, or from the
    directory tmux is told to start it in, unless tmux expands that itself (#{pane_current_path})."""
    args = [expand(arg, variables) if VARIABLE.fullmatch(arg) else arg for arg in args]  # trap "$x", tmux new "$x"
    return [directory for text, start in handed_texts(name, args)
            for directory in commits(text, resolve(here, start, variables) if start and "#{" not in start else here,
                                     depth + 1)]


def fallback(text, cwd):
    """Unreadable text: any line with git ... commit gates, in cwd and in every directory the text names."""
    for line in text.split("\n"):
        for segment in re.split(r"[;&|]", line):
            git = FALLBACK_GIT.search(segment)
            if git and re.search(r"\bcommit\b", segment[git.end():]) and "--amend" not in segment:
                return [cwd] + [resolve(cwd, word.strip("'\""), {}) for word in FALLBACK_DIRS.findall(text)]
    return []


def targets(raw, live=False):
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
        if live and not os.path.isdir(directory):
            directory = cwd  # a gate skips a directory it cannot enter, so the commit would pass unread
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
    # Review 2026-12-03 (R1): option clusters and attached values, the crash, `env -`.
    ("env - HOME=/h PATH=/p git commit -m x", ["/repo"]),
    ('timeout 5 "" ; git commit -m x', ["/repo"]),
    ("env -iC /e git commit -m x", ["/e"]),
    ("env -C/e git commit -m x", ["/e"]),
    ("sudo -nD /s git commit -m x", ["/s"]),
    ("systemd-run --user -qp WorkingDirectory=/w git commit -m x", ["/w"]),
    ('sudo -D /s git commit -m "unbalanced', ["/repo", "/s"]),
    # The launch guard's reading, followed here too (rules-check runs the corpus through both).
    ("timeout .5 git commit -m x", ["/repo"]),
    ("timeout -k 5 inf git commit -m x", ["/repo"]),
    ("time { git commit -m x; }", ["/repo"]),
    ("coproc { git commit -m x; }", ["/repo"]),
    ("pnpm exec git commit -m x", ["/repo"]),
    ("npm exec -c 'git commit -m x'", ["/repo"]),
    ("bun x git commit -m x", ["/repo"]),
    ("bash -s -- arg <<'EOF'\ngit commit -m x\nEOF", ["/repo"]),
    ("sudo bash <<'EOF'\ngit commit -m x\nEOF", ["/repo"]),
    ("script -q -c'git commit -m x' /dev/null", ["/repo"]),
    ("watch -s /tmp/shots git commit -m x", ["/repo"]),
    ("env -a name git commit -m x", ["/repo"]),
    ("systemd-run --user --scope --job-mode replace git commit -m x", ["/repo"]),
    ("xargs --delimiter '\\n' git commit -m x", ["/repo"]),
    ("sudo --chroot / git commit -m x", ["/repo"]),
    ("tmux new -d -c /w 'git commit -m x'", ["/w"]),
    ("tmux -c 'git commit -m x'", ["/repo"]),
    ("tmux send-keys -t s -l 'git commit -m x'", ["/repo"]),
    ("tmux split-window -p 50 'git commit -m x'", ["/repo"]),
    ("tmux split-window -f 'git commit -m x'", ["/repo"]),
    ("trap -- 'git commit -m x' EXIT", ["/repo"]),
    ("parallel ::: 'git commit -m x'", ["/repo"]),
    ("parallel -j 2 {} ::: 'git commit -m x'", ["/repo"]),
    ("find . -name x -exec git commit -m y {} \\; -print", ["/repo"]),
    # A substitution an outer reading lifted, read again by eval or a shell: no crash.
    ('eval "$(ssh-agent -s)"', []),
    ('sh -c "$(printf hi)"; git commit -m x', ["/repo"]),
    ("A=1 timeout 5 > /tmp/o sh -c 'git commit -m x' | cat", ["/repo"]),
    ("x='git commit -m x'; eval \"$x\"", ["/repo"]),
    ("x='git commit -m x'; $x", ["/repo"]),
    ("x='git commit -m x'; bash -c \"$x\"", ["/repo"]),
    # R3 review, 2026-12-03: each line here was misread before it.
    ("find . -exec true \\; -exec git commit -m x \\;", ["/repo"]),
    ("tmux split-window -S bold 'git commit -m x'", ["/repo"]),
    ("tmux split-window -s default -c /w 'git commit -m x'", ["/w"]),
    ("tmux split-window -h -c '#{pane_current_path}' 'git commit -m x'", ["/repo"]),
    ("tmux new-window git -c user.name=x commit -m y", ["/repo"]),
    ("tmux new-window -d git -C /c commit -m x", ["/c"]),
    ("tmux respawnp -k git commit --amend --no-edit", []),
    ("taskset 2>/dev/null ff git commit -m x", ["/repo"]),
    ("flock 2>/dev/null /tmp/lk git commit -m x", ["/repo"]),
    ("x=printf; $x '%s\\n' 'a; git commit -m x'", []),
    ("env -S git commit -m x", ["/repo"]),
    ("cat <<'EOF' | bash\ngit commit -m x\nEOF", ["/repo"]),
    ("bash 2>/dev/null <<'EOF'\ngit commit -m x\nEOF", ["/repo"]),
    ("cat > deploy/sh <<'EOF'\ngit commit -m x\nEOF", []),
    ("coproc NAME { git commit -m x; }", ["/repo"]),
    # R5 review, 2026-12-03.
    ("tmux new-session -d -s w bash -c 'git commit -m x'", ["/repo"]),
    ("x='git commit -m x'; trap \"$x\" EXIT", ["/repo"]),
    ("x='git commit -m x'; script -qc \"$x\" /dev/null", ["/repo"]),
    ("git 2>/dev/null commit -m x", ["/repo"]),
    ("git -C /a 2>&1 commit -m x", ["/a"]),
    ("cd 2>/dev/null /o && git commit -m x", ["/o"]),
]


def gate_targets(raw):
    """The hook's reading, live: a directory that does not exist is gated where the text starts."""
    return targets(raw, live=True)


# rules-check's check_parity calls this by name: a nonzero return or a FAIL line is a parsers FAIL.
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
    missing = json.dumps({"tool_input": {"command": "cd /nonexistent/x && git commit -m x"}, "cwd": os.getcwd()})
    if gate_targets(missing) != [os.getcwd()]:
        failures += 1
        print("FAIL a directory that does not exist is gated where the text starts")
    print(f"commit_target self-test: {len(SELF_TEST) + 2 - failures} passed, {failures} failed")
    return 1 if failures else 0


def main():
    if sys.argv[1:] == ["--self-test"]:
        sys.exit(self_test())
    found = gate_targets(sys.stdin.read())
    if found:
        print("\n".join(found))


if __name__ == "__main__":
    main()
