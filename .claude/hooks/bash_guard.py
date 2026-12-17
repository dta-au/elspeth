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
- git commands that disable hooks in any checkout: a ``core.hooksPath``
  override or write, ``--no-verify`` on ``commit``, ``merge``, ``push``, ``am``,
  ``rebase``, ``cherry-pick``, ``revert`` or ``pull``, or ``-n`` on ``commit``.
  A permitted bypass is run by the maintainer.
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
# The delimiter: a word starting with a letter or underscore (hyphens and dots
# allowed after it), quoted, bare or backslash-quoted. "<<<" (a here-string) is
# not a heredoc.
HEREDOC = re.compile(r"(?<!<)<<(?!<)(-?)\s*(?:(['\"])([A-Za-z_][^'\"\n]*)\2|\\?([A-Za-z_][A-Za-z0-9_.-]*))")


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
        pending.extend((m.group(1) == "-", m.group(3) or m.group(4), line) for m in HEREDOC.finditer(line))
    if pending and body:
        bodies.append((pending[0][2], "\n".join(body)))
    return "\n".join(out), bodies


# A heredoc whose opening line runs a shell or Python feeds it code to run.
SHELL_FED = re.compile(rf"{_CP}(?:ba|da|z|k)?sh\b[^;&|\n]*<<", re.M)
PYTHON_FED = re.compile(rf"{_CP}python[0-9.]*\b[^;&|\n]*<<", re.M)


_STARTS_COMMAND = frozenset({"then", "do", "else", "elif", "if", "while", "until", "!", "{"})


def _command_position(text: str, start: int, i: int) -> bool:
    """True when the word at ``i`` starts a command (``start`` opens the body)."""
    j = i - 1
    while j >= start and text[j] in " \t":
        j -= 1
    if j < start or text[j] in ";&|(\n":
        return True
    k = j
    while k >= start and text[k] not in " \t\n;&|(":
        k -= 1
    return text[k + 1 : j + 1] in _STARTS_COMMAND


def _close_paren(text: str, i: int) -> int:
    """End (exclusive) of the substitution whose body starts at ``i``; len(text) if unclosed."""
    depth, n, cases, start = 1, len(text), 0, i
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        at_word = i == start or text[i - 1] in " \t\n;&|("
        if at_word and re.match(r"case\s", text[i:]) and _command_position(text, start, i):
            cases += 1
        elif at_word and cases and re.match(r"esac(?![A-Za-z0-9_])", text[i:]):
            cases -= 1
        if ch == "'":
            close = text.find("'", i + 1)
            i = n if close < 0 else close + 1
            continue
        if ch == '"':
            i += 1
            while i < n and text[i] != '"':
                if text[i] == "\\":
                    i += 2
                elif text.startswith("$(", i):
                    i = _close_paren(text, i + 2)
                else:
                    i += 1
            i += 1
            continue
        if ch == "`":
            close = text.find("`", i + 1)
            i = n if close < 0 else close + 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")" and not (cases and depth == 1):
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return n


def _substitutions(text: str) -> list[tuple[int, int, int, int]]:
    """Top-level command substitutions: (start, end, body start, body end).

    ``$(...)`` and backticks, unquoted or inside double quotes; not inside
    single quotes or comments. Arithmetic ``$((...))`` has no command body
    (body start == body end). An unclosed substitution runs to the end.
    """
    spans: list[tuple[int, int, int, int]] = []
    i, n, quote = 0, len(text), ""
    while i < n:
        ch = text[i]
        if quote == "'":
            quote = "" if ch == "'" else quote
            i += 1
            continue
        if ch == "\\":
            i += 2
            continue
        if ch == "'" and not quote:
            quote = "'"
        elif ch == '"':
            quote = "" if quote else '"'
        elif ch == "#" and not quote and (i == 0 or text[i - 1] in " \t\n;&|("):
            close = text.find("\n", i)
            i = n if close < 0 else close
            continue
        elif text.startswith("$(", i):
            end = _close_paren(text, i + 2)
            body_end = end - 1 if end < n or text.endswith(")") else end
            if text.startswith("$((", i) and _close_paren(text, i + 3) == end - 1:
                spans.append((i, end, i + 3, max(i + 3, end - 2)))  # arithmetic
            else:
                spans.append((i, end, i + 2, max(i + 2, body_end)))
            i = end
            continue
        elif ch == "`":
            close = text.find("`", i + 1)
            end = n if close < 0 else close + 1
            spans.append((i, end, i + 1, n if close < 0 else close))
            i = end
            continue
        i += 1
    return spans


