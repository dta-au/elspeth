"""PreToolUse guard for the Bash tool.

Reads the hook JSON on stdin and refuses (exit 2, reason on stderr) commands
that agents have run by mistake with wide damage:

- broad or pattern-based process kills. An agent that meant to stop its own
  run has more than once stopped every other session's processes instead.
  A kill of explicit numeric PIDs (``kill -TERM 12345``) is allowed: that is
  the form the integration book's kill procedure uses once the lead
  integrator has authorised it. Python fed to the interpreter (``python -c``
  or a heredoc) is parsed: a real group or every-process kill is refused
  (directly, through an import or getattr, or as a command-running call's
  literal words), a string that only mentions one is not. Code that runs
  strings as code (exec, eval, compile) or will not parse is checked as text.
- ``git commit --amend`` when HEAD is published (on any remote-tracking ref)
  or when that cannot be established. Amending unpublished work is allowed.
- in the MAIN checkout only, git commands that discard uncommitted work:
  ``checkout -- <path>`` (also ``checkout <ref> -- <path>``, ``checkout .``
  and ``checkout -f``), ``restore`` (except ``--staged`` alone), ``reset
  --hard``, ``stash`` (except ``list`` and ``show``) and ``clean`` (except
  ``-n``). The main checkout is shared; in a worktree an agent owns, these are
  left to the harness's own permission classifier.

The repository a git command acts on is read from ``git -C <dir>``, else
from a preceding ``cd``/``pushd``/``popd``, else from the hook's ``cwd``. A
directory change counts only where its effect on the next command is
certain: not across a pipe or ``&``, not before ``||``, and before ``;`` only
when the directory exists. A cd in a subshell ends with it. git is found
behind shell keywords and runners (timeout, sudo, env, xargs, ...), and in
``sh -c``, ``eval`` and shell-fed heredocs, judged in the directory they run
in. When the target cannot be read (a variable, an unreadable segment, a
GIT_* assignment such as GIT_DIR, or ``-c core.worktree``) it is treated as
the main checkout, and an amend as published.

Only what the shell would run is checked. Quoted text, heredoc bodies and
comments are removed first, so a commit message, a document or a grep that
mentions these commands is not refused. This is a backstop for slips: it does
not see Codex, scripts that stop their own children, or commands typed by hand.
"""

from __future__ import annotations

import ast
import json
import os
import re
import shlex
import subprocess
import sys

BOOK = 'docs/maintainer/integration-book.md, section 8, "How to kill a process"'

KILL_MESSAGE = (
    "broad or pattern-based kill (pkill, killall, kill -1, kill 0, kill -- -PGID, "
    "kill $(...), xargs kill, killpg). All process kills, CI cancels included, go "
    "via the lead integrator: send it the exact PIDs with each one's command line, "
    "cwd, parent and age, and after its explicit authority signal those PIDs by "
    f"number (kill -TERM <pid>). Procedure: {BOOK}. If this refusal is wrong (the "
    "command is not a kill), tell the lead integrator so the guard can be fixed."
)

# A word in command position: line start, or after ; & | ( { or a backtick,
# optionally behind a wrapper (sudo, nohup, exec, command, env with its
# settings, time, nice, ionice, setsid, stdbuf, timeout with its duration) or a
# loop or if keyword. The command word may carry a path (/usr/bin/pkill).
#
# An option's argument may not itself start with "-": otherwise "-u -u -u ..."
# can be split two ways at every step and matching time grows exponentially
# (measured: 28 repeats took 2 s). A hook that times out lets the command run.
_TOK = r"[^\s;&|)]+"
_ARG = rf"(?!-){_TOK}"
_WRAP = (
    r"(?:(?:nohup|exec|command|time|setsid|do|then|else)\s+"
    # Option loops are atomic and possessive (Python 3.11+): each option is
    # read one way only, so a word such as "sudo" after "-u" cannot be tried
    # both as the option's value and as a new wrapper.
    rf"|sudo(?>\s+(?:-[ugCDhpRTUr]\s+{_ARG}|-{_TOK}))*+\s+"
    rf"|(?:env|nice|ionice|stdbuf)(?>\s+(?:-{_TOK}|\w+=\S*|\d+))*+\s+"
    rf"|timeout(?>\s+(?:-[ks]\s+{_ARG}|-{_TOK}))*+\s+\S+\s+)"
)
_CP = rf"(?:^|[;&|({{`])\s*{_WRAP}*(?:[^\s;&|()]*/)?"
_OPT = rf"(?:-[sn]\s+{_ARG}|-{_TOK})"
_END = r"(?=\s|$|[;&|)])"

