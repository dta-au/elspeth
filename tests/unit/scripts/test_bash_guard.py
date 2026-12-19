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


def _load(path: Path = GUARD) -> ModuleType:
    spec = importlib.util.spec_from_file_location("bash_guard", path)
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


def test_amend_as_message_before_redirection_is_allowed(repos: dict[str, Path]) -> None:
    assert _refused("git commit -m --amend>/dev/null", repos["main"]) is None


# --- hooks: refused in every checkout ------------------------------------------------------

UPPERCASE_HOOKS_OVERRIDE = "git -c CORE.HOOKSPATH=/dev/null merge b"
MERGE_NO_STAT = "git merge -n b"
HOOKS_PATH_READ = "git config core.hooksPath"
ABBREVIATED_NO_VERIFY = "git commit --no-ver -m x"
HOOKS_PATH_AS_CONFIG_VALUE = "GIT_CONFIG_PARAMETERS=\"'user.name=core.hooksPath'\" git status"
GIT_AS_RUNNER_ARGUMENT = "env echo git commit --no-verify"


@pytest.mark.parametrize(
    ("command", "spelling"),
    [
        ("git -c core.hooksPath=/dev/null commit -m x", "-c core.hooksPath"),
        (UPPERCASE_HOOKS_OVERRIDE, "-c CORE.HOOKSPATH"),
        ("git -c 'core.hooksPath=' status", "-c core.hooksPath"),
        ("GIT_CONFIG_PARAMETERS=\"'core.hooksPath=/dev/null'\" git commit -m x", "GIT_CONFIG_PARAMETERS"),
        ("export GIT_CONFIG_PARAMETERS=\"'core.hooksPath=/dev/null'\"", "GIT_CONFIG_PARAMETERS"),
        ("declare -rx GIT_CONFIG_KEY_1=core.hooksPath", "GIT_CONFIG_KEY_1"),
        ("typeset -x GIT_CONFIG_PARAMETERS=\"'user.name=x' 'CORE.HOOKSPATH'='/dev/null'\"", "GIT_CONFIG_PARAMETERS"),
        ("GIT_CONFIG_PARAMETERS=\"'core.hooksPath=/dev/null'\" ;", "GIT_CONFIG_PARAMETERS"),
        ("GIT_CONFIG_KEY_1=core.hooksPath ;", "GIT_CONFIG_KEY_1"),
        (
            "env GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/dev/null git commit -m x",
            "GIT_CONFIG_KEY_0",
        ),
        ("git config core.hooksPath /dev/null", "core.hooksPath"),
        ("git config --local core.hooksPath /dev/null", "core.hooksPath"),
        ("git config core.hooksPath '-'", "core.hooksPath"),
        ("git config core.hooksPath '>file'", "core.hooksPath"),
        ("git config --file settings --add CORE.HOOKSPATH /dev/null", "CORE.HOOKSPATH"),
        ("git config set --local core.hooksPath ''", "core.hooksPath"),
        ("git config --comment x core.hooksPath /dev/null", "core.hooksPath"),
        ("git config -fsettings --replace-all core.hooksPath /dev/null", "core.hooksPath"),
        ("git config set --fixed-value --value old core.hooksPath /dev/null", "core.hooksPath"),
        ("git config --rename-section CORE saved", "CORE"),
        ("git config rename-section saved core", "core"),
        ("git config --remove-section core", "core"),
        ("git config --remove-sec core", "core"),
        ("git -c alias.ci='commit --no-verify' ci -m x", "-c alias.ci"),
        ("git -c alias.ci='commit --no-v' ci -m x", "-c alias.ci"),
        ("git -c alias.ci='-c core.hooksPath=/dev/null commit' ci -m x", "-c alias.ci"),
        ("git -c include.path=/x commit -m y", "-c include.path"),
        ("git -c 'includeIf.onbranch:dev.path=/x' commit -m y", "-c includeIf.onbranch:dev.path"),
        ("git commit --no-verify -m x", "--no-verify"),
        (ABBREVIATED_NO_VERIFY, "--no-ver"),
        ("git commit --no-v=1 -m x", "--no-v=1"),
        ("git push --no-verify", "--no-verify"),
        ("git merge -m x --no-verify b", "--no-verify"),
        ("git am -m --no-verify p.patch", "--no-verify"),
        ("git rebase --no-verify b", "--no-verify"),
        ("git cherry-pick --no-verify b", "--no-verify"),
        ("git revert --no-verify b", "--no-verify"),
        ("git pull --no-verify", "--no-verify"),
        ("git pull -j --no-verify", "--no-verify"),
        ("git pull --jobs --no-verify", "--no-verify"),
        ("git commit -S -n -m x", "-n"),
        ("git commit -u --no-verify -m x", "--no-verify"),
        ("git commit -n -m x", "-n"),
        ("git commit -nm x", "-nm"),
        ("git commit -an", "-an"),
        ("git commit -anm x", "-anm"),
        ("cd /some/dir && git -c core.hooksPath=/dev/null commit -m y", "-c core.hooksPath"),
        ("bash -c 'git commit --no-verify -m x'", "--no-verify"),
        ("git --config-env=core.hooksPath=HP commit -m x", "--config-env=core.hooksPath"),
        ("git --config-e=core.hooksPath=HP commit -m x", "--config-e=core.hooksPath"),
        ("git --config-en core.hooksPath=HP commit -m x", "--config-en core.hooksPath"),
        ("timeout 9 sudo git commit --no-verify", "--no-verify"),
        ("env -u git git commit --no-verify", "--no-verify"),
        ("xargs git push --no-verify < /dev/null", "--no-verify"),
        ("git config core.hooksPath >(cat)", "core.hooksPath"),
        ("cat < <(git commit --no-verify)", "--no-verify"),
        ("eval git commit --no-verify", "--no-verify"),
        ("sh <<'EOF'\ngit commit --no-verify\nEOF\n", "--no-verify"),
    ],
)
def test_hook_bypasses_are_refused(command: str, spelling: str) -> None:
    assert _refused(command) == guard.HOOKS_MESSAGE.format(spelling=spelling)