def _mask_substitutions(text: str, spans: list[tuple[int, int, int, int]]) -> str:
    """Replace each substitution by one word of the same length that starts with ``$``.

    The word reads as a variable (so a directory named by it is unknown) and keeps
    every offset, so heredoc openers can still be counted on the unmasked text.
    """
    out, pos = [], 0
    for start, end, _, _ in spans:
        out.append(text[pos:start])
        out.append("$" + "S" * (end - start - 1))
        pos = end
    out.append(text[pos:])
    return "".join(out)


def _drop_quotes_and_comments(text: str) -> str:
    """Blank quoted text and unquoted comments, keeping every offset.

    Quoted characters (newlines included: they do not end a command) become
    ``_`` and comment characters become spaces, so a
    match in the result maps to the same span of ``text``. Inside double quotes
    ``$(`` and backticks are kept: the shell still runs those substitutions.
    """
    out: list[str] = []
    i, n = 0, len(text)
    quote = ""
    while i < n:
        ch = text[i]
        if quote == "'":
            out.append(ch if ch == "'" else "_")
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
                out.append("_")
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
    "worktree under .claude/worktrees/, or ask the lead integrator. If the target is a "
    "variable or a $(...) substitution, name it literally (git -C <absolute worktree path> "
    "...) or run the command from inside the worktree. Refused class: "
    "checkout -- <path> / checkout . / checkout -f, restore (except --staged alone), "
    "reset --hard, stash (except list/show), clean (except -n)."
)
HOOKS_MESSAGE = (
    "this git command disables git hooks (`{spelling}`). Bypassing hooks needs the "
    "maintainer's explicit permission for that commit; without it, fix the cause or "
    "report the commit as blocked. A permitted bypass is run by the maintainer, not by an agent."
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


def _negated(node: ast.expr) -> bool:
    """True when a pid expression may be zero or negative (-pg, -1 * pg, ~0, not pid, a == b, pid or 0).

    An index (pids[-1]) or a call's result is not a negated pid.
    """
    if isinstance(node, ast.UnaryOp):
        return not isinstance(node.op, ast.UAdd) or _negated(node.operand)
    if isinstance(node, ast.Compare):
        return True  # 0 or 1
    if isinstance(node, ast.BoolOp):
        return any(
            _negated(value) or (isinstance(value, ast.Constant) and isinstance(value.value, int) and value.value <= 0)
            for value in node.values
        )
    if isinstance(node, (ast.Subscript, ast.Attribute, ast.Call)):
        return False
    if isinstance(node, ast.IfExp):
        return _negated(node.body) or _negated(node.orelse)
    return any(_negated(child) for child in ast.iter_child_nodes(node) if isinstance(child, ast.expr))


def _parses(code: str) -> bool:
    """True when ``code`` is valid Python."""
    try:
        ast.parse(code)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return False
    return True


def _refers_to_dynamic_code(node: ast.AST, literal_calls: set[int], called: set[int], called_bare: set[int]) -> bool:
    """True when ``node`` may run a string as code by a route the parse cannot follow.

    The builtins by name (unless called directly on a literal string), an
    ``.exec``/``.__import__`` attribute, an ``.eval`` attribute unless it is
    called with no arguments (model.eval()), a ``.compile`` attribute on
    ``builtins`` or not called at all (re.compile(...) is neither), a string
    naming one of them (a subscript key or a getattr name), or getattr with a
    computed name.
    """
    if isinstance(node, ast.Name):
        return node.id in _DYNAMIC_CODE and id(node) not in literal_calls
    if isinstance(node, ast.Attribute):
        if node.attr in ("exec", "__import__"):
            return True
        if node.attr == "eval":
            return id(node) not in called_bare
        if node.attr == "compile":
            return (isinstance(node.value, ast.Name) and node.value.id == "builtins") or id(node) not in called
        return False
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str) and node.value in _DYNAMIC_CODE
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr":
        return len(node.args) > 1 and not isinstance(node.args[1], ast.Constant)
    return False