KILL_SHAPES = [
    re.compile(rf"{_CP}(?:pkill|killall){_END}", re.M),
    re.compile(rf"{_CP}kill(?:\s+{_OPT})+\s+(?:--\s+)?-\d+{_END}", re.M),
    re.compile(rf"{_CP}kill\s+--\s+-\d+{_END}", re.M),
    re.compile(rf"{_CP}kill(?:\s+{_TOK})*\s+0{_END}", re.M),
    re.compile(rf"{_CP}kill(?:\s+{_TOK})*\s+[\"']?(?:\$\(|`)", re.M),
    re.compile(
        rf"{_CP}xargs(?:\s+-{_TOK})*\s+{_WRAP}*(?:[^\s;&|()]*/)?(?:kill|pkill|killall){_END}",
        re.M,
    ),
]
# A shell started with -c, or eval, runs its quoted argument: check it too.
SHELL_C = re.compile(
    rf"{_CP}(?:(?:ba|da|z|k)?sh(?:\s+-[a-zA-Z]+)*\s+-[a-zA-Z]*c[a-zA-Z]*|eval)\s+(['\"])([^'\"]*)\1",
    re.M,
)
# A quoted word the shell runs as the command, or passes to kill as an
# argument, is unquoted before matching ("pkill" x, kill "-1").
QUOTED_COMMAND_WORD = re.compile(rf"({_CP})(['\"])(_+)\2", re.M)
QUOTED_KILL_ARG = re.compile(rf"({_CP}kill(?:\s+[^\s;&|)]+)*?\s+)(['\"])(_+)\2", re.M)
# Only a plain word is put back. A quoted word holding spaces or shell
# punctuation is one word to the shell ("pkill x" names no real command), and
# putting its separators back would show the patterns commands that do not run.
PLAIN_WORD = re.compile(r"[A-Za-z0-9_./=+:@%,-]+")


def _restore_live_words(live: str, original: str) -> str:
    """Put back quoted words that sit where a command or a kill argument goes."""
    for pattern, strip in ((QUOTED_COMMAND_WORD, False), (QUOTED_KILL_ARG, True)):
        pos = 0
        while True:
            match = pattern.search(live, pos)
            if match is None:
                break
            start, end = match.start(3), match.end(3)
            word = original[start:end]
            pos = end + 1
            # kill reads a padded number (" -1") as the number; a command name
            # with padding names no command, so only kill arguments are stripped.
            if PLAIN_WORD.fullmatch(word.strip() if strip else word) is None:
                continue
            # Keep offsets: the quote marks and any padding become spaces.
            live = live[: start - 1] + " " + re.sub(r"\s", " ", word) + " " + live[end + 1 :]
    return live


# Text shapes used only for a segment that will not tokenize: the old rules,
# applied wherever the segment runs (fail closed).
FALLBACK_GIT_SHAPES = [
    re.compile(rf"{_CP}git\s+(?:-\S+\s+)*commit\b[^\n;&|]*\s--amend\b", re.M),
    re.compile(rf"{_CP}git\s+(?:-\S+\s+)*(?:checkout\b[^\n;&|]*\s--(?:\s|$)|restore\b|reset\b[^\n;&|]*--hard\b|stash\b|clean\b)", re.M),
]
PYTHON_C = re.compile(r"\bpython[0-9.]*\s+(?:-\S+\s+)*-c\b")
PYTHON_KILL = re.compile(r"\bkillpg\s*\(|\bos\.kill\(\s*(?:-|0\s*[,)])")
HEREDOC = re.compile(r"<<(-?)\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")


