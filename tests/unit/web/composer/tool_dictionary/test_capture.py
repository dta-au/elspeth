"""Observation lifecycle checks use the index and an isolated checkout."""

from __future__ import annotations

import json
import re
import shutil
import sys
from pathlib import Path

import pytest
import yaml
from scripts.cicd import composer_tool_page
from scripts.cicd.check_composer_tool_dictionary import completeness, main
from scripts.cicd.composer_tool_page import PAGE_PATH

from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tool_dictionary.records import ObservationRef
from elspeth.web.composer.tool_dictionary.yaml_contracts import WITNESS_ROOT, OutOfReach, parse_entry_text
from tests.unit.web.composer.tool_dictionary.binder import FRAMING_TESTS, GUARDS
from tests.unit.web.composer.tool_dictionary.blocks import fold, unfold
from tests.unit.web.composer.tool_dictionary.capture import audit_observations, write_candidate
from tests.unit.web.composer.tool_dictionary.test_base import _WITNESS_PATH, _envelope, _git, _repo, _stated_case, _with_cases

_TOOL = ToolId("set_metadata")
_CASE = "empty_patch"
_VARIANT = "direct.default"
_RAW = _envelope(_VARIANT)
_CLAIM = _with_cases(_stated_case(_CASE, _VARIANT), f"      - id: {_CASE}\n")


# What a claim on the base says of its own predecessor. A successor names the claim itself.
_REPLACES = re.compile(r"^    replaces:\n(?:      .*\n)+", re.M)


def _checkout(tmp_path: Path) -> tuple[Path, Path]:
    """A repository with the real claims, approved files and page, and with the code and the tests that they cite."""
    root = Path(__file__).resolve().parents[5]
    repo, _ = _repo(tmp_path, baseline=None)
    config = Path("config/cicd")
    shutil.copytree(root / config / "composer-tool-contracts", repo / config / "composer-tool-contracts")
    shutil.copyfile(root / config / "composer-tool-contract-backlog.yaml", repo / config / "composer-tool-contract-backlog.yaml")
    if (root / WITNESS_ROOT).exists():
        shutil.copytree(root / WITNESS_ROOT, repo / WITNESS_ROOT)
    # The claims cite Composer modules and tests, and the check reads both in the same checkout.
    composer = Path("src/elspeth/web/composer")
    shutil.copytree(root / composer, repo / composer, ignore=shutil.ignore_patterns("__pycache__"))
    texts = [entry.read_text(encoding="utf-8") for entry in (root / config / "composer-tool-contracts").rglob("*.yaml")]
    tests = {*(name.partition("::")[0] for name in GUARDS), FRAMING_TESTS} | {
        path for text in texts for path in re.findall(r"tests/[\w/]+\.py", text)
    }
    modules = {f"src/{name.replace('.', '/')}.py" for text in texts for name in re.findall(r"module: (elspeth\.[\w.]+)", text)}
    for cited in sorted(tests | modules):
        (repo / cited).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / cited, repo / cited)
    public = repo / PAGE_PATH
    public.parent.mkdir(parents=True)
    shutil.copyfile(root / PAGE_PATH, public)
    # Reviewed claims name the placeholder that they replaced, so that the base has to hold the dictionary.
    _git(repo, "add", "--", str(config), "tests/fixtures")
    _git(repo, "commit", "-qm", "reviewed claims")
    return repo, public


