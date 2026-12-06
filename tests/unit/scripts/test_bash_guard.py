"""The Bash guard (.claude/hooks/bash_guard.py): one refusal and one negative control per command class."""

from __future__ import annotations

import importlib.util
import json
import shlex
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

GUARD = Path(__file__).resolve().parents[3] / ".claude" / "hooks" / "bash_guard.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("bash_guard", GUARD)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = _load()


@pytest.fixture(autouse=True)
def isolated_git_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "gitconfig"
    config.write_text("[user]\n\tname = Guard Test\n\temail = g@example.invalid\n[commit]\n\tgpgsign = false\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(config))


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


@pytest.fixture
def repos(tmp_path: Path) -> dict[str, Path]:
    """main (HEAD published to a bare remote) and a linked worktree whose HEAD is unpublished."""
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--quiet", "--bare", str(remote)], check=True)
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "--quiet", "--initial-branch=dev")
    _git(main, "config", "core.hooksPath", str(tmp_path / "no-hooks"))
    (main / "a.txt").write_text("a", encoding="utf-8")
    _git(main, "add", "a.txt")
    _git(main, "commit", "--quiet", "-m", "a")
    _git(main, "remote", "add", "origin", str(remote))
    _git(main, "push", "--quiet", "origin", "dev")
    wt = tmp_path / "wt"
    _git(main, "worktree", "add", "--quiet", "-b", "task", str(wt))
    (wt / "b.txt").write_text("b", encoding="utf-8")
    _git(wt, "add", "b.txt")
    _git(wt, "commit", "--quiet", "-m", "b")
    return {"main": main, "wt": wt, "tmp": tmp_path}


def _refused(command: str, cwd: Path | str | None = None) -> str | None:
    return guard.refusal(command, cwd=str(cwd) if cwd is not None else None)


# --- kills: unchanged rules; Python is parsed, not matched ---------------------------------


@pytest.mark.parametrize("command", ["pkill -f pytest", "killall python", "kill -- -1234", "kill 0", "ps | xargs kill"])
def test_broad_kills_are_refused(command: str) -> None:
    assert _refused(command) == guard.KILL_MESSAGE


def test_kill_of_explicit_pids_is_allowed() -> None:
    assert _refused("kill -TERM 12345 12346") is None


def test_python_heredoc_that_only_mentions_killpg_is_allowed() -> None:
    """The false positive this rework removes: an editing script whose text contains killpg."""
    command = "python3 - <<'EOF'\nsrc = 'os.killpg(proc.pid, 9)'\nprint(src.replace('9', '15'))\nEOF\n"
    assert _refused(command) is None


def test_python_heredoc_that_calls_killpg_is_refused() -> None:
    command = "python3 - <<'EOF'\nimport os\nos.killpg(4242, 9)\nEOF\n"
    assert _refused(command) == guard.KILL_MESSAGE


@pytest.mark.parametrize(
    ("code", "refused"),
    [
        ("import os; os.kill(-4242, 9)", True),
        ("import os; os.kill(0, 9)", True),
        ("import os; os.kill(4242, 15)", False),
        ("print('killpg')", False),
    ],
)
def test_python_c_is_parsed(code: str, refused: bool) -> None:
    for prefix in ("python3 -c", "uv run python -c"):
        result = _refused(f'{prefix} "{code}"')
        assert (result == guard.KILL_MESSAGE) is refused, (prefix, code, result)


def test_unparseable_python_falls_back_to_text() -> None:
    assert _refused("python3 - <<'EOF'\nos.killpg(1 2\nEOF\n") == guard.KILL_MESSAGE


# --- amend: allowed only on provably unpublished HEAD ---------------------------------------


def test_amend_of_unpublished_head_is_allowed(repos: dict[str, Path]) -> None:
    assert _refused("git commit --amend --no-edit", repos["wt"]) is None


def test_amend_of_published_head_is_refused(repos: dict[str, Path]) -> None:
    assert _refused("git commit --amend --no-edit", repos["main"]) == guard.AMEND_MESSAGE