def test_hook_bypass_is_refused_in_a_worktree(repos: dict[str, Path]) -> None:
    assert _refused("git commit --no-verify", repos["wt"]) == guard.HOOKS_MESSAGE.format(spelling="--no-verify")


@pytest.mark.parametrize(
    "command",
    [
        'git commit -m "why --no-verify is banned"',
        'git commit -m "--no-verify"',
        'git commit -m x > "--no-verify"',
        "git commit --message -n",
        "git commit --mess --no-verify",
        "git commit -mn",
        "git commit -uno",
        "git commit -m x -- -n --no-verify",
        "git log --grep=no-verify",
        MERGE_NO_STAT,
        "git merge -m --no-verify b",
        "git push -n",
        "git clean -n",
        "git config --get core.hooksPath",
        HOOKS_PATH_READ,
        "git config core.hooksPath >/dev/null",
        "git config core.hooksPath 2>|/dev/null",
        "git config core.hooksPath > >(cat)",
        "git config core.hooksPath < <(cat)",
        "git config --get-all core.hooksPath",
        "git config --list",
        "git config --show-origin core.hooksPath",
        "git config get core.hooksPath",
        "git config get --url x --value core.hooksPath user.name",
        "git config --file settings core.hooksPath",
        "git config --comment core.hooksPath user.name x",
        "git config --unset core.hooksPath",
        "git config unset core.hooksPath",
        "git config --remove-section other",
        "git -c user.name=x commit -m y",
        HOOKS_PATH_AS_CONFIG_VALUE,
        "export GIT_CONFIG_PARAMETERS=\"'user.name=core.hooksPath'\"",
        "declare GIT_CONFIG_KEY_0=core.hooksPath",
        "export -n GIT_CONFIG_KEY_0=core.hooksPath",
        "echo git commit --no-verify",
        GIT_AS_RUNNER_ARGUMENT,
        "timeout 9 sudo -u git echo git commit --no-verify",
        "flock /dev/null echo git commit --no-verify",
        "xargs -a git echo git commit --no-verify",
        "command -v git --no-verify",
        "cat <<'EOF'\ngit commit --no-verify\nEOF\n",
    ],
)
def test_commands_that_do_not_bypass_hooks_are_allowed(command: str) -> None:
    assert _refused(command) is None


def _load_mutant(tmp_path: Path, old: str, new: str) -> ModuleType:
    source = GUARD.read_text(encoding="utf-8")
    assert source.count(old) == 1
    path = tmp_path / GUARD.name
    path.write_text(source.replace(old, new, 1), encoding="utf-8")
    return _load(path)