def test_dictionary_command_checks_the_index_and_approved_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, public = _checkout(tmp_path)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    args = ["--root", str(repo), "--dictionary-base", _git(repo, "rev-parse", "HEAD")]
    assert main(args) == 0
    capsys.readouterr()
    reviewed = public.read_text(encoding="utf-8")
    public.write_text(reviewed.replace("| `set_metadata` |", "| `set_metadata_old` |"), encoding="utf-8")
    assert main(args) == 1
    assert "differs from the live tools" in capsys.readouterr().err
    assert main([*args, "--write-page"]) == 0
    assert public.read_text(encoding="utf-8") == reviewed
    candidate = write_candidate(repo, _TOOL, _CASE, _RAW)
    _git(repo, "add", "-f", "--", str(candidate))
    assert main(args) == 1
    assert "tracked candidate" in capsys.readouterr().err
    _git(repo, "rm", "--cached", "--", str(candidate))
    orphan = repo / WITNESS_ROOT / _TOOL.value / "orphan.json"
    orphan.parent.mkdir(parents=True, exist_ok=True)
    orphan.write_bytes(_envelope(_VARIANT, case_id="orphan"))
    assert main(args) == 1
    assert "orphan" in capsys.readouterr().err
    orphan.unlink()
    assert main(args) == 0
    # A malformed recording must identify the file, call and field.
    recorded = repo / WITNESS_ROOT / "get_expression_grammar/read.json"
    whole = recorded.read_text(encoding="utf-8")
    for part, field, change in (("resources", "changed", "is missing"), ("wire", "sent_at", "is unknown"), ("", "evidence", "is missing")):
        document = json.loads(whole)
        document["variants"] = unfold(document)
        call = document["variants"][0]["steps"][0]
        place = call[part] if part else call
        if change == "is missing":
            del place[field]
        else:
            place[field] = None
        document["variants"], document["blocks"] = fold(document["variants"])
        recorded.write_text(json.dumps(document), encoding="utf-8")
        assert main(args) == 1
        name = f"{part}/{field}" if part else field
        said = f"{recorded.relative_to(repo)}: {document['variants'][0]['variant_id']}: call 1: {name} {change}. Record this case again"
        assert said in capsys.readouterr().err
    recorded.write_text(whole, encoding="utf-8")
    # Without these tests the approved files, the shared exception and the tests of the claims are held to nothing.
    folder = "tests/unit/web/composer/tool_dictionary"
    for name in (
        f"{folder}/test_approved_observations.py::test_an_approved_file_shows_what_the_tool_does_today",
        f"{folder}/test_approved_observations.py::test_every_file_that_the_claims_name_is_held_to_the_tool",
        f"{folder}/test_named_tests.py::test_pytest_runs_every_test_that_the_dictionary_names",
        f"{folder}/test_q1b_framing.py::test_identifiable_framing",
    ):
        file, _, test = name.partition("::")
        path = repo / file
        whole = path.read_text(encoding="utf-8")
        for changed in (
            None,
            whole.replace(f"def {test}", "def test_nothing"),
            re.sub(rf"^((async )?def {test}\b)", r"@pytest.mark.skip\n\1", whole, flags=re.M),
        ):
            assert changed != whole
            path.unlink() if changed is None else path.write_text(changed, encoding="utf-8")
            assert main(args) == 1
            assert re.search(r"names a test that (does not exist|is not run)", capsys.readouterr().err)
        path.write_text(whole, encoding="utf-8")
    assert main(args) == 0
    shared = repo / "config/cicd/composer-tool-contracts/shared.yaml"
    shared.write_text(shared.read_text(encoding="utf-8").replace("Web sends feedback.", "Web sends no feedback."), encoding="utf-8")
    capsys.readouterr()
    assert main(args) == 1
    assert "shared claim meaning changed" in capsys.readouterr().err


def test_the_dictionary_is_complete_only_with_every_tool_and_without_an_open_question() -> None:
    assert completeness(55, 55, 0, 0, 0) == "shared_questions=0 out_of_reach=0 not_sent=0 complete=yes"
    assert completeness(55, 55, 1, 0, 0) == "shared_questions=1 out_of_reach=0 not_sent=0 complete=no"
    assert completeness(54, 55, 0, 0, 0) == "shared_questions=0 out_of_reach=0 not_sent=0 complete=no"
    assert completeness(55, 55, 0, 7, 0) == "shared_questions=0 out_of_reach=7 not_sent=0 complete=yes"
    assert completeness(55, 55, 0, 0, 19) == "shared_questions=0 out_of_reach=0 not_sent=19 complete=yes"


