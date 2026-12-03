#!/usr/bin/env -S python3 -I
"""Agent launch guard: an agent's shell may not start Codex, or Claude headless, by hand.

The owner's rules reached OpenAI because an agent ran an ad-hoc Codex probe: ~/.codex/AGENTS.md told
it to read them and an approve-all script let it. Deliberate routes keep working:
a project's `npm run` is that project's own, and
information commands are harmless. The owner's own `! codex ...` never passes through this hook.

It reads the command line, nested shell text (`bash -c`, `eval`, `env -S`, `$(...)`, backticks, a heredoc fed to a
shell), one variable assignment and one level of script. Not airtight, and these are examples, not a full list:
`./script` run directly, `echo ... | bash`, `awk` and shell text inside another language's strings, an unquoted
heredoc's substitutions, a name built at run time, a variable inside a longer word (`bash -c "true; $x"`, which
the commit gate reads), a runner module's option that takes a value and is missing from RUNNER_VALUES
(`-m coverage run --rcfile rc x.py`), an interpreter option missing from its value table
(`node --cpu-prof-dir /p x.js`), perl's -E, perl or ruby code after a digit switch, attached or as the next word
(`perl -0777ne'...'`, never judged), a here-string to an interpreter that is not a shell (`python3 <<< "..."`), a
python package or a module inside one run with -m (`-m src.app.cli`), a module run by its name or found by
discovery (`-m unittest test_probe`, a bare `-m unittest` or `-m pytest`, `-m pytest -p probe`,
`-m inspect probe`, `-m runpy probe`, `-m trace -t --module probe`, `-m uvicorn app:app`, unittest's
`discover -s probe`, an attached or globbed `discover -p` (`-pprobe.py`, `-p 'probe*'`)), doctest's .py word that
names a package (`-m doctest pkg.py` imports pkg, `pkg.mod.py` imports pkg and pkg.mod), pydoc's `-w DIR/`, which
imports by name each module DIR holds (a same-named file here first), a script that runs its argument
(`python3 runner.py x.py`, `python3 - x.py < runner.py`), code a module takes as text (`-m timeit '...'`), any
file but the first of a module off DATA_MODULES, a relative name after a `cd` or `env -C` in the same command
(`cd d && python3 x.py` reads x.py from the hook's own folder), a descriptor opened by an earlier command
(`exec 3<x; python3 <&3`), a relative path to a descriptor once the hook's own folder is gone
(`python3 ../../dev/stdin <x.py`), `&>` (`python3 &>log <x.py` is cut at the &), pdb's --command, pdb's -c after
its script (`-m pdb x.py -c '...'`), pdb's stdin once its -m names another runner
(`-m pdb -m cProfile x.py < cmds`), a here-string on a numbered descriptor (`bash 0<<<"..."`), tmux commands other
than new/split/respawn/run/send (if-shell, popup, pipe-pane), their abbreviations and chained commands, parallel's
value options before its command, parallel inputs run through `{1}` or `sh -c {}`, a versioned interpreter
(`python3.12 x.py`), a folder or zip run as a script (`python3 app/`), a node preload in its option's word or in
NODE_OPTIONS (`node --require=./pre.js x.js`), an input redirection written before the program (`<x.py python3`),
a project runner's run command (`uv run python x.py`), inspect's `name:qualname` word (`-m inspect probe.py:x`),
and under -I, a module's name that an editable install maps to this folder, by a site-packages .pth that names it
or by setuptools' import finder (`python3 -I -m probe`). It catches the mistake, not an adversary. It can also
read too much: a syntax check reads the file it does not run (`bash -n x.sh`, `node --check x.js`); a python
package directory, a script that is not a file yet (`python3 run DATA`) or that digit-switch code
(`perl -0777ne'...' DATA`) leave DATA in the script's place, and a launch in DATA denies; a module off
DATA_MODULES has its first file and its stdin file read (`python3 -m black x.py`; the pre-batch guard read its
first file word); an importer's later files are read whole, so launch text kept as data in a test file outside a
tests/ folder denies (`-m pytest test_a.py test_b.py`); unittest's and inspect's .py words are read under -I too,
though python then imports them from here only through site-packages, a .pth that names this folder or an editable
install's import finder (`python3 -I -m unittest x.py`); a module name python would not import from here is read
from here (`python3 -P -m probe`, `PYTHONSAFEPATH=1 python3 -m probe`, `-m sub/probe`, pdb's attached `-mprobe`, a
name in the hook's folder after a `cd`); and so are the words after one doctest or pydoc stops at
(`-m doctest missing.txt x.py`), pdb's stdin when its script fails to start and a copied descriptor that an output
redirection reopened (`3<x 3>y 0<&3`).
Once the hook's own folder is gone, a relative path through `..` to a real file is a hook error
(`python3 ../x.py`).
A hook error denies; text the lexer cannot parse is judged line by line.
Disable: remove its PreToolUse entry from ~/.claude/settings.json.
"""
import json
import os
import re
import shlex
import sys