def test_amend_target_is_read_from_dash_c_and_cd(repos: dict[str, Path]) -> None:
    elsewhere = repos["tmp"]
    assert _refused(f"git -C {repos['wt']} commit --amend --no-edit", elsewhere) is None
    assert _refused(f"git -C {repos['main']} commit --amend --no-edit", repos["wt"]) == guard.AMEND_MESSAGE
    assert _refused(f"cd {repos['wt']} && git commit --amend --no-edit", elsewhere) is None
    assert _refused(f"cd {repos['main']} && git commit --amend --no-edit", repos["wt"]) == guard.AMEND_MESSAGE


def test_amend_with_an_unreadable_target_is_refused(repos: dict[str, Path]) -> None:
    assert _refused('cd "$WT" && git commit --amend', repos["wt"]) == guard.AMEND_MESSAGE
    assert _refused("git commit --amend", None) == guard.AMEND_MESSAGE


def test_ordinary_commit_is_allowed(repos: dict[str, Path]) -> None:
    assert _refused("git commit -m 'fix --amend docs'", repos["main"]) is None


# --- discard class: refused in the main checkout only --------------------------------------

DISCARDS = [
    "git checkout -- a.txt",
    "git checkout dev -- a.txt",
    "git checkout .",
    "git checkout -f dev",
    "git restore a.txt",
    "git restore --staged --worktree a.txt",
    "git reset --hard HEAD",
    "git stash",
    "git stash push -m x",
    "git stash pop",
    "git clean -fd",
]
READ_ONLY_FORMS = [
    "git restore --staged a.txt",
    "git stash list",
    "git stash show",
    "git clean -n",
    "git clean -fdn",
    "git reset --soft HEAD~1",
]


@pytest.mark.parametrize("command", DISCARDS)
def test_discard_class_is_refused_in_main(repos: dict[str, Path], command: str) -> None:
    assert _refused(command, repos["main"]) == guard.DISCARD_MESSAGE


@pytest.mark.parametrize("command", DISCARDS)
def test_discard_class_is_left_to_the_harness_in_a_worktree(repos: dict[str, Path], command: str) -> None:
    assert _refused(command, repos["wt"]) is None


@pytest.mark.parametrize("command", READ_ONLY_FORMS)
def test_non_discarding_forms_are_allowed_in_main(repos: dict[str, Path], command: str) -> None:
    assert _refused(command, repos["main"]) is None


def test_discard_target_follows_cd_and_subshells(repos: dict[str, Path]) -> None:
    assert _refused(f"cd {repos['wt']} && git stash", repos["main"]) is None
    assert _refused(f"cd {repos['main']} && git stash", repos["wt"]) == guard.DISCARD_MESSAGE
    # A cd inside a subshell does not move the commands after it.
    assert _refused(f"(cd {repos['wt']}); git stash", repos["main"]) == guard.DISCARD_MESSAGE
    assert _refused(f"(cd {repos['wt']} && git stash)", repos["main"]) is None


def test_discard_with_an_unreadable_target_is_refused(repos: dict[str, Path]) -> None:
    assert _refused('cd "$WT" && git reset --hard', repos["wt"]) == guard.DISCARD_MESSAGE
    assert _refused(f"git --git-dir={repos['wt']}/.git reset --hard", repos["wt"]) == guard.DISCARD_MESSAGE
    assert _refused("git stash", repos["tmp"] / "not-a-repo") == guard.DISCARD_MESSAGE


@pytest.mark.parametrize(
    "command",
    [
        "echo 'git reset --hard'",
        "git commit -m 'git stash and git clean -fd explained'",
        "grep -n 'git checkout --' AGENTS.md",
        "cat <<'EOF'\ngit reset --hard\nEOF\n",
        "git log --oneline -3  # git stash",
    ],
)
def test_text_that_mentions_a_discard_is_not_refused(repos: dict[str, Path], command: str) -> None:
    assert _refused(command, repos["main"]) is None