def _with_question(shared: str, rule: str, qualname: str) -> str:
    """The shared file with one more open question. The text of a rule may hold any character."""
    document = yaml.safe_load(shared)
    question = {
        "id": "turn.asked_here",
        "kind": "teaching",
        "basis": {"kind": "finding", "question": "Is it asked here?"},
        "rule": rule,
        "implementation_owner": {"module": "elspeth.web.composer.tool_offer", "qualname": qualname},
        "applies": {"selector": "web_turn"},
    }
    return yaml.safe_dump({**document, "claims": [*document["claims"], question]}, sort_keys=False)


def test_dictionary_command_counts_an_open_shared_question_and_keeps_the_tool_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, public = _checkout(tmp_path)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    shared = repo / "config/cicd/composer-tool-contracts/shared.yaml"
    whole, page = shared.read_text(encoding="utf-8"), public.read_text(encoding="utf-8")
    args = ["--root", str(repo), "--dictionary-base", _git(repo, "rev-parse", "HEAD")]
    assert main(args) == 0
    before = capsys.readouterr().out
    (count,) = re.findall(r"^shared_questions=(\d+) out_of_reach=5 not_sent=622 complete=no$", before, re.M)

    def ask(rule: str, qualname: str) -> None:
        shared.write_text(_with_question(whole, rule, qualname), encoding="utf-8")

    ask("The Web sends a request.", "ToolOffer")
    assert main(args) == 1
    assert "differs from the live tools" in capsys.readouterr().err
    assert main([*args, "--write-page"]) == 0
    after = capsys.readouterr().out
    assert f"\nshared_questions={int(count) + 1} out_of_reach=5 not_sent=622 complete=no\n" in after
    # No tool loses its verdict by it, and the page shows the question.
    assert re.findall(r"^tools=.*$", after, re.M) == re.findall(r"^tools=.*$", before, re.M)
    assert "- `turn.asked_here`: Is it asked here?\n" in public.read_text(encoding="utf-8")
    # Its owner and the tests that its rule names have to exist, as those of a claim.
    for rule, qualname, said in (
        ("It holds: tests/unit/web/composer/test_tool_offer.py::test_nobody_wrote_it.", "ToolOffer", "names a test that does not exist"),
        ("The Web sends a request.", "NoSuchOffer", "cites a name that its module does not define"),
    ):
        ask(rule, qualname)
        assert main(args) == 1
        assert said in capsys.readouterr().err
    shared.write_text(whole, encoding="utf-8")
    public.write_text(page, encoding="utf-8")
    assert main(args) == 0