AGENTS = {"codex", "claude"}
# How shell text runs a program. WRAPPERS (less its shell keywords), VALUE_OPTIONS, CODE_OPTIONS, OWN_ARGUMENT,
# PACKAGE_TOOLS, PACKAGE_RUNS, HANDED_TEXT, TMUX_GLOBAL, TMUX_VALUES, SHELLS, STDIN_SHELL and OPENER_REDIRECT are also
# ~/.claude/hooks/commit_target.py's: rules-check fails when they differ or the two read its corpus differently.
WRAPPERS = {"env", "nohup", "timeout", "exec", "command", "time", "nice", "ionice", "setsid", "stdbuf", "sudo",
            "npx", "pnpx", "bunx", "agent-scope", "run", "systemd-run", "xargs", "unbuffer", "script", "watch", "flock",
            "coproc", "busybox", "screen", "builtin", "doas", "chrt", "taskset",
            "if", "then", "elif", "else", "while", "until", "do", "!"}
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
PACKAGE_RUNNERS = {"npx", "pnpx", "bunx"}
# `pnpm exec X`, `yarn dlx X`, `bun x X` run X as npx would.
PACKAGE_TOOLS = {"npm", "pnpm", "yarn", "bun"}
PACKAGE_RUNS = {"exec", "dlx", "x"}
PACKAGE_NAMES = {"claude-code": "claude"}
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
INFO = {"--version", "-v", "-V", "--help", "-h", "help", "mcp", "login", "logout", "doctor", "completion", "completions"}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "fish"}
INTERPRETERS = SHELLS | {"node", "bun", "deno", "tsx", "ts-node", "python", "python3", "perl", "ruby", "source", "."}
SHELL_CODE_FLAG = re.compile(r"-[A-Za-z]*c[A-Za-z]*")
INLINE_CODE_FLAG = re.compile(r"-[A-Za-z]*[cep][A-Za-z]*|--eval|--print")
CLAUDE_PRINT_FLAG = re.compile(r"-[A-Za-z]*p[A-Za-z]*")
# Code that comes from elsewhere than a script file: a shell's stdin, python's module past its no-value flags.
SHELL_STDIN_FLAG = re.compile(r"-[A-Za-z]*s[A-Za-z]*")
PYTHON_MODULE_FLAG = re.compile(r"-[bBdEhiIOPqRsStuvVx]*m\S*")
# Modules that run the script named after them: python3 -m cProfile probe.py runs probe.py.
SCRIPT_MODULES = {"cProfile", "profile", "pdb", "trace", "coverage"}
# Modules that run each file they are given in turn (python3 -m unittest probe.py runs probe.py): a .py file, the >>>
# examples of any other file (doctest, pytest), a path or a name (pydoc). read_module_words() reads them.
IMPORTERS = {"unittest", "doctest", "pytest", "pydoc", "inspect"}
# Modules whose command line never runs what it is given or its stdin, read in their source and checked by a real run:
# their words are data. Any other module run with -m has its first file and its stdin file read (the pre-batch guard
# read its first file word, a redirection's target included).
DATA_MODULES = {"json", "json.tool", "py_compile", "compileall", "tokenize", "ast", "dis", "symtable", "tabnanny", "pyclbr",
                "base64", "quopri", "gzip", "zipfile", "tarfile", "zipapp", "pickletools", "pstats", "mimetypes", "fileinput",
                "filecmp", "encodings.rot_13", "sqlite3", "calendar", "random", "this", "uuid", "platform", "sysconfig",
                "site", "ensurepip", "venv", "http.server"}
# Modules that run what stdin brings, line by line (python3 -m code < x.py); a word after them is an error or a
# subcommand (asyncio ps), so only their stdin file is read.
STDIN_MODULES = {"code", "asyncio"}
# Runners whose own -m names a module as python's does; cProfile's and profile's is a flag before the module, and any
# other runner's -m is its own option (trace's --missing, pytest's marker expression).
MODULE_RUNNERS = {"pdb", "coverage"}
# A runner module's own options that take a value (cProfile -o out, trace -C dir, pdb -c command): never its script.
RUNNER_VALUES = {**dict.fromkeys(("cProfile", "profile"), {"-o", "-s", "--outfile", "--sort"}),
                 "trace": {"-f", "-C", "--file", "--coverdir", "--ignore-module", "--ignore-dir"}, "pdb": {"-c", "--command"},
                 "unittest": {"-k", "-s", "-p", "-t", "--durations", "--start-directory", "--pattern", "--top-level-directory"},
                 "doctest": {"-o", "--option"}, "pydoc": {"-k", "-n", "-p"}}
