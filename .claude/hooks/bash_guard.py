"""PreToolUse guard for the Bash tool.

Reads the hook JSON on stdin and refuses (exit 2, reason on stderr) commands
that agents have run by mistake with wide damage:

- broad or pattern-based process kills. An agent that meant to stop its own
  run has more than once stopped every other session's processes instead.
  A kill of explicit numeric PIDs (``kill -TERM 12345``) is allowed: that is
  the form the integration book's kill procedure uses once the lead
  integrator has authorised it. Python fed to the interpreter (``python -c``
  or a heredoc) is parsed, and only a real ``killpg`` or ``os.kill`` call on
  a group or on every process is refused; code that will not parse is checked
  as text instead.
- ``git commit --amend`` when HEAD is published (on any remote-tracking ref)
  or when that cannot be established. Amending unpublished work is allowed.
- in the MAIN checkout only, git commands that discard uncommitted work:
  ``checkout -- <path>`` (also ``checkout <ref> -- <path>``, ``checkout .``
  and ``checkout -f``), ``restore`` (except ``--staged`` alone), ``reset
  --hard``, ``stash`` (except ``list`` and ``show``) and ``clean`` (except
  ``-n``). The main checkout is shared; in a worktree an agent owns, these are
  left to the harness's own permission classifier.

The repository a git command acts on is read from ``git -C <dir>``, else
from a preceding ``cd <dir>``, else from the hook's ``cwd``. When it cannot
be read (a variable, an unreadable segment) it is treated as the main
checkout, and an amend as published.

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


def _python_kills(code: str) -> bool:
    """True when Python source calls killpg, or os.kill on a group (negative pid) or on 0.

    Parsed, not matched: a string or comment that mentions killpg is not a call.
    Source that does not parse is checked as text (fail closed).
    """
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return PYTHON_KILL.search(code) is not None
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
        if name == "killpg":
            return True
        if name == "kill" and node.args:
            first = node.args[0]
            if isinstance(first, ast.UnaryOp) and isinstance(first.op, ast.USub):
                return True
            if isinstance(first, ast.Constant) and isinstance(first.value, int) and first.value <= 0:
                return True
    return False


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


_WRAPPERS = {"sudo", "nohup", "exec", "command", "time", "setsid", "env", "nice", "ionice", "stdbuf", "do", "then", "else"}
_GIT_GLOBAL_WITH_VALUE = {"-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env"}


def _git_refusal(argv: list[str], directory: str | None) -> str | None:
    """Judge one tokenized git invocation (``argv[0]`` is git) run in ``directory``."""
    i = 1
    target = directory
    while i < len(argv) and argv[i].startswith("-"):
        opt = argv[i]
        if opt == "-C" and i + 1 < len(argv):
            target = _resolve_dir(argv[i + 1], target)
            i += 2
            continue
        if opt in _GIT_GLOBAL_WITH_VALUE and i + 1 < len(argv):
            if opt in ("--git-dir", "--work-tree"):
                target = None  # a redirected repository is not read; treat as unknown
            i += 2
            continue
        if opt.startswith(("--git-dir=", "--work-tree=")):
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


# Segment boundaries in the blanked text: separators the shell acts on.
_SEGMENT_SPLIT = re.compile(r"&&|\|\||[;&|\n(){}`]")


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


def _strip_wrappers(argv: list[str]) -> list[str]:
    i = 0
    while i < len(argv):
        word = argv[i]
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", word) or word in _WRAPPERS:
            i += 1
            while word in ("sudo", "env", "nice", "ionice", "stdbuf") and i < len(argv) and argv[i].startswith("-"):
                i += 1
            continue
        break
    return argv[i:]


def _commands_refusal(live: str, original: str, cwd: str | None) -> str | None:
    """Tokenize each segment and judge git and python -c invocations."""
    directory = cwd
    # A cd inside ( ... ) or $( ... ) ends with the subshell: restore the directory
    # in force when it opened.
    opened: list[str | None] = []
    for sep, text in _segments(live, original):
        if sep == "(":
            opened.append(directory)
        elif sep == ")" and opened:
            directory = opened.pop()
        if not text.strip():
            continue
        try:
            argv = _strip_wrappers(shlex.split(text, comments=True, posix=True))
        except ValueError:
            seg_live = _drop_quotes_and_comments(text)
            if any(shape.search(seg_live) for shape in FALLBACK_GIT_SHAPES):
                return DISCARD_MESSAGE if "--amend" not in seg_live else AMEND_MESSAGE
            if PYTHON_C.search(seg_live) and PYTHON_KILL.search(text):
                return KILL_MESSAGE
            continue
        if not argv:
            continue
        name = os.path.basename(argv[0])
        if name == "cd":
            directory = _resolve_dir(argv[1], directory) if len(argv) > 1 else os.path.expanduser("~")
            continue
        if name == "git":
            reason = _git_refusal(argv, directory)
            if reason is not None:
                return reason
        # Any python word followed by -c, wherever it sits (uv run python -c ...).
        for at, word in enumerate(argv):
            if re.fullmatch(r"python[0-9.]*", os.path.basename(word)) and "-c" in argv[at + 1 :]:
                code_at = argv.index("-c", at + 1) + 1
                if code_at < len(argv) and _python_kills(argv[code_at]):
                    return KILL_MESSAGE
                break
    return None


def refusal(command: str, depth: int = 0, cwd: str | None = None) -> str | None:
    """Return the reason to refuse ``command``, or None to let it run."""
    without_heredocs, bodies = _split_heredocs(command)
    live = _restore_live_words(_drop_quotes_and_comments(without_heredocs), without_heredocs)
    for opener, body in bodies:
        opener_live = _drop_quotes_and_comments(opener)
        if PYTHON_FED.search(opener_live) and _python_kills(body):
            return KILL_MESSAGE
        if depth < 3 and SHELL_FED.search(opener_live):
            inner = refusal(body, depth + 1, cwd)
            if inner is not None:
                return inner
    if depth < 3:
        # Found in the blanked text, so only a shell actually being run counts;
        # its argument is then read back from the original at the same offsets.
        for match in SHELL_C.finditer(live):
            inner = refusal(without_heredocs[match.start(2) : match.end(2)], depth + 1, cwd)
            if inner is not None:
                return inner
    for shape in KILL_SHAPES:
        if shape.search(live):
            return KILL_MESSAGE
    return _commands_refusal(live, without_heredocs, cwd)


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