def _python_kills(code: str) -> bool:
    """True when Python source would make a broad kill.

    Refused: a killpg call, an import of killpg (it may be called under another
    name), ``getattr(..., "killpg")``, os.kill on a negated or non-positive pid,
    and a command-running call (os.system, subprocess, os.exec*/spawn*) whose
    literal words form a broad shell kill. A string or comment that only
    mentions these is not refused, unless the code also refers to running
    strings as code (exec, eval, compile, __import__ by any route: a call, an
    alias, a subscript key, getattr with a computed name), where the text is
    checked instead. Only a direct call of the builtin on a literal string is
    parsed and judged itself. Source that does not parse is checked as text
    (fail closed).
    """
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return PYTHON_KILL.search(code) is not None
    dynamic = False
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    # A direct call of the builtin on a literal string: parsed and judged below.
    literal_calls = {
        id(call.func)
        for call in calls
        if isinstance(call.func, ast.Name)
        and call.func.id in _DYNAMIC_CODE
        and call.args
        and isinstance(call.args[0], ast.Constant)
        and isinstance(call.args[0].value, str)
    }
    called = {id(call.func) for call in calls}
    called_bare = {id(call.func) for call in calls if not call.args and not call.keywords}
    for node in ast.walk(tree):
        if _refers_to_dynamic_code(node, literal_calls, called, called_bare):
            dynamic = True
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
            if _negated(first):
                return True
            if isinstance(first, ast.Constant) and isinstance(first.value, int) and first.value <= 0:
                return True
        if name == "getattr" and any(isinstance(a, ast.Constant) and a.value == "killpg" for a in node.args):
            return True
        # A call that may run its argument as code (the builtins by name or
        # attribute, a subscript such as vars(b)["exec"], or getattr(...)(...)):
        # a literal source is parsed and judged too.
        exec_like = (
            (isinstance(func, ast.Name) and func.id in _DYNAMIC_CODE)
            or (isinstance(func, ast.Attribute) and func.attr in ("exec", "eval", "__import__"))
            or (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == "builtins"
                and func.attr in _DYNAMIC_CODE
            )
            or isinstance(func, (ast.Subscript, ast.Call))
        )
        if exec_like:
            # Judged only when it parses: source that does not parse cannot run.
            source = node.args[0] if node.args else None
            if isinstance(source, ast.Constant) and isinstance(source.value, str) and _parses(source.value) and _python_kills(source.value):
                return True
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
_HOOKS_PATH = "core.hookspath"
# A flag's value is not itself a flag, even when it begins with a dash.
_HOOKS_SHORT_WITH_VALUE = {
    "commit": "mFCct",
    "merge": "mFsX",
    "push": "o",
    "am": "Cp",
    "rebase": "CsXx",
    "cherry-pick": "mX",
    "revert": "mX",
    "pull": "jsX",
}
_HOOKS_LONG_WITH_VALUE = {
    "commit": {
        "--message",
        "--file",
        "--reuse-message",
        "--reedit-message",
        "--template",
        "--author",
        "--date",
        "--trailer",
        "--fixup",
        "--squash",
        "--cleanup",
        "--pathspec-from-file",
    },
    "merge": {"--message", "--file", "--cleanup", "--strategy", "--strategy-option", "--into-name"},
    "push": {"--receive-pack", "--exec", "--push-option", "--repo"},
    "am": {"--patch-format", "--directory", "--exclude", "--include", "--whitespace", "--empty"},
    "rebase": {"--onto", "--exec", "--strategy", "--strategy-option", "--whitespace", "--empty"},
    "cherry-pick": {"--mainline", "--strategy", "--strategy-option", "--cleanup", "--empty"},
    "revert": {"--mainline", "--strategy", "--strategy-option", "--cleanup"},
    "pull": {
        "--strategy",
        "--strategy-option",
        "--upload-pack",
        "--depth",
        "--deepen",
        "--shallow-since",
        "--shallow-exclude",
        "--negotiation-tip",
        "--refmap",
        "--server-option",
        "--jobs",
        "--cleanup",
    },
}