def test_dictionary_command_counts_what_was_only_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Use two paths to distinguish the count from the one in the approved file."""
    repo, public = _checkout(tmp_path)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    beyond = tuple((ToolId("list_blobs"), OutOfReach(path, "It has a session.")) for path in ("web", "planner"))
    monkeypatch.setattr(composer_tool_page, "paths_out_of_reach", lambda entries: beyond)
    args = ["--root", str(repo), "--dictionary-base", _git(repo, "rev-parse", "HEAD")]
    assert main(args) == 1
    assert "differs from the live tools" in capsys.readouterr().err
    assert main([*args, "--write-page"]) == 0
    assert re.search(r"^shared_questions=\d+ out_of_reach=2 not_sent=622 complete=no$", capsys.readouterr().out, re.M)
    assert "- `list_blobs`, `planner`: It has a session.\n" in public.read_text(encoding="utf-8")


@pytest.mark.parametrize("weaker", [True, False], ids=["weaker", "equal"])
def test_dictionary_command_compares_a_successor_with_what_it_replaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], weaker: bool
) -> None:
    repo, _ = _checkout(tmp_path)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    path = repo / "config/cicd/composer-tool-contracts/get_expression_grammar.yaml"
    text = path.read_text(encoding="utf-8")
    lost, taken = "refusal.instruction_admitted", "refusal.answered"
    # Either one claim takes the place of two and proves what the other of them said, or it takes the place of one and proves the same.
    names = [taken, lost] if weaker else [lost]
    head, *rows = text.split("\n  - id: ")
    claims = dict(row.split("\n", 1) for row in rows)
    body = _REPLACES.sub("", claims[names[0]])
    replaced = "".join(f"      - {{namespace: get_expression_grammar, claim_id: {name}}}\n" for name in names)
    claims = {name: row for name, row in claims.items() if name not in names}
    claims["refusal.repaired"] = body.replace("    cases:\n", f"    replaces:\n{replaced}    cases:\n")
    path.write_text(head + "".join(f"\n  - id: {name}\n{row}" for name, row in claims.items()).rstrip() + "\n", encoding="utf-8")
    args = ["--root", str(repo), "--dictionary-base", _git(repo, "rev-parse", "HEAD")]
    assert main(args) == (1 if weaker else 0)
    if weaker:
        fault = "takes the place of get_expression_grammar/refusal.instruction_admitted and proves less: refusal.repaired"
        assert fault in capsys.readouterr().err


def test_dictionary_command_lets_a_claim_go_back_to_an_open_question_in_sight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, public = _checkout(tmp_path)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    config = repo / "config/cicd"
    path, backlog = config / "composer-tool-contracts/get_expression_grammar.yaml", config / "composer-tool-contract-backlog.yaml"
    proven, owing = path.read_text(encoding="utf-8"), backlog.read_text(encoding="utf-8")
    before, _, rest = proven.partition("  - id: effects.whole_store\n")
    row, following, after = rest.partition("  - id: ")
    row = _REPLACES.sub("", row)

    def write(claim_id: str | None, basis: str, replaced: str, owed: str) -> None:
        names = f"    replaces:\n      - {{namespace: get_expression_grammar, claim_id: {replaced}}}\n"
        changed = row.replace("      kind: implementation\n", basis).replace(
            "    assertion: reads_only\n", f"    assertion: reads_only\n{names}"
        )
        assert changed != row
        kept = "" if claim_id is None else f"  - id: {claim_id}\n{changed}"
        path.write_text(f"{before}{kept}{following}{after}", encoding="utf-8")
        entry = f"  - tool: {{0}}\n    claim:\n      namespace: {{0}}\n      claim_id: {owed}\n".format("get_expression_grammar")
        backlog.write_text(owing.replace("additions:", f"{entry if owed else ''}additions:"), encoding="utf-8")

    def check(*, page: bool = False) -> tuple[int, str]:
        code = main(["--root", str(repo), "--dictionary-base", _git(repo, "rev-parse", "HEAD"), *(["--write-page"] if page else [])])
        said = capsys.readouterr()
        return code, said.out + said.err

    question = "      kind: finding\n      question: What does it change?\n"
    because = "      because: A run changed a file.\n"
    write("effects.open", question, "effects.whole_store", "effects.open")
    code, said = check()
    assert code == 1 and "does not say why it takes the place of a claim" in said
    # The tool cannot stay out of the backlog, and the page cannot stay silent.
    write("effects.open", question + because, "effects.whole_store", "")
    assert check()[0] == 1
    write("effects.open", question + because, "effects.whole_store", "effects.open")
    code, said = check()
    assert code == 1 and "differs from the live tools" in said
    code, said = check(page=True)
    assert code == 0 and "verified=0" in said
    shown = public.read_text(encoding="utf-8")
    assert "`effects.open`: What does it change? An earlier rule was taken back: A run changed a file." in shown
    assert "0 of them have a verified contract" in shown
    _git(repo, "add", "--", str(config))
    _git(repo, "commit", "-qm", "an open question")
    # Once it is on the base it cannot vanish, neither from the backlog nor from the claims.
    write("effects.open", question + because, "effects.whole_store", "")
    assert check()[0] == 1
    write(None, question, "effects.whole_store", "")
    code, said = check(page=True)
    assert code == 1
    write("effects.proven", "      kind: implementation\n", "effects.open", "")
    code, said = check(page=True)
    assert code == 0 and "verified=1" in said


def test_candidates_are_exclusive_and_never_approved_by_the_writer(tmp_path: Path) -> None:
    repo, _ = _repo(tmp_path)
    target = write_candidate(repo, _TOOL, _CASE, _RAW)
    assert (
        target.relative_to(repo / ".claude/lanes/composer-tool-contracts/candidates").as_posix()
        == "set_metadata/empty_patch.candidate.json"
    )
    assert target.read_bytes() == _RAW
    assert not (repo / _WITNESS_PATH).exists()
    with pytest.raises(FileExistsError):
        write_candidate(repo, _TOOL, _CASE, _envelope("other"))
    assert target.read_bytes() == _RAW
    assert not audit_observations(repo, ())
    _git(repo, "add", "-f", "--", str(target))
    target.unlink()
    with pytest.raises(ValueError, match="tracked candidate"):
        audit_observations(repo, ())


def test_candidates_cannot_write_approved_bytes_through_an_alias(tmp_path: Path) -> None:
    repo, _ = _repo(tmp_path)
    approved = repo / WITNESS_ROOT
    approved.mkdir(parents=True)
    scratch = repo / ".claude/lanes/composer-tool-contracts"
    scratch.mkdir(parents=True)
    (scratch / "candidates").symlink_to(approved, target_is_directory=True)
    with pytest.raises(ValueError, match="candidate"):
        write_candidate(repo, _TOOL, _CASE, _RAW)
    assert not list(approved.iterdir())


@pytest.mark.parametrize("case_id", ("../observed/set_metadata/empty_patch", "other/case", "/absolute", "..", ""))
def test_capture_refuses_non_local_case_id(tmp_path: Path, case_id: str) -> None:
    with pytest.raises(ValueError):
        write_candidate(tmp_path, _TOOL, case_id, _envelope(_VARIANT, case_id=case_id))
    assert not list(tmp_path.iterdir())


def test_inventory_joins_every_approved_variant_to_a_real_binding(tmp_path: Path) -> None:
    repo, _ = _repo(tmp_path, entry_text=_CLAIM, witness=_RAW)
    entries = (parse_entry_text(_CLAIM, _TOOL.value),)
    assert audit_observations(repo, entries) == {ObservationRef(_TOOL, _CASE, _VARIANT)}
    with pytest.raises(ValueError, match="orphan"):
        audit_observations(repo, ())
    path = repo / _WITNESS_PATH
    path.write_bytes(_envelope(_VARIANT, "extra"))
    with pytest.raises(ValueError, match="orphan"):
        audit_observations(repo, entries)
    path.write_bytes(_envelope(_VARIANT, _VARIANT))
    with pytest.raises(ValueError, match="duplicate"):
        audit_observations(repo, entries)
    path.write_bytes(_envelope(_VARIANT, case_id="substituted"))
    with pytest.raises(ValueError, match="identity"):
        audit_observations(repo, entries)
    path.unlink()
    with pytest.raises(ValueError, match="missing"):
        audit_observations(repo, entries)


def test_wrong_candidate_envelope_creates_nothing(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="identity"):
        write_candidate(tmp_path, _TOOL, _CASE, _envelope(_VARIANT, tool="list_sources"))
    assert not list(tmp_path.iterdir())


def test_renamed_candidate_location_is_still_rejected(tmp_path: Path) -> None:
    repo, _ = _repo(tmp_path)
    staged = repo / "sample.candidate.json"
    staged.write_bytes(_RAW)
    _git(repo, "add", "--", str(staged))
    with pytest.raises(ValueError, match="tracked candidate"):
        audit_observations(repo, ())