def test_shell_c_and_fed_shells_are_checked(repos: dict[str, Path]) -> None:
    assert _refused("bash -c 'git stash'", repos["main"]) == guard.DISCARD_MESSAGE
    assert _refused("bash <<'EOF'\ngit reset --hard\nEOF\n", repos["main"]) == guard.DISCARD_MESSAGE
    assert _refused("bash -c 'git stash'", repos["wt"]) is None


# --- Python forms of a broad kill -----------------------------------------------------------

PYTHON_BROAD_KILLS = [
    'exec("import os; os.killpg(1, 9)")',
    'eval(compile("import os; os.killpg(1, 9)", "x", "exec"))',
    'import os; getattr(os, "killpg")(1, 9)',
    "from os import killpg as k; k(1, 9)",
    '__import__("os").killpg(1, 9)',
    "import os; os.kill(~0, 9)",
    'import subprocess; subprocess.run(["pkill", "-f", "x"])',
    'import subprocess; subprocess.run("killall x", shell=True)',
    'import os; os.system("kill -- -12")',
    'import os; os.execvp("pkill", ["pkill", "x"])',
    'import subprocess; subprocess.run(args=["pkill", "-f", "x"])',
    'import subprocess; subprocess.run(["x", "-f", "y"], executable="pkill")',
    'import subprocess; subprocess.run(["sh", "-c", "pkill -f x"])',
    # a git command earlier in the same line must not hide the kill after it
    "import subprocess; subprocess.run(\"git stash; python3 -c 'import os; os.killpg(1, 9)'\", shell=True)",
]
PYTHON_NOT_KILLS = [
    "src = 'os.killpg(proc.pid, 9)'; print(src)",
    "import os; os.kill(4242, 15)",
    "import os; pid = 4242; os.kill(pid, 15)",
    "print('pkill -f x is refused')",
    'import subprocess; subprocess.run(["kill", "-TERM", "4242"])',
    'import subprocess; subprocess.run(["ls"], cwd="pkill")',
    'import subprocess; subprocess.run("ls -l", shell=True, executable="/bin/bash")',
    'import subprocess; subprocess.run(["sh", "-c", "echo pkill"])',
]


@pytest.mark.parametrize("code", PYTHON_BROAD_KILLS)
def test_python_forms_of_a_broad_kill_are_refused(code: str) -> None:
    assert _refused(f"python3 - <<'EOF'\n{code}\nEOF\n") == guard.KILL_MESSAGE
    assert _refused(f"python3 -c {shlex.quote(code)}") == guard.KILL_MESSAGE


@pytest.mark.parametrize("code", PYTHON_NOT_KILLS)
def test_python_that_is_not_a_broad_kill_is_allowed(code: str) -> None:
    assert _refused(f"python3 - <<'EOF'\n{code}\nEOF\n") is None


# --- runners, environment and directory changes ---------------------------------------------
# Each case: (command with {main}/{wt}/{tmp} placeholders, cwd key, refused?).