# Every long option of the runners whose parser takes a unique abbreviation (optparse, argparse; pdb turns it off), so
# --out is read as cProfile's --outfile and --cov as trace's --coverdir.
RUNNER_LONG = {**dict.fromkeys(("cProfile", "profile"), ("--outfile", "--sort", "--help")),
               "trace": ("--version", "--count", "--trace", "--listfuncs", "--trackcalls", "--report", "--no-report", "--file",
                         "--coverdir", "--missing", "--summary", "--timing", "--ignore-module", "--ignore-dir", "--module",
                         "--help"),
               "unittest": ("--help", "--verbose", "--quiet", "--locals", "--durations", "--failfast", "--catch", "--buffer",
                            "--start-directory", "--pattern", "--top-level-directory"),
               "doctest": ("--help", "--verbose", "--option", "--fail-fast")}
# Python's -i among its no-value switches: once the script, -c code or module ends, stdin runs as code.
PYTHON_INSPECT_FLAG = re.compile(r"-[bBdEhiIOPqRsStuvVx]*i")
# Python's own no-value switches; with -I among them, -m imports from the current folder only through site-packages (a
# .pth that names it, or an editable install's import finder), so the module's name is not read from here (a written
# limit). -P does not count: it keeps PYTHONPATH, which can name that folder (PYTHONPATH=. python3 -P -m probe runs
# probe.py).
PYTHON_FLAGS = re.compile(r"-[bBdEhiIOPqRsStuvVx]+")
# Code attached to its option (python3 -c"...", perl -e'...', node --eval=...): judged, as it runs.
ATTACHED_CODE = re.compile(r"-[A-Za-z]*?[cepE](.+)|--(?:eval|print)=(.+)", re.S)
# Code in the same word as its option, past the interpreter's no-value switches only (perl's -i, -M and -I and
# ruby's -E take a value): the words after it are its arguments or input, never its script.
ATTACHED_INLINE = {**dict.fromkeys(("python", "python3"), re.compile(r"-[bBdEhiIOPqRsStuvVx]*c.+", re.S)),
                   "perl": re.compile(r"-[acfnpsStTuUvVwWXl]*[eE].+", re.S), "ruby": re.compile(r"-[acdlnpsvwy]*e.+", re.S)}
# A word that names a script even when it cannot be read from here.
SCRIPT_NAME = re.compile(r"[/$]|\.(?:py|[cm]?js|[cm]?ts|sh|bash|zsh|pl|rb)$")
# Interpreter options whose value is the next word, so that word is not the script (-r dotenv/config, -o pipefail).
NODE_VALUES = {"-r", "--require", "--import", "--loader", "--experimental-loader", "-C", "--conditions", "--env-file"}
INTERPRETER_VALUES = {**dict.fromkeys(("python", "python3"), {"-W", "-X", "--check-hash-based-pycs"}),
                      **dict.fromkeys(("node", "tsx", "ts-node"), NODE_VALUES), "ruby": {"-I", "-r", "-C", "-E", "--encoding"},
                      "perl": {"-I"}, **dict.fromkeys(("bash", "sh"), {"-o", "-O", "--rcfile", "--init-file"}),
                      **dict.fromkeys(("zsh", "dash", "ksh", "fish"), {"-o"}), **dict.fromkeys(("source", "."), {"-p"})}