@pytest.mark.parametrize(
    ("command", "spelling", "refused", "old", "new"),
    [
        pytest.param(
            UPPERCASE_HOOKS_OVERRIDE,
            "-c CORE.HOOKSPATH",
            True,
            "return key.lower() == _HOOKS_PATH",
            "return key == _HOOKS_PATH",
            id="case-sensitive-hooks-key",
        ),
        pytest.param(
            MERGE_NO_STAT,
            "-n",
            False,
            'if sub == "commit" and option == "n":',
            'if option == "n":',
            id="short-no-verify-on-other-subcommands",
        ),
        pytest.param(
            HOOKS_PATH_READ,
            "core.hooksPath",
            False,
            "if len(operands) > 1 and _is_hooks_path(operands[0]):",
            "if operands and _is_hooks_path(operands[0]):",
            id="bare-config-read-is-a-write",
        ),
        pytest.param(
            ABBREVIATED_NO_VERIFY,
            "--no-ver",
            True,
            'return option.startswith("--no-v") and "--no-verify".startswith(option)',
            'return option == "--no-verify"',
            id="exact-no-verify-only",
        ),
        pytest.param(
            HOOKS_PATH_AS_CONFIG_VALUE,
            "GIT_CONFIG_PARAMETERS",
            False,
            'if name == "GIT_CONFIG_PARAMETERS" and _hooks_parameter(value):',
            'if name == "GIT_CONFIG_PARAMETERS" and _HOOKS_PATH in value.lower():',
            id="config-parameters-substring-match",
        ),
        pytest.param(
            GIT_AS_RUNNER_ARGUMENT,
            "--no-verify",
            False,
            "i = command_at",
            'i = next((j for j in range(command_at, len(words)) if os.path.basename(words[j]) == "git"), command_at)',
            id="scan-runner-arguments-for-git",
        ),
    ],
)
def test_hook_bypass_controls_detect_mutants(tmp_path: Path, command: str, spelling: str, refused: bool, old: str, new: str) -> None:
    reason = guard.HOOKS_MESSAGE.format(spelling=spelling)
    assert _refused(command) == (reason if refused else None)
    assert _load_mutant(tmp_path, old, new).refusal(command) == (None if refused else reason)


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
    "import os; os.kill(-1 * pg, 9)",
    "import os; os.kill(-pg if pg else pid, 9)",
    "import builtins\nbuiltins.exec('import os; os.killpg(1, 9)')",
    "import sys\nsys.modules['builtins'].exec('import os; os.killpg(1, 9)')",
    "import builtins\ngetattr(builtins, 'exec')('import os; os.killpg(1, 9)')",
    "import os; os.kill(not pid, 9)",
    "import os; os.kill(pid == other, 9)",
    "import os; os.kill(pid or 0, 9)",
    "import builtins as b\ns = 'import os; os.killpg(1, 9)'\nb.eval(s)",
    "import builtins as b\nrun = b.eval\nrun(\"__import__('os').killpg(1, 9)\")",
    "import builtins\nvars(builtins)['exec']('import os; os.killpg(1, 9)')",
    "import builtins\nbuiltins.__dict__['eval'](\"__import__('os').killpg(1, 9)\")",
    "f = exec\nf('import os; os.killpg(1, 9)')",
    "import builtins\nf = getattr(builtins, 'ex' + 'ec')\nf('import os; os.killpg(1, 9)')",
    "import sys\nsys.modules['builtins'].exec('import os; os.k' 'illpg(1, 9)')",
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
    "import re\nPAT = re.compile('killpg(')\nprint(PAT.pattern)",
    "model.eval()\nprint('use os.killpg(pgid, 9) never')",
    "import os; os.kill(pids[-1], 15)",
    "import os; os.kill(pid if pid != -1 else other, 15)",
    "import os; os.kill(+pid, 15)",
    "import os; os.kill(pid or other, 15)",
    "d = {}\nd['run'] = print\nd['run']('see the os.killpg docs')",
    "exec('print(1)')\nprint('never os.killpg(pgid, 9)')",
    "model.train()\nmodel.eval()\nprint('never os.killpg(pgid, 9)')",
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
    ("env cd {wt}; git stash", "main", True),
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


# --- command substitutions, comments, heredoc delimiters -----------------------------------
# A substitution runs as its own command (judged with the directory unknown); the outer
# command reads it as one opaque word.