READ_THROUGH_CASES = [
    # a runner or keyword in front of git
    ("timeout 9 git commit --amend --no-edit", "main", True),
    ("timeout -k 5 9 git stash", "main", True),
    ("sudo -u nobody git stash", "main", True),
    ("nice -n 5 git stash", "main", True),
    ("env -u X git stash", "main", True),
    ("flock /dev/null git stash", "main", True),
    ("taskset -c 1 git stash", "main", True),
    ("xargs git stash < /dev/null", "main", True),
    ("if git stash; then :; fi", "main", True),
    ("! git reset --hard", "main", True),
    ("while git stash; do :; done", "main", True),
    ("sudo bash -c 'git stash'", "main", True),
    ("timeout 9 sh -c 'git reset --hard'", "main", True),
    ("env sh <<'EOF'\ngit stash\nEOF\n", "main", True),
    ("nice -n 5 eval git stash", "main", True),
    ("sudo bash -c 'git stash'", "wt", False),
    ("env sh <<'EOF'\ngit status\nEOF\n", "main", False),
    # shell options that take a value before -c
    ("bash -o pipefail -c 'git stash'", "main", True),
    ("bash --rcfile /dev/null -c 'git stash'", "main", True),
    ("bash -O extglob -ec 'git reset --hard'", "main", True),
    ("bash -o pipefail -c 'git stash'", "wt", False),
    ("bash -o pipefail -c 'git status'", "main", False),
    ("bash -c -e 'git stash'", "main", True),
    ("bash -co pipefail 'git stash'", "main", True),
    ("bash -c -o pipefail -- 'git reset --hard'", "main", True),
    ("bash -o pipefail -ce 'git status'", "main", False),
    ("bash -c -e 'git stash'", "wt", False),
    # a segment the tokenizer cannot read: a nested shell's git is judged as unknown
    ("bash -c 'git stash' $'a\\'b'", "wt", True),
    ("bash -c 'git status' $'a\\'b'", "wt", False),
    ("timeout 9 git stash", "wt", False),
    ("nice -n 5 git status", "main", False),
    ("echo git stash", "main", False),
    ("grep -n git stash notes.txt", "main", False),
    # the repository named by the environment or by configuration
    ("GIT_DIR={main}/.git git reset --hard", "wt", True),
    ("env GIT_WORK_TREE={main} git stash", "wt", True),
    ("export GIT_DIR={main}/.git; git stash", "wt", True),
    ("GIT_DIR={main}/.git; git stash", "wt", True),
    ("git -c core.worktree={main} stash", "wt", True),
    ("GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.worktree GIT_CONFIG_VALUE_0={main} git stash", "wt", True),
    ("git --config-env=core.worktree=V stash", "wt", True),
    ("GIT_DIR={main}/.git bash -c 'git stash'", "wt", True),
    ("GIT_EDITOR=true git stash", "wt", False),
    ("git -c color.ui=never stash", "wt", False),
    # a directory change counts only where its effect on the next command is certain
    ("cd {wt} | git stash", "main", True),
    ("cd {wt} || git stash", "main", True),
    ("cd {wt} & git stash", "main", True),
    ("cd {tmp}/missing; git stash", "wt", True),
    ("pushd {main} && git reset --hard", "wt", True),
    ("pushd {wt} >/dev/null && popd && git stash", "main", True),
    ("cd {main} && bash -c 'git stash'", "wt", True),
    ("cd {main} && bash <<'EOF'\ngit stash\nEOF\n", "wt", True),
    ("cd {main} 2>&1 && git stash", "wt", True),
    ("cd {wt} && git stash", "main", False),
    ("cd {wt}; git stash", "main", False),
    ("cd {wt} 2>/dev/null && git stash 2>&1", "main", False),
    ("pushd {wt} && git stash", "main", False),
    ("cd {wt} && bash -c 'git stash'", "main", False),
    ("cd {wt} && bash <<'EOF'\ngit stash\nEOF\n", "main", False),
]


@pytest.mark.parametrize(("template", "where", "refused"), READ_THROUGH_CASES)
def test_target_is_read_through_runners_environment_and_directory_changes(
    repos: dict[str, Path], template: str, where: str, refused: bool
) -> None:
    command = template.format(main=repos["main"], wt=repos["wt"], tmp=repos["tmp"])
    result = _refused(command, repos[where])
    assert (result is not None) is refused, (command, where, result)


# --- the hook entry point -----------------------------------------------------------------


def test_hook_exit_codes_and_cwd_from_payload(repos: dict[str, Path]) -> None:
    def run(command: str, cwd: Path) -> subprocess.CompletedProcess[str]:
        payload = json.dumps({"tool_input": {"command": command}, "cwd": str(cwd)})
        return subprocess.run([sys.executable, "-I", str(GUARD)], input=payload, capture_output=True, text=True, check=False, timeout=60)

    refused = run("git stash", repos["main"])
    assert refused.returncode == 2
    assert refused.stderr.startswith("BLOCKED by .claude/hooks/bash_guard.py:")
    assert run("git stash", repos["wt"]).returncode == 0
    assert run("ls", repos["main"]).returncode == 0