# A path that names an open descriptor: the code is the file a redirection opened there (python3 /dev/fd/0 < x.py).
DESCRIPTOR_PATH = re.compile(r"/dev/(stdin|stdout|stderr)|/dev/fd/(0|[1-9]\d*)|/proc/(?:self|thread-self)/fd/(0|[1-9]\d*)")
ASSIGNMENT = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", re.S)
VARIABLE = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?")
REDIRECT = re.compile(r"\d*[<>]+")
# A launch, not a mention: the agent quoted as a program, or named with a running subcommand.
STARTS = re.compile(r"""(?:spawn\w*|exec(?:[lv]p?e?|Sync|File|FileSync)?|fork|run|Popen|call|check_output|check_call|system)\s*\(\s*\[?\s*f?['"`](?:\S*/)?(?:codex|claude)\b|^\s*(?:[~./]\S*/)?codex\s+(?:exec|app-server|review)\b|^\s*(?:[~./]\S*/)?claude\s+(?:-p|--print)\b""", re.M)
SEPARATORS = {"{", "}"}
HEREDOC = re.compile(r"(?<!<)<<(?!<)-?\s*\\?(['\"]?)([\w.-]+)\1([^\n]*)\n(.*?)^\s*\2[ \t]*$", re.S | re.M)
# A heredoc opener whose command is a shell reading its script from stdin: the body is code.
STDIN_SHELL = re.compile(r"""(?:^|[;&|(\s"'])(?:\S*/)?(?:bash|sh|zsh|dash|ksh|fish)(?:\s+-\w*s\b.*|(?:\s+-(?![A-Za-z]*c)\S*)*)\s*$""")
# A redirection in that opener line, dropped first: `bash 2>/dev/null <<EOF` is read by bash, `cat > x/sh <<EOF` is not.
OPENER_REDIRECT = re.compile(r"\d*[<>]+&?\s*\S+")
STDIN_INTERPRETER = re.compile(r"""(?:^|[;&|(\s"'])(?:\S*/)?(?:python3?(?:\.\d+)?|node|bun|deno(?:\s+run)?|perl|ruby)(?:\s+-\S+)*(?:\s+-(?:\s.*)?)?\s*$""")
FALLBACK = re.compile(r"(?:^|[;&|(]\s*)(?:\S*/)?codex\s+(?!--version|--help|-h\b|-v\b|help\b|mcp\b|login\b|logout\b)|(?:^|[;&|(]\s*)(?:\S*/)?claude\s[^\n]*(?:\s-p\b|--print\b)", re.M)
UNESCAPED_BACKTICK = re.compile(r"(?<!\\)`")
ANSI_QUOTE_END = re.compile(r"(?:[^'\\]|\\.)*'", re.S)


def deny(reason):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                             "permissionDecisionReason": reason}}))
    sys.exit(0)


MESSAGE = ("Starting {agent} by hand is blocked: an unsandboxed session reads the owner's rules and sends them "
           "to its provider. Use the project's sandboxed runner, or ask the owner to run it with `!`.")


def strip_heredocs(command):
    """Drop each heredoc body, keeping the rest of its opener line. A body fed to an interpreter is its script."""
    while True:
        match = HEREDOC.search(command)
        if not match:
            return command
        before = OPENER_REDIRECT.sub("", command[command.rfind("\n", 0, match.start()) + 1:match.start()])
        after = OPENER_REDIRECT.sub("", match[3])
        if STDIN_SHELL.search(before) or STDIN_SHELL.search(after):
            judge(match[4])
        elif (STDIN_INTERPRETER.search(before) or STDIN_INTERPRETER.search(after)) and starts_agent(match[4]):
            deny(MESSAGE.format(agent="an agent from a script on stdin"))
        command = command[:match.start()] + match[3] + command[match.end():]


def closing(command, start):
    """Where the $( opened just before start closes, or the end of the text."""
    depth = 1
    for index in range(start, len(command)):
        depth += {"(": 1, ")": -1}.get(command[index], 0)
        if depth == 0:
            return index
    return len(command)


def flatten(command):
    """Return the text with unquoted line ends as `;`, comments dropped and substitutions as `_`, plus the code lifted out.

    Single quotes protect a substitution; double quotes do not, because the shell still runs it.
    """
    out, lifted = [], []
    index, quote = 0, None
    while index < len(command):
        char = command[index]
        pair = command[index:index + 2]
        if quote == "'":
            quote = None if char == "'" else quote
        elif pair == "\\\n":
            out.append(" ")
            index += 2
            continue
        elif char == "\\":
            out.append("_" if pair[1:] in ("(", ")", ";", "|", "&") else pair)
            index += 2
            continue
        elif char == '"':
            quote = None if quote else '"'
        elif pair == "$'" and not quote:
            found = ANSI_QUOTE_END.match(command, index + 2)
            out.append("_")
            index = found.end() if found else len(command)
            continue
        elif char == "'" and not quote:
            quote = "'"
        elif pair == "$(":
            end = closing(command, index + 2)
            lifted.append(command[index + 2:end])
            out.append("_")
            index = end + 1
            continue
        elif char == "`":
            found = UNESCAPED_BACKTICK.search(command, index + 1)
            end = found.start() if found else len(command)
            lifted.append(command[index + 1:end])
            out.append("_")
            index = end + 1
            continue
        elif not quote and char == "#" and (index == 0 or command[index - 1] in " \t\n;&|("):
            found = command.find("\n", index)
            index = found if found != -1 else len(command)
            continue
        elif not quote and char == "\n":
            char = ";"
        elif not quote and char == "&" and index and command[index - 1] in "<>":
            index += 1  # 2>&1, >& file: a descriptor copied, not a command sent to the background
            continue
        out.append(char)
        index += 1
    return "".join(out), lifted