SUBSTITUTION_CASES = [
    # the substitution names the target: unknown, so refused even in a worktree
    ('git -C "$(git rev-parse --show-toplevel)" checkout -- .', "main", True),
    ("git -C $(pwd) reset --hard", "main", True),
    ("git -C `pwd` reset --hard", "main", True),
    ('git -C "$(pwd)" reset --hard', "wt", True),
    ('cd "$(git -C {main} rev-parse --show-toplevel)" && git stash', "wt", True),
    ('cd "`echo {main}`" && git reset --hard', "wt", True),
    # a kill inside a substitution, quoted or not
    ('echo "$(pkill -f pytest)"', "wt", True),
    ('out="$(pkill -c -f pytest)"', "wt", True),
    ('echo "`pkill -f x`"', "wt", True),
    ("echo $(pkill -f pytest)", "wt", True),
    # a substitution as an ordinary argument does not change the judgement
    ("git commit --amend --no-edit -m \"$(cat <<'EOF'\nmsg (with parens)\nEOF\n)\"", "wt", False),
    ("git commit --amend --no-edit -m \"$(cat <<'EOF'\nmsg\nEOF\n)\"", "main", True),
    ('git commit --amend -m "fix: $(git log -1 --format=%s)"', "wt", False),
    ('git reset --hard "$(git merge-base HEAD dev)"', "wt", False),
    ('cd {wt} && git reset --hard "$(git rev-parse HEAD)"', "main", False),
    ('git restore --source "$(git merge-base HEAD dev)" a.txt', "wt", False),
    ('git stash push -m "wip $(date)"', "wt", False),
    ("git stash push -m wip-$(date +%s)", "wt", False),
    ('echo "$(git stash list)"', "main", False),
    ('n="$(git stash list | wc -l)"', "main", False),
    ("echo $((1 + 2)) && git status", "main", False),
    # a "#" inside a word is not a comment
    ("git checkout HEAD~0#c -- .", "main", True),
    ("git log --oneline fix#3", "main", False),
    # "checkout <ref> --" with no path after it discards nothing
    ("git checkout dev --", "main", False),
    # an amend after a push in the same line amends published history
    ("git push origin HEAD && git commit --amend --no-edit", "wt", True),
    # heredoc delimiters as the shell accepts them; a here-string is not a heredoc
    ("cat > notes.md <<'END-NOTES'\ngit reset --hard\nEND-NOTES\n", "main", False),
    ("cat > notes.md <<'END-NOTES'\npkill -f x\nEND-NOTES\n", "wt", False),
    ("python3 - <<'PY-END'\nimport os; os.killpg(1, 9)\nPY-END\n", "wt", True),
    ("python3 - <<\\EOF\nimport os; os.killpg(1, 9)\nEOF\n", "wt", True),
    ('cat <<"A B"\ngit stash\nA B\n', "main", False),
    # a shift or a quoted "<<" is not a heredoc: the next line is still judged
    ("echo $((1 << 20))\ngit reset --hard", "main", True),
    ("grep -n '<<' f; echo 'x'\ngit stash", "main", True),
    # kill with a substituted pid is a kill; a variable pid is not
    ("kill $(pgrep -f pytest)", "wt", True),
    ("kill -9 `pgrep -f pytest`", "wt", True),
    ('kill -TERM "$(cat server.pid)"', "wt", True),
    ("kill $SERVER_PID", "wt", False),
    # git inside a substitution runs in the directory in force where it stands
    ("out=$(git stash 2>&1)", "wt", False),
    ("r=$(git -C {wt} reset --hard HEAD)", "main", False),
    ("echo $(git -C {wt} stash)", "main", False),
    ("out=$(git stash 2>&1)", "main", True),
    ("cd {main} && echo $(git stash)", "wt", True),
    # a GIT_* redirect makes the target unknown inside substitutions and nested shells too
    ("export GIT_DIR={main}/.git; echo $(git -C {wt} reset --hard)", "wt", True),
    ("GIT_DIR={main}/.git bash -c 'git -C {wt} stash'", "wt", True),
    # "$((" running a subshell, a case inside a substitution, nesting in arithmetic
    ("echo $((cd {main}; git stash) )", "wt", True),
    ("echo $(case a in a) git stash;; esac)", "main", True),
    ("echo $(if true; then case a in a) git stash;; esac; fi)", "main", True),
    # "case" as an ordinary word does not hold a substitution open
    ('echo "$(echo case x)" && git -C {main} stash', "wt", True),
    ("echo $(echo case x) && git stash", "wt", False),
    ("echo $(( $(git -C {main} stash | wc -l) + 1 ))", "wt", True),
    ("echo $(( $(pkill -f x) + 1 ))", "wt", True),
    # a newline inside quotes does not end the command
    ("python3 -c 'import os\nos.killpg(1, 9)'", "wt", True),
    ("bash -c 'echo a\npkill -f x'", "wt", True),
    ("python3 -c 'import os\nprint(os.getpid())'", "wt", False),
    ("git commit -m 'subject\n\ngit stash pop and reset --hard are mentioned'", "main", False),
    # a dry-run push publishes nothing
    ("git push --dry-run origin HEAD && git commit --amend --no-edit", "wt", False),
]