def _is_hooks_path(key: str) -> bool:
    return key.lower() == _HOOKS_PATH


def _hooks_env(prefix: list[str]) -> str | None:
    """The spelling of a hook-disabling assignment on the git command, if any."""
    for word in prefix:
        name, _, value = word.partition("=")
        if name == "GIT_CONFIG_PARAMETERS" and _HOOKS_PATH in value.lower():
            return name
        if re.fullmatch(r"GIT_CONFIG_KEY_[0-9]+", name) and _is_hooks_path(value):
            return name
    return None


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


def _command_words(words: list[str]) -> tuple[list[str], list[str]]:
    """The words of the command a segment runs, and the prefix before it.

    Leading assignments and shell keywords go in the prefix. When the command is a
    runner (timeout, sudo, env, xargs, ...), what it runs starts at its first
    git, shell or eval word, if it has one.
    """
    i = 0
    while i < len(words) and (words[i] in _KEYWORDS or _ASSIGNMENT.fullmatch(words[i])):
        i += 1
    rest = words[i:]
    if rest and os.path.basename(rest[0]) in _RUNNERS:
        for j in range(1, len(rest)):
            if os.path.basename(rest[j]) in _RUN_TARGETS:
                return rest[j:], words[: i + j]
    return rest, words[:i]


def _git_target(argv: list[str], directory: str | None, redirected: bool) -> tuple[str | None, int, str | None]:
    """The repository directory (None: unknown), subcommand index and any hooks override."""
    i = 1
    target = None if redirected else directory
    hooks = None
    while i < len(argv) and argv[i].startswith("-"):
        opt = argv[i]
        if opt == "-C" and i + 1 < len(argv):
            target = _resolve_dir(argv[i + 1], target)
            i += 2
            continue
        option, equals, value = opt.partition("=")
        if opt in _GIT_GLOBAL_WITH_VALUE and i + 1 < len(argv):
            value = argv[i + 1]
            # A redirected repository or work tree is not read: treat it as unknown.
            if opt in ("--git-dir", "--work-tree", "--config-env") or (opt == "-c" and _config_redirects(value)):
                target = None
            i += 1
        elif opt.startswith(("--git-dir=", "--work-tree=", "--config-env=")):
            target = None
        if hooks is None and (opt == "-c" or option == "--config-env"):
            key, has_value, _ = value.partition("=")
            if has_value and _is_hooks_path(key):
                hooks = f"{option}{equals or ' '}{key}"
        i += 1
    return target, i, hooks


def _hooks_config(args: list[str]) -> str | None:
    """The hooks key if ``git config`` sets it, or None for reads and unsets."""
    operands = []
    words = iter(args)
    for word in words:
        if word == "--":
            operands.extend(words)
            break
        opt, equals, _ = word.partition("=")
        if opt in (
            "--get",
            "--get-all",
            "--get-regexp",
            "--get-urlmatch",
            "--list",
            "-l",
            "--unset",
            "--unset-all",
            "--remove-section",
            "--rename-section",
            "--get-color",
            "--get-colorbool",
        ):
            return None
        if not equals and opt in ("-f", "--file", "--blob", "--type", "--default"):
            next(words, None)
        elif word == "-" or not word.startswith("-"):
            operands.append(word)
    if operands and operands[0] == "set":
        operands = operands[1:]
    if len(operands) > 1 and _is_hooks_path(operands[0]):
        return operands[0]
    return None