def segments(command):
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    current = []
    array = False
    for token in lexer:
        if array:
            array = ")" not in token
        elif token.startswith("(") and current and current[-1].endswith("="):
            array = True
        elif token in SEPARATORS or (token and set(token) <= set(";&|()")):
            # A bare agent name before `)` or `|` is a case label or a regex alternative, not a launch.
            if current and not (len(current) == 1 and current[0] in AGENTS and (token[0] == ")" or token == "|")):
                yield current
            current = []
        else:
            current.append(token)
    if current:
        yield current


# Kept identical to commit_target.py's: rules-check (SHARED_FUNCTIONS) compares the code.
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


# Kept identical to commit_target.py's: rules-check (SHARED_FUNCTIONS) compares the code.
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


def program(words):
    """The word in command position, past assignments and wrappers and their options."""
    index = 0
    wrapper = None
    own = False
    while index < len(words):
        word = words[index]
        name = os.path.basename(word)
        if wrapper == "command" and word in ("-v", "-V"):
            return None, []
        if ASSIGNMENT.fullmatch(word):
            index += 1
        elif REDIRECT.match(word):
            index += 2 if REDIRECT.fullmatch(word) else 1
        elif wrapper == "script" and word == "--":
            # script [file] -- program: what follows is the program.
            wrapper = None
            index += 1
        elif word.startswith("-"):
            found = option(word, VALUE_OPTIONS.get(wrapper, ()), CODE_OPTIONS.get(wrapper, ()))
            if found and found[0] in CODE_OPTIONS.get(wrapper, ()):
                after = index + (1 if found[1] is not None else 2)
                code = found[1] if found[1] is not None else words[index + 1] if index + 1 < len(words) else ""
                rest = words[after:] if wrapper == "env" else []  # env -S's words come before its other operands
                judge(" ".join([code, shlex.join(rest)]))
                return None, []
            index += 2 if found and found[1] is None else 1
        elif wrapper == "watch" and " " in word:
            judge(word)
            return None, []
        elif wrapper == "script":
            # script's only other positional is its log file.
            index += 1
        elif wrapper in OWN_ARGUMENT and not own:
            own = True
            index += 1
        elif name in WRAPPERS:
            wrapper, own = name, False
            index += 1
        elif index > 0 and re.fullmatch(r"[0-9.]+[smhd]?", word):
            index += 1
        else:
            if wrapper in PACKAGE_RUNNERS:
                name = name.split("@")[0]
                name = PACKAGE_NAMES.get(name, name)
            return name, words[index + 1:]
    return None, []


def starts_agent(text):
    return bool(STARTS.search(text))


def read_script(path, examples=False):
    """Deny when the script file at path starts an agent; with examples, only its >>> examples count (doctest runs them)."""
    # The owner's own tools sandbox what they start, and test files only use fakes.
    real = os.path.realpath(path)
    if real.startswith(os.path.expanduser("~/.claude/skills/")) or "/tests/" in real or ".test." in real:
        return
    try:
        with open(path, errors="replace") as handle:
            script = handle.read(1_000_000)
    except OSError:
        # The shell cannot read it either, so nothing starts from it.
        return
    if examples:
        script = "\n".join(line.lstrip()[4:] for line in script.splitlines()
                           if line.lstrip()[:4] in (">>> ", "... ") or line.strip() in (">>>", "..."))
    if starts_agent(script):
        deny(MESSAGE.format(agent=f"an agent from {path}"))


def read_module(module):
    """Deny when the module's top name is a file here that starts an agent: python imports it first, so
    `python3 -m probe.py` runs probe.py before it fails on the name."""
    top = module.split(".")[0]
    if top and os.path.isfile(f"{top}.py"):
        read_script(f"{top}.py")


def feeds(operator, target, files):
    """The file an input redirection puts on stdin, else None. Each descriptor's file is kept in files, so a copy
    (<&3, left as <3 once flatten() drops the &) feeds what 3< opened, and <&0 keeps what stdin holds."""
    if operator.lstrip("0123456789") not in ("<", "<>"):
        return None
    source = target[:-1] if target.endswith("-") else target  # <&3- moves 3
    descriptor = operator.rstrip("<>").lstrip("0") or "0"
    files[descriptor] = files.get(source.lstrip("0") or "0", target) if source.isdigit() else target
    return files[descriptor] if descriptor == "0" else None