@pytest.mark.parametrize(("template", "where", "refused"), SUBSTITUTION_CASES)
def test_substitutions_comments_and_heredoc_delimiters(repos: dict[str, Path], template: str, where: str, refused: bool) -> None:
    command = template.replace("{main}", str(repos["main"])).replace("{wt}", str(repos["wt"]))
    result = _refused(command, repos[where])
    assert (result is not None) is refused, (command, where, result)


def test_unreadable_target_refusal_names_a_working_form(repos: dict[str, Path]) -> None:
    result = _refused('cd "$(git rev-parse --show-toplevel)" && git reset --hard', repos["wt"])
    assert result == guard.DISCARD_MESSAGE
    assert "git -C <absolute worktree path>" in result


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


# --- cleanup: the guard's own repository, including linked worktrees -------------------------


@pytest.fixture
def cleanup_guard(repos: dict[str, Path]) -> ModuleType:
    path = repos["main"] / ".claude" / "hooks" / "bash_guard.py"
    path.parent.mkdir(parents=True)
    path.write_bytes(GUARD.read_bytes())
    return _load(path)


@pytest.mark.parametrize("where", ["main", "wt"])
@pytest.mark.parametrize(
    "template",
    [
        "git worktree remove {wt}",
        "git worktree remove --force {wt}",
        "git branch -D x",
        "git branch -d -f x",
        "git branch -df x",
        "git branch -fd x",
        "git branch --delete --force x",
        "git branch -d --force x",
        "git branch -rD x",
        "git branch -Dr x",
        "git branch --del --forc x",
        "git branch --d -f x",
    ],
)
def test_cleanup_is_refused_in_both_checkouts(cleanup_guard: ModuleType, repos: dict[str, Path], where: str, template: str) -> None:
    command = template.format(wt=shlex.quote(str(repos["wt"])))
    result = cleanup_guard.refusal(command, cwd=str(repos[where]))
    assert result == cleanup_guard.CLEANUP_MESSAGE
    assert "scripts/worktree-cleanup.sh" in result


@pytest.fixture
def other_repo(tmp_path: Path) -> Path:
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "--quiet")
    return other


def test_cleanup_follows_command_target(cleanup_guard: ModuleType, repos: dict[str, Path], other_repo: Path) -> None:
    main = shlex.quote(str(repos["main"]))
    wt = shlex.quote(str(repos["wt"]))
    for command in (f"git -C {main} worktree remove {wt}", f"cd {main} && git branch -D x"):
        assert cleanup_guard.refusal(command, cwd=str(other_repo)) == cleanup_guard.CLEANUP_MESSAGE
    assert cleanup_guard.refusal("git branch -D x", cwd=str(other_repo)) is None
    assert cleanup_guard.refusal(f"git -C {shlex.quote(str(other_repo))} branch -D x", cwd=str(repos["main"])) is None
    assert cleanup_guard.refusal("git worktree remove y", cwd=str(other_repo)) is None


@pytest.mark.parametrize("command", ["bash -c 'git branch -D x'", "git status; git worktree remove y"])
def test_cleanup_in_shell_commands_is_refused(cleanup_guard: ModuleType, repos: dict[str, Path], command: str) -> None:
    assert cleanup_guard.refusal(command, cwd=str(repos["wt"])) == cleanup_guard.CLEANUP_MESSAGE


@pytest.mark.parametrize(
    "command",
    [
        "git branch -d x",
        "git branch -f x HEAD",
        "git branch -m x y",
        "git branch --list",
        "git branch -- -D",
        "git branch -d -- -f",
        "git worktree list",
        "git worktree add y",
        "git worktree prune",
    ],
)
def test_non_cleanup_forms_are_allowed(cleanup_guard: ModuleType, repos: dict[str, Path], command: str) -> None:
    assert cleanup_guard.refusal(command, cwd=str(repos["main"])) is None


@pytest.mark.parametrize("command", ["git --git-dir=$X branch -D x", 'git -C "$(pwd)" worktree remove y'])
def test_cleanup_with_unknown_target_is_refused(cleanup_guard: ModuleType, other_repo: Path, command: str) -> None:
    assert cleanup_guard.refusal(command, cwd=str(other_repo)) is not None


def test_cleanup_outside_a_repository_is_refused(cleanup_guard: ModuleType, tmp_path: Path) -> None:
    assert cleanup_guard.refusal("git branch -D x", cwd=str(tmp_path)) == cleanup_guard.CLEANUP_MESSAGE