def _split_heredocs(text: str) -> tuple[str, list[tuple[str, str]]]:
    """Return ``text`` without heredoc bodies, and each (opening line, body)."""
    out: list[str] = []
    bodies: list[tuple[str, str]] = []
    pending: list[tuple[bool, str, str]] = []
    body: list[str] = []
    for line in text.split("\n"):
        if pending:
            strip_tabs, word, opener = pending[0]
            if (line.lstrip("\t") if strip_tabs else line) == word:
                bodies.append((opener, "\n".join(body)))
                body = []
                pending.pop(0)
            else:
                body.append(line)
            continue
        out.append(line)
        pending.extend((m.group(1) == "-", m.group(3), line) for m in HEREDOC.finditer(line))
    if pending and body:
        bodies.append((pending[0][2], "\n".join(body)))
    return "\n".join(out), bodies


# A heredoc whose opening line runs a shell or Python feeds it code to run.
SHELL_FED = re.compile(rf"{_CP}(?:ba|da|z|k)?sh\b[^;&|\n]*<<", re.M)
PYTHON_FED = re.compile(rf"{_CP}python[0-9.]*\b[^;&|\n]*<<", re.M)


def _drop_quotes_and_comments(text: str) -> str:
    """Blank quoted text and unquoted comments, keeping every offset.

    Quoted characters become ``_`` and comment characters become spaces, so a
    match in the result maps to the same span of ``text``. Inside double quotes
    ``$(`` and backticks are kept: the shell still runs those substitutions.
    """
    out: list[str] = []
    i, n = 0, len(text)
    quote = ""
    while i < n:
        ch = text[i]
        if quote == "'":
            out.append(ch if ch == "'" else ("\n" if ch == "\n" else "_"))
            quote = "" if ch == "'" else quote
            i += 1
            continue
        if quote == '"':
            if ch == "\\" and i + 1 < n:
                out.append("__")
                i += 2
                continue
            if ch == '"':
                quote = ""
                out.append(ch)
            elif text.startswith("$(", i):
                out.append("$(")
                i += 2
                continue
            elif ch == "`":
                out.append(ch)
            else:
                out.append("\n" if ch == "\n" else "_")
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            out.append(text[i : i + 2])
            i += 2
            continue
        if ch in "'\"":
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "#" and (i == 0 or text[i - 1] in " \t\n;&|("):
            while i < n and text[i] != "\n":
                out.append(" ")
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


AMEND_MESSAGE = (
    "git commit --amend is refused: HEAD is on a remote-tracking ref (published), or "
    "that could not be established for this repository. Amending published history "
    "rewrites what others have. Make a new commit instead, or ask the lead integrator."
)
DISCARD_MESSAGE = (
    "this git command discards uncommitted work, and its target is the MAIN checkout "
    "(or the target could not be read), which other sessions share. Work in your own "
    "worktree under .claude/worktrees/, or ask the lead integrator. Refused class: "
    "checkout -- <path> / checkout . / checkout -f, restore (except --staged alone), "
    "reset --hard, stash (except list/show), clean (except -n)."
)
_GIT_PROBE_SECONDS = 5


# Calls that run a command line: their literal string arguments are checked as shell text.
_COMMAND_RUNNERS = frozenset({"system", "popen", "run", "call", "check_call", "check_output", "Popen", "getoutput", "getstatusoutput"})
# Calls that run code built from strings: the parser cannot see into those strings.
_DYNAMIC_CODE = frozenset({"exec", "eval", "compile", "__import__"})