def opened(words):
    """Each descriptor's file once the words' input redirections ran: {"0": stdin's file, "3": what 3< opened}."""
    files = {}
    for index, word in enumerate(words):
        redirect = REDIRECT.match(word)
        if index and REDIRECT.fullmatch(words[index - 1]):
            feeds(words[index - 1], word, files)
        elif redirect and redirect.end() < len(word):
            feeds(redirect.group(), word[redirect.end():], files)
    return files


def stdin_file(words):
    """The file the words' input redirections leave on stdin, else None."""
    return opened(words).get("0")


def descriptor_number(word):
    """The descriptor a path names (/dev/stdin and /dev/fd/0 are "0"), keyed as feeds() keys it, else None."""
    try:
        path = os.path.abspath(word)
    except OSError:
        return None  # the hook's own folder is gone: abspath() needs it; a relative ../../dev/stdin is missed, a written limit
    match = DESCRIPTOR_PATH.fullmatch("/" + path.lstrip("/"))  # /dev/./stdin and //dev/stdin too
    if not match:
        return None
    return {"stdin": "0", "stdout": "1", "stderr": "2"}[match[1]] if match[1] else match[2] or match[3]


def abbreviations(values, longs):
    """values with each unique abbreviation of a long one among longs: optparse and argparse take --out for --outfile."""
    return set(values) | {name[:end] for name in values if name.startswith("--") for end in range(3, len(name))
                          if [other for other in longs if other.startswith(name[:end])] == [name]}


def read_module_words(module, words, files):
    """Read what a module run with -m runs among the words after it; files holds each descriptor's file (opened()).

    A test runner, doctest and pydoc run each word in turn: a .py file (unittest and inspect import it from here, and
    under -I too when site-packages maps this folder, by a .pth that names it or an editable install's finder, so it
    is always read), the >>> examples of another file (doctest, pytest), and for pydoc a name, any file named by a
    path and a descriptor's file (/dev/stdin, /dev/fd/0). Every word is read, even past one that is not a file yet: an
    earlier command or this one's output redirection can create it, and doctest imports a .py word by its name.
    unittest's `discover` imports its -s and the files its -p names and puts its folder on sys.path, so its options'
    values are read as words too. inspect stops after its one object, pydoc at its search and server options. A module
    off DATA_MODULES has its first file and its stdin read (the pre-batch guard read its first file word)."""
    values = abbreviations(RUNNER_VALUES.get(module, ()), RUNNER_LONG.get(module, ()))
    fed = os.path.expanduser(files["0"]) if files.get("0") else None
    target = value = ended = False  # a redirection's target; the value of the option before it; past `--`
    first = True  # unittest's first word decides whether it discovers
    for index, word in enumerate(words):
        if target:
            target = False
            continue
        if REDIRECT.match(word):
            target = bool(REDIRECT.fullmatch(word))
            continue  # the shell removes a redirection before the option before it takes its value (-o 2>/dev/null X)
        if value:
            value = False
            continue
        if first and module == "unittest" and word.lower() == "discover":
            values = set()
        first = False
        if word == "--" and not ended and module in IMPORTERS:
            ended = True  # every word after it is a name or a file, never an option (unittest -- -k x.py)
            continue
        path = os.path.expanduser(word)
        if module not in IMPORTERS:
            code = words[index + 1] if index + 1 < len(words) else None
            if code is not None and INLINE_CODE_FLAG.fullmatch(word) and starts_agent(f" {code} "):
                deny(MESSAGE.format(agent="an agent from inline code"))
            if not word.startswith("-") and os.path.isfile(path):
                read_script(path)
                break
            continue
        if word.startswith("-") and word != "-" and not ended:
            if module == "pydoc" and not word.startswith("--") and set(word[1:]) & set("kpnb"):
                return  # pydoc searches or serves: no name is read
            found = option(word, values)
            value = bool(found) and found[1] is None
            continue
        number = descriptor_number(word)
        if number is not None:
            if module == "inspect":
                return  # inspect imports one name
            source = files.get(number)
            if module in ("doctest", "pydoc") and source and os.path.isfile(os.path.expanduser(source)):
                # doctest runs its examples, pydoc imports it
                read_script(os.path.expanduser(source), examples=module == "doctest")
            continue
        if module == "pydoc":
            if "/" not in word:
                read_module(word)  # a name: pydoc imports it, and puts this folder on sys.path even under -I
            elif os.path.isfile(path):
                read_script(path)  # pydoc imports a file named by a path, whatever its extension
            continue
        exists = os.path.isfile(path.split("::")[0] if module == "pytest" else path)
        if not exists:
            if module == "inspect":
                return
            continue  # a test name, a node id, a directory, or a file not made yet
        if module == "pytest":
            path = path.split("::")[0]
        if path.endswith(".py"):
            read_script(path)
        elif module in ("doctest", "pytest"):
            read_script(path, examples=True)
        if module == "inspect":
            return
    if module not in IMPORTERS and fed and os.path.isfile(fed):
        read_script(fed)