def _hooks_option(sub: str, args: list[str]) -> str | None:
    """A hook bypass flag before ``--``, skipping option values."""
    short_values = _HOOKS_SHORT_WITH_VALUE.get(sub, "")
    long_values = _HOOKS_LONG_WITH_VALUE.get(sub, ())
    words = iter(args)
    for word in words:
        if word == "--":
            break
        if word == "--no-verify" and sub in _HOOKS_SHORT_WITH_VALUE:
            return word
        if word in long_values:
            next(words, None)
        elif word.startswith("-") and not word.startswith("--"):
            for j, option in enumerate(word[1:], start=2):
                if sub == "commit" and option == "n":
                    return word
                if option in short_values:
                    if j == len(word):
                        next(words, None)
                    break
                if sub == "commit" and option in "Su":
                    break  # An optional value, if present, is attached.
    return None


def _git_refusal(
    argv: list[str], prefix: list[str], directory: str | None, redirected: bool = False, published_here: bool = False
) -> str | None:
    """Judge one tokenized git invocation (``argv[0]`` is git) run in ``directory``.

    ``redirected``: a GIT_* assignment applies, so the target is unknown.
    ``published_here``: an earlier command in the same line pushed.
    """
    target, i, override = _git_target(argv, directory, redirected)
    hooks = _hooks_env(prefix) or override
    if hooks is not None:
        return HOOKS_MESSAGE.format(spelling=hooks)
    if i >= len(argv):
        return None
    sub, args = argv[i], argv[i + 1 :]
    hooks = _hooks_config(args) if sub == "config" else _hooks_option(sub, args)
    if hooks is not None:
        return HOOKS_MESSAGE.format(spelling=hooks)
    if sub == "commit" and any(a == "--amend" for a in args):
        return None if not published_here and _head_is_unpublished(target) else AMEND_MESSAGE
    if not _discards(sub, args):
        return None
    return None if _is_linked_worktree(target) else DISCARD_MESSAGE


def _discards(sub: str, args: list[str]) -> bool:
    if sub == "checkout":
        paths_follow = "--" in args and args.index("--") < len(args) - 1
        return paths_follow or "." in args or "-f" in args or "--force" in args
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
# or "|" inside a redirection (2>&1, &>file, >|file) is not a separator.
_SEGMENT_SPLIT = re.compile(r"&&|(?<!>)\|(?:\||&)?|(?<![<>])&(?!>)|[;\n(){}`]")
# Match on the blanked segment so quoted angle brackets stay in their arguments.
# An escaped character is matched first and left alone.
_REDIRECTION = re.compile(r"\\.|(?:(?<!\S)[0-9]+)?(?:&>>?|<<<|<<-?|<>|<&|>>|>&|>\||[<>])[ \t]*(?:\\.|[^\s<>&])+")
_SHELLS = frozenset({"sh", "bash", "dash", "zsh", "ksh"})
# Long shell options whose value is the next word (short ones: each o or O in a group).
_SHELL_LONG_OPTS_WITH_VALUE = frozenset({"--rcfile", "--init-file"})
# Where a runner's own arguments end and the command it runs begins.
_RUN_TARGETS = _SHELLS | {"git", "eval"}
# After a segment followed by one of these, the next command does not run in
# the shell that ran it (a pipeline stage, or the background).
_SUBSHELL_AFTER = frozenset({"|", "|&", "&"})


def _segments(live: str) -> list[tuple[str, int, int]]:
    """(separator before, start, end) for each simple-command segment of ``live``."""
    out: list[tuple[str, int, int]] = []
    pos, sep = 0, ""
    for match in _SEGMENT_SPLIT.finditer(live):
        out.append((sep, pos, match.start()))
        sep, pos = match.group(0), match.end()
    out.append((sep, pos, len(live)))
    # Empty segments are kept: a ")" between ")" and ";" carries the subshell end.
    return out


def _drop_redirections(text: str, blank: str) -> str:
    """Leave redirections out of argv (``git config key >file`` only reads)."""
    out, pos = [], 0
    for match in _REDIRECTION.finditer(blank):
        if match[0].startswith("\\"):
            continue
        out.extend((text[pos : match.start()], " "))
        pos = match.end()
    out.append(text[pos:])
    return "".join(out)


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