def _literal_str(node: ast.expr | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _literal_command(node: ast.Call, name: str) -> str:
    """The shell text a command-running call would run, from its literal arguments.

    A list command is an argv: it is re-quoted word by word (shlex.join), so an
    element such as the code after ``sh -c`` stays one word. A string command is
    shell text as written. For subprocess-style calls the command is the first
    positional argument or ``args=``, and a literal ``executable=`` replaces
    argv[0] (unless ``shell=True``, where it names the shell); other keywords
    (cwd, env, ...) are not part of the command. os.exec*/spawn* calls take
    their literal positional words as the argv.
    """
    if name.startswith(("spawn", "exec")):
        words = [w for arg in node.args for w in _literal_argv(arg)]
        return shlex.join(words)
    keywords = {kw.arg: kw.value for kw in node.keywords if kw.arg is not None}
    source = node.args[0] if node.args else keywords.get("args")
    if source is None:
        return ""
    text = _literal_str(source)
    shell_arg = keywords.get("shell")
    shell = isinstance(shell_arg, ast.Constant) and shell_arg.value is True
    if text is not None and (shell or name in ("system", "popen", "getoutput", "getstatusoutput")):
        return text
    words = [text] if text is not None else _literal_argv(source)
    executable = _literal_str(keywords.get("executable"))
    if executable is not None and not shell:
        words = [executable, *words[1:]]
    return shlex.join(words)


def _literal_argv(node: ast.expr) -> list[str]:
    """The literal string words of a list/tuple argv, or of a single string."""
    parts = node.elts if isinstance(node, (ast.List, ast.Tuple)) else [node]
    return [value for value in (_literal_str(p) for p in parts) if value is not None]


def _python_kills(code: str) -> bool:
    """True when Python source would make a broad kill.

    Refused: a killpg call, an import of killpg (it may be called under another
    name), ``getattr(..., "killpg")``, os.kill on a negated or non-positive pid,
    and a command-running call (os.system, subprocess, os.exec*/spawn*) whose
    literal words form a broad shell kill. A string or comment that only
    mentions these is not refused, unless the code also runs strings as code
    (exec, eval, compile, __import__), where the text is checked instead. Source
    that does not parse is checked as text (fail closed).
    """
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return PYTHON_KILL.search(code) is not None
    dynamic = False
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if any(alias.name.rsplit(".", 1)[-1] == "killpg" for alias in node.names):
                return True
            continue
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
        if name == "killpg":
            return True
        if name == "kill" and node.args:
            first = node.args[0]
            if isinstance(first, ast.UnaryOp):
                return True
            if isinstance(first, ast.Constant) and isinstance(first.value, int) and first.value <= 0:
                return True
        if name == "getattr" and any(isinstance(a, ast.Constant) and a.value == "killpg" for a in node.args):
            return True
        if name in _DYNAMIC_CODE:
            dynamic = True
        elif name in _COMMAND_RUNNERS or name.startswith(("spawn", "exec")):
            # Kills only: a git refusal earlier in the same command line must not
            # stand in for (and hide) a kill later in it.
            command = _literal_command(node, name)
            if command and refusal(command, judge_git=False) is not None:
                return True
    return dynamic and PYTHON_KILL.search(code) is not None


def _git(directory: str, *args: str) -> str | None:
    """Run a read-only git query in ``directory``; None on any failure or timeout."""
    try:
        done = subprocess.run(
            ["git", "-C", directory, *args],
            capture_output=True,
            text=True,
            timeout=_GIT_PROBE_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout if done.returncode == 0 else None


def _is_linked_worktree(directory: str | None) -> bool:
    """True only when ``directory`` is provably inside a linked worktree (not the main checkout)."""
    if directory is None:
        return False
    out = _git(directory, "rev-parse", "--absolute-git-dir", "--git-common-dir")
    if out is None:
        return False
    lines = out.splitlines()
    if len(lines) != 2:
        return False
    git_dir = os.path.realpath(lines[0])
    common = os.path.realpath(os.path.join(directory, lines[1]) if not os.path.isabs(lines[1]) else lines[1])
    return git_dir != common


def _head_is_unpublished(directory: str | None) -> bool:
    """True only when HEAD provably sits on no remote-tracking ref."""
    if directory is None:
        return False
    out = _git(directory, "for-each-ref", "--contains", "HEAD", "--format=%(refname)", "refs/remotes")
    return out is not None and out.strip() == ""


def _resolve_dir(word: str, base: str | None) -> str | None:
    """A directory named on the command line, resolved against ``base``; None if not literal."""
    if base is None or not word or "$" in word or "`" in word or "*" in word:
        return None
    path = os.path.expanduser(word)
    return os.path.normpath(path if os.path.isabs(path) else os.path.join(base, path))


# Shell keywords before a command; they run the words after them.
_KEYWORDS = frozenset({"if", "then", "else", "elif", "do", "while", "until", "!", "time"})
# Commands that run another command named somewhere in their arguments. Their
# own options are not parsed: the command they run starts at the first word
# whose basename is git.
_RUNNERS = frozenset(
    {
        "sudo", "doas", "nohup", "exec", "command", "time", "setsid", "env", "nice", "ionice",
        "stdbuf", "timeout", "flock", "taskset", "chrt", "xargs", "uv", "watch", "strace",
    }
)  # fmt: skip
# GIT_* variables that do not change which repository or work tree git acts on.
# Any other GIT_* assignment (GIT_DIR, GIT_WORK_TREE, GIT_CONFIG_*, ...) makes the
# target unknown.
_GIT_ENV_HARMLESS = frozenset(
    {
        "GIT_EDITOR", "GIT_SEQUENCE_EDITOR", "GIT_PAGER", "GIT_TERMINAL_PROMPT",
        "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_AUTHOR_DATE",
        "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "GIT_COMMITTER_DATE",
    }
)  # fmt: skip
_ASSIGNMENT = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=.*", re.S)
_GIT_GLOBAL_WITH_VALUE = {"-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env"}


def _redirects_git(word: str) -> bool:
    """True when ``word`` assigns a GIT_* variable that may change git's repository or work tree."""
    match = _ASSIGNMENT.fullmatch(word)
    if match is None:
        return False
    name = match.group(1)
    return name.startswith("GIT_") and name not in _GIT_ENV_HARMLESS and not name.startswith("GIT_TRACE")


def _config_redirects(setting: str) -> bool:
    """True when a ``-c`` setting may move the work tree (core.worktree, or an included file)."""
    key = setting.split("=", 1)[0].lower()
    return key == "core.worktree" or key.startswith("include")


def _command_words(words: list[str]) -> tuple[list[str], bool]:
    """The words of the command a segment runs, and whether an assignment redirects git.

    Leading assignments and shell keywords are dropped. When the command is a
    runner (timeout, sudo, env, xargs, ...), what it runs starts at its first
    git, shell or eval word, if it has one.
    """
    redirect = False
    i = 0
    while i < len(words) and (words[i] in _KEYWORDS or _ASSIGNMENT.fullmatch(words[i])):
        redirect = redirect or _redirects_git(words[i])
        i += 1
    rest = words[i:]
    if rest and os.path.basename(rest[0]) in _RUNNERS:
        for j in range(1, len(rest)):
            if os.path.basename(rest[j]) in _RUN_TARGETS:
                return rest[j:], redirect or any(_redirects_git(w) for w in rest[1:j])
    return rest, redirect


def _git_refusal(argv: list[str], directory: str | None, redirected: bool = False) -> str | None:
    """Judge one tokenized git invocation (``argv[0]`` is git) run in ``directory``.

    ``redirected``: a GIT_* assignment applies, so the target is unknown.
    """
    i = 1
    target = None if redirected else directory
    while i < len(argv) and argv[i].startswith("-"):
        opt = argv[i]
        if opt == "-C" and i + 1 < len(argv):
            target = _resolve_dir(argv[i + 1], target)
            i += 2
            continue
        if opt in _GIT_GLOBAL_WITH_VALUE and i + 1 < len(argv):
            value = argv[i + 1]
            # A redirected repository or work tree is not read: treat it as unknown.
            if opt in ("--git-dir", "--work-tree", "--config-env") or (opt == "-c" and _config_redirects(value)):
                target = None
            i += 2
            continue
        if opt.startswith(("--git-dir=", "--work-tree=", "--config-env=")):
            target = None
        i += 1
    if i >= len(argv):
        return None
    sub, args = argv[i], argv[i + 1 :]
    if sub == "commit" and any(a == "--amend" for a in args):
        return None if _head_is_unpublished(target) else AMEND_MESSAGE
    if not _discards(sub, args):
        return None
    return None if _is_linked_worktree(target) else DISCARD_MESSAGE


def _discards(sub: str, args: list[str]) -> bool:
    if sub == "checkout":
        return "--" in args or "." in args or "-f" in args or "--force" in args
    if sub == "restore":
        flags = {a for a in args if a.startswith("-")}
        staged_only = bool(flags & {"--staged", "-S"}) and not flags & {"--worktree", "-W"}
        return not staged_only
    if sub == "reset":
        return "--hard" in args
    if sub == "stash":
        return not args or args[0] not in ("list", "show")
    if sub == "clean":
        return not any(a in ("-n", "--dry-run") or (a.startswith("-") and not a.startswith("--") and "n" in a) for a in args)
    return False


# Segment boundaries in the blanked text: separators the shell acts on. An "&"
# inside a redirection (2>&1, >&2, &>file) is not a separator.
_SEGMENT_SPLIT = re.compile(r"&&|\|\||\|&|(?<![<>])&(?!>)|[;|\n(){}`]")
_SHELLS = frozenset({"sh", "bash", "dash", "zsh", "ksh"})
# Long shell options whose value is the next word (short ones: each o or O in a group).
_SHELL_LONG_OPTS_WITH_VALUE = frozenset({"--rcfile", "--init-file"})
# Where a runner's own arguments end and the command it runs begins.
_RUN_TARGETS = _SHELLS | {"git", "eval"}
# After a segment followed by one of these, the next command does not run in
# the shell that ran it (a pipeline stage, or the background).
_SUBSHELL_AFTER = frozenset({"|", "|&", "&"})


def _segments(live: str, original: str) -> list[tuple[str, str]]:
    """(separator before, original text) for each simple-command segment."""
    out: list[tuple[str, str]] = []
    pos, sep = 0, ""
    for match in _SEGMENT_SPLIT.finditer(live):
        out.append((sep, original[pos : match.start()]))
        sep, pos = match.group(0), match.end()
    out.append((sep, original[pos:]))
    # Empty segments are kept: a ")" between ")" and ";" carries the subshell end.
    return out


def _shell_code(argv: list[str]) -> str | None:
    """The code ``sh -c CODE`` or ``eval WORDS`` runs, or None for any other command."""
    name = os.path.basename(argv[0])
    if name == "eval":
        return " ".join(argv[1:])
    if name not in _SHELLS:
        return None
    # As the shell parses it: options run until the first word that is not one
    # (or after "--"); each o/O in a short-option group takes the next word as its
    # value; with c among the options, the first non-option word is the code.
    j, saw_c = 1, False
    while j < len(argv):
        word = argv[j]
        if word == "--":
            j += 1
            break
        if word in _SHELL_LONG_OPTS_WITH_VALUE:
            j += 2
            continue
        if word.startswith("--"):
            j += 1
            continue
        if len(word) > 1 and word[0] in "-+":
            values = sum(1 for ch in word[1:] if ch in "oO")
            saw_c = saw_c or (word[0] == "-" and "c" in word[1:])
            j += 1 + values
            continue
        break
    return argv[j] if saw_c and j < len(argv) else None


def _changed_directory(argv: list[str], directory: str | None, pushed: list[str | None], before: str, after: str) -> str | None:
    """The directory the next command runs in after a cd, pushd or popd segment.

    The change is carried only where its effect is certain. In a pipeline stage
    or the background it does not reach the next command. Before ``||`` the next
    command runs only if the change failed, and before ``;`` it runs whether or
    not it succeeded, so there a target that is not an existing directory is
    unknown. Unknown is None, which the callers refuse.
    """
    if before in _SUBSHELL_AFTER or after in _SUBSHELL_AFTER:
        return directory
    name = os.path.basename(argv[0])
    operands = [a for a in argv[1:] if not a.startswith("-")]
    new: str | None
    if name == "popd":
        new = pushed.pop() if pushed else None
    elif name == "cd" and len(argv) == 1:
        new = os.path.expanduser("~")
    elif not operands or operands[0].startswith("+"):
        new = None  # cd -, pushd with no directory, or a stack index
    else:
        new = _resolve_dir(operands[0], directory)
    if name == "pushd":
        pushed.append(directory)
    if after == "||":
        return None
    if after == "&&":
        return new
    return new if new is not None and os.path.isdir(new) else None


def _commands_refusal(live: str, original: str, cwd: str | None, bodies: list[str], depth: int, judge_git: bool) -> str | None:
    """Tokenize each segment and judge git, shell-run and python -c invocations.

    ``bodies`` are the heredoc bodies of ``original`` in order; a shell fed one
    is judged in the directory its segment runs in.
    """
    segments = _segments(live, original)
    directory = cwd
    # A cd inside ( ... ), $( ... ) or backticks ends with the subshell: restore
    # the directory in force when it opened.
    opened: list[str | None] = []
    pushed: list[str | None] = []
    in_backtick = False
    body_at = 0
    env_redirected = False  # an earlier export or assignment of a GIT_* variable
    for k, (sep, text) in enumerate(segments):
        after = segments[k + 1][0] if k + 1 < len(segments) else ""
        if sep == "(" or (sep == "`" and not in_backtick):
            opened.append(directory)
        elif (sep == ")" or sep == "`") and opened:
            directory = opened.pop()
        if sep == "`":
            in_backtick = not in_backtick
        fed = bodies[body_at : body_at + len(HEREDOC.findall(text))]
        body_at += len(fed)
        if not text.strip():
            continue
        try:
            words = shlex.split(text, comments=True, posix=True)
        except ValueError:
            seg_live = _drop_quotes_and_comments(text)
            if judge_git and any(shape.search(seg_live) for shape in FALLBACK_GIT_SHAPES):
                return DISCARD_MESSAGE if "--amend" not in seg_live else AMEND_MESSAGE
            if PYTHON_C.search(seg_live) and PYTHON_KILL.search(text):
                return KILL_MESSAGE
            if depth < 3:
                # The directory cannot be read here: judge nested shells as unknown.
                for match in SHELL_C.finditer(seg_live):
                    inner = refusal(text[match.start(2) : match.end(2)], depth + 1, None, judge_git)
                    if inner is not None:
                        return inner
                if SHELL_FED.search(seg_live):
                    for body in fed:
                        inner = refusal(body, depth + 1, None, judge_git)
                        if inner is not None:
                            return inner
            continue
        argv, redirected = _command_words(words)
        redirected = redirected or env_redirected
        if not argv:
            env_redirected = env_redirected or redirected  # a segment of assignments only
            continue
        name = os.path.basename(argv[0])
        if name in ("export", "declare", "typeset") and any(_redirects_git(w) for w in argv[1:]):
            env_redirected = True
            continue
        if name in ("cd", "pushd", "popd"):
            directory = _changed_directory(argv, directory, pushed, sep, after)
            continue
        if name == "git" and judge_git:
            reason = _git_refusal(argv, directory, redirected)
            if reason is not None:
                return reason
        inner_cwd = None if redirected else directory
        code = _shell_code(argv)
        if code is not None and depth < 3:
            inner = refusal(code, depth + 1, inner_cwd, judge_git)
            if inner is not None:
                return inner
        if name in _SHELLS and depth < 3:
            for body in fed:
                inner = refusal(body, depth + 1, inner_cwd, judge_git)
                if inner is not None:
                    return inner
        # Any python word followed by -c, wherever it sits (uv run python -c ...).
        for at, word in enumerate(argv):
            if re.fullmatch(r"python[0-9.]*", os.path.basename(word)) and "-c" in argv[at + 1 :]:
                code_at = argv.index("-c", at + 1) + 1
                if code_at < len(argv) and _python_kills(argv[code_at]):
                    return KILL_MESSAGE
                break
    return None


def refusal(command: str, depth: int = 0, cwd: str | None = None, judge_git: bool = True) -> str | None:
    """Return the reason to refuse ``command``, or None to let it run.

    ``cwd`` is the directory the command starts in (None: unknown). With
    ``judge_git`` false only kills are judged: the text-level pre-scan of nested
    shells cannot know the directory they run in, so their git commands are
    judged by the tokenized pass, which does.
    """
    without_heredocs, bodies = _split_heredocs(command)
    live = _restore_live_words(_drop_quotes_and_comments(without_heredocs), without_heredocs)
    for opener, body in bodies:
        opener_live = _drop_quotes_and_comments(opener)
        if PYTHON_FED.search(opener_live) and _python_kills(body):
            return KILL_MESSAGE
        if depth < 3 and SHELL_FED.search(opener_live):
            inner = refusal(body, depth + 1, cwd, judge_git=False)
            if inner is not None:
                return inner
    if depth < 3:
        # Found in the blanked text, so only a shell actually being run counts;
        # its argument is then read back from the original at the same offsets.
        for match in SHELL_C.finditer(live):
            inner = refusal(without_heredocs[match.start(2) : match.end(2)], depth + 1, cwd, judge_git=False)
            if inner is not None:
                return inner
    for shape in KILL_SHAPES:
        if shape.search(live):
            return KILL_MESSAGE
    return _commands_refusal(live, without_heredocs, cwd, [body for _, body in bodies], depth, judge_git)


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return 0
    tool_input = payload.get("tool_input") if isinstance(payload, dict) else None
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str) or not command:
        return 0
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else os.getcwd()
    reason = refusal(command, cwd=cwd)
    if reason is None:
        return 0
    sys.stderr.write(f"BLOCKED by .claude/hooks/bash_guard.py: {reason}\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