def handed(name, rest):
    """Judge only the words each program runs, so its other arguments stay mentions."""
    for text, _ in handed_texts(name, rest):
        judge(text)


def check(words):
    name, rest = program(words)
    if name == "eval":
        judge(" ".join(rest))
    elif name in HANDED_TEXT:
        handed(name, rest)
    elif name in PACKAGE_TOOLS and rest and rest[0] in PACKAGE_RUNS:
        check(["npx", *rest[1:]])
    elif name == "codex":
        if not rest or rest[0] not in INFO:
            deny(MESSAGE.format(agent="Codex"))
    elif name == "claude":
        if rest and rest[0] in INFO:
            return
        if any(word == "--print" or CLAUDE_PRINT_FLAG.fullmatch(word) or word.startswith("--output-format") for word in rest):
            deny(MESSAGE.format(agent="Claude headless"))
    elif name in INTERPRETERS:
        # The script is the first plain word, unless the code came first: from stdin, a module or an inline option.
        # Past the script or that code, the words are its own arguments: a data file there is never read as code.
        inline = stdin = fed = runner = None
        flagged = safe = inspect = False  # past cProfile's or profile's -m flag; -I was given; python's -i was given
        files = {}  # descriptor -> the file an input redirection put there
        values = INTERPRETER_VALUES.get(name, ())
        last = None  # the word before, past redirections; None once it was an option's value (cProfile -o -s x.py runs x.py)
        for index, word in enumerate(rest):
            code = rest[index + 1] if index + 1 < len(rest) else None
            redirection = bool(REDIRECT.match(word)) or bool(index and REDIRECT.fullmatch(rest[index - 1]))
            taken = option(last, values) if not redirection and last and last.startswith("-") else None
            last = last if redirection else None if taken and taken[1] is None else word
            if taken and taken[1] is None:
                # The value of the option before it. A file there runs first (node -r ./setup.js x.js), and the script follows.
                if runner is None and stdin is None and inline is None and os.path.isfile(os.path.expanduser(word)):
                    read_script(os.path.expanduser(word))
                continue
            if name in SHELLS and word.startswith("<<<"):
                judge(word[3:] or code or "")
                break
            if name in SHELLS and code is not None and SHELL_CODE_FLAG.fullmatch(word):
                judge(code)
                break
            if index and REDIRECT.fullmatch(rest[index - 1]):
                fed = feeds(rest[index - 1], word, files) or fed  # fd 0 only; <> opens it read-write
                continue
            redirect = REDIRECT.match(word)
            if redirect and redirect.end() < len(word):
                fed = feeds(redirect.group(), word[redirect.end():], files) or fed
            if name.startswith("python") and runner is None and inline is None and stdin is None and not redirect:
                inspect = inspect or bool(PYTHON_INSPECT_FLAG.match(word))  # -i, -Bi, -ic CODE, -im MODULE
            if redirect or stdin is not None:
                continue  # a redirection, or an argument of the code stdin brings (a later -c still wins, above)
            if word == "-" and runner:
                break  # a runner module's script named -, a file that is not there: nothing runs
            number = descriptor_number(word)
            if number == "0" or (SHELL_STDIN_FLAG.fullmatch(word) if name in SHELLS else word == "-"):
                stdin = index
                continue
            if number is not None:
                found = opened(rest).get(number)  # python3 /dev/fd/3 3<x.py runs x.py
                if found and os.path.isfile(os.path.expanduser(found)):
                    read_script(os.path.expanduser(found))
                break
            module = None
            if flagged and not word.startswith("-"):
                module, flagged = word, False  # the values of -o and -s were passed over above
            elif runner in ("cProfile", "profile") and word.startswith("-") and not word.startswith("--"):
                # optparse: -m is a flag before the module; -o or -s takes the rest of the word or the next word (-ms time).
                found = option(word, values)
                flagged = flagged or "m" in word[1:word.index(found[0][1], 1) if found else len(word)]
            elif (name.startswith("python") and inline is None and (runner is None or runner in MODULE_RUNNERS)
                  and PYTHON_MODULE_FLAG.fullmatch(word)):
                safe = safe or (runner is None and "I" in word.partition("m")[0])
                module = word.partition("m")[2] or code
                if module is None:
                    break
            elif name.startswith("python") and runner is None and PYTHON_FLAGS.fullmatch(word):
                safe = safe or "I" in word
            if module is not None:
                if not safe:
                    read_module(module)  # python imports its top name from here first: -m probe.py runs probe.py
                if module in DATA_MODULES:
                    break
                if module not in SCRIPT_MODULES | STDIN_MODULES:
                    after = index + 1 if module == word or word.partition("m")[2] else index + 2  # past the module's name
                    read_module_words(module, rest[after:], opened(rest))
                    break
                runner = module  # its own options follow: python3 -m pdb -ccontinue x.py runs x.py
                values = abbreviations(RUNNER_VALUES.get(runner, ()), RUNNER_LONG.get(runner, ()))
            if flagged:
                continue
            if name in ATTACHED_INLINE and not runner and ATTACHED_INLINE[name].fullmatch(word):
                inline = index if inline is None else inline  # perl -ne'print' DATA: DATA is its input
            elif code is not None and INLINE_CODE_FLAG.fullmatch(word):
                if starts_agent(f" {code} "):
                    deny(MESSAGE.format(agent="an agent from inline code"))
                # A shell's code flag is -c, read above: its -e and -p take none (bash -euo pipefail x.sh).
                if (inline is None and not runner and not code.startswith("-") and not REDIRECT.match(code)
                        and name not in SHELLS | {"source", "."}):
                    inline = index + 1
            attached = ATTACHED_CODE.fullmatch(word) if name not in SHELLS | {"source", "."} else None
            if attached and starts_agent(f" {attached[1] or attached[2]} "):
                deny(MESSAGE.format(agent="an agent from inline code"))
            # The word a code flag took is still read when it is a file, so a loose match (-Xdev) never hides a script.
            if inline is not None and index != inline and not word.startswith("-"):
                break
            if runner in STDIN_MODULES and not word.startswith("-") and word != runner:
                break
            if not word.startswith("-") and os.path.isfile(os.path.expanduser(word)):
                read_script(os.path.expanduser(word))
                break
            if not word.startswith("-") and SCRIPT_NAME.search(word) and not os.path.isdir(word):
                # The script, unreadable from here (a variable, another directory, a stream).
                break
        else:
            if fed is not None and inline is None and not flagged and os.path.isfile(os.path.expanduser(fed)):
                read_script(os.path.expanduser(fed))  # no script, inline code or module: the file fed to stdin is the code
        if runner == "pdb" or inspect:
            # pdb reads its commands from stdin, wherever the scan stopped, and runs one it does not know as python; after
            # the script, -c code or module python's -i reads stdin as code.
            fed = stdin_file(rest)
            if fed is not None and os.path.isfile(os.path.expanduser(fed)):
                read_script(os.path.expanduser(fed))