def _commands_refusal(
    live: str,
    original: str,
    cwd: str | None,
    bodies: list[str],
    depth: int,
    judge_git: bool,
    unmasked: str | None = None,
) -> str | None:
    """Tokenize each segment and judge git, shell-run and python -c invocations.

    ``bodies`` are the heredoc bodies of ``original`` in order; a shell fed one
    is judged in the directory its segment runs in. ``unmasked`` is ``original``
    before command substitutions were masked (same length): heredoc openers are
    counted there.
    """
    # Comments are blanked where the shell sees them (a "#" starting a word), not
    # wherever shlex would: "fix#3" is one word to the shell.
    blank = _drop_quotes_and_comments(original)
    tokens = "".join(" " if b == " " and o not in " \t\n" else o for o, b in zip(original, blank, strict=True))
    counted = original if unmasked is None else unmasked
    spans = _substitutions(counted) if judge_git else []
    segments = [(sep, tokens[a:b], counted[a:b], a, b) for sep, a, b in _segments(live)]
    directory = cwd
    # A cd inside ( ... ), $( ... ) or backticks ends with the subshell: restore
    # the directory in force when it opened.
    opened: list[str | None] = []
    pushed: list[str | None] = []
    in_backtick = False
    body_at = 0
    env_redirected = False  # an earlier export or assignment of a GIT_* variable
    published_here = False  # an earlier git push in this command line
    for k, (sep, text, raw, seg_start, seg_end) in enumerate(segments):
        after = segments[k + 1][0] if k + 1 < len(segments) else ""
        if sep == "(" or (sep == "`" and not in_backtick):
            opened.append(directory)
        elif (sep == ")" or sep == "`") and opened:
            directory = opened.pop()
        if sep == "`":
            in_backtick = not in_backtick
        fed = bodies[body_at : body_at + len(HEREDOC.findall(raw))]
        body_at += len(fed)
        # A substitution runs before its segment's own command, in the directory
        # in force there (unknown once a GIT_* variable was exported).
        for start, _, body_start, body_end in spans:
            if seg_start <= start < seg_end and body_end > body_start:
                inner = refusal(counted[body_start:body_end], depth + 1, None if env_redirected else directory, judge_git)
                if inner is not None:
                    return inner
        if not text.strip():
            continue
        try:
            words = shlex.split(_drop_redirections(text, blank[seg_start:seg_end]), comments=False, posix=True)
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
        argv, prefix = _command_words(words)
        redirected = env_redirected or any(_redirects_git(w) for w in prefix)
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
            reason = _git_refusal(argv, prefix, directory, redirected, published_here)
            if reason is not None:
                return reason
            _, sub_at, _ = _git_target(argv, directory, redirected)
            pushed_now = sub_at < len(argv) and argv[sub_at] == "push"
            dry_run = any(w in ("-n", "--dry-run") for w in argv[sub_at + 1 :])
            published_here = published_here or (pushed_now and not dry_run)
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
    unmasked, bodies = _split_heredocs(command)
    # A command substitution runs as its own command: judge its body with the
    # directory unknown, and read the outer command with it as one opaque word.
    spans = _substitutions(unmasked)
    for _, _, body_start, body_end in spans:
        if body_end > body_start:
            inner = refusal(unmasked[body_start:body_end], depth + 1, None, judge_git=False)
            if inner is not None:
                return inner
    without_heredocs = _mask_substitutions(unmasked, spans)
    live = _restore_live_words(_drop_quotes_and_comments(without_heredocs), without_heredocs)
    # The same text read without masking: `kill $(pgrep ...)` is a kill shape there.
    live_unmasked = _restore_live_words(_drop_quotes_and_comments(unmasked), unmasked)
    if any(shape.search(live_unmasked) for shape in KILL_SHAPES):
        return KILL_MESSAGE
    if depth < 3:
        for match in SHELL_C.finditer(live_unmasked):
            inner = refusal(unmasked[match.start(2) : match.end(2)], depth + 1, None, judge_git=False)
            if inner is not None:
                return inner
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
    return _commands_refusal(live, without_heredocs, cwd, [body for _, body in bodies], depth, judge_git, unmasked)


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