def expand(word, variables, split):
    match = VARIABLE.fullmatch(word)
    if not match or match[1] not in variables:
        return [word]
    return variables[match[1]].split() if split else [variables[match[1]]]


def judge(command):
    """Deny if this shell text starts an agent, at any depth of substitution or nested shell."""
    text = strip_heredocs(command)
    flat, lifted = flatten(text)
    for code in lifted:
        judge(code)
    try:
        parsed = list(segments(flat))
    except ValueError:
        # Unbalanced quotes are ordinary in shell text. Judge each line by its command position.
        if FALLBACK.search(text):
            deny(MESSAGE.format(agent="an agent"))
        return
    variables = {}
    for words in parsed:
        for word in words:
            match = ASSIGNMENT.fullmatch(word)
            if match:
                variables[match[1]] = match[2]
        # Quotes decide whether bash splits a variable ($C exec, bash -c "$x"), and the lexer dropped them.
        for parts in dict.fromkeys(tuple(part for word in words for part in expand(word, variables, split))
                                   for split in (True, False)):
            check(list(parts))  # the same words once: a nested check per reading doubled at every depth


def main():
    payload = json.load(sys.stdin)
    judge(payload.get("tool_input", {}).get("command", ""))


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as error:
        deny(f"agent-launch-guard could not read this command ({type(error).__name__}); split it into simpler commands.")
