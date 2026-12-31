"""Exercise the compiled notice smoke check without starting a container."""

import hashlib
import json
import os
import subprocess
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from gateway.compiled_notices.generate import render
from gateway.compiled_notices.inventory import Binary, Wheel, file_digests
from scripts.cicd.native_notices.check import check_image

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def compiled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "compiled"
    texts = root / "texts"
    texts.mkdir(parents=True)
    for directory in (root, texts):
        directory.chmod(0o755)
    for file in (root / "INDEX.txt", texts / "example.html"):
        file.write_bytes(b"notice\r\n")
        file.chmod(0o444)
    # Use the real filesystem for contents, type, mode and traversal. Only
    # ownership needs simulating so this test can run without root.
    lstat = Path.lstat

    def owned(path: Path) -> os.stat_result:
        actual = lstat(path)
        uid, gid = {"owner": (1, 0), "group": (0, 1)}.get(path.name, (0, 0))
        return os.stat_result((*actual[:4], uid, gid, *actual[6:]))

    monkeypatch.setattr(Path, "lstat", owned)
    return root


def test_measure_all_notice_bytes(compiled: Path) -> None:
    digest = hashlib.sha256(b"notice\r\n").hexdigest()
    assert file_digests(compiled) == {"INDEX.txt": digest, "texts/example.html": digest}


@pytest.mark.parametrize("fault", ["file-mode", "dir-mode", "owner", "group", "file-link", "dir-link", "empty-dir", "fifo"])
def test_reject_incorrect_image_tree(compiled: Path, fault: str) -> None:
    index = compiled / "INDEX.txt"
    if fault == "file-mode":
        index.chmod(0o644)
    elif fault == "dir-mode":
        (compiled / "texts").chmod(0o700)
    elif fault == "owner":
        index.rename(compiled / "owner")
    elif fault == "group":
        index.rename(compiled / "group")
    elif fault == "file-link":
        index.unlink()
        index.symlink_to("texts/example.html")
    elif fault == "dir-link":
        (compiled / "texts").rename(compiled.parent / "other")
        (compiled / "texts").symlink_to("../other")
    elif fault == "empty-dir":
        (compiled / "extra").mkdir(mode=0o755)
    else:
        os.mkfifo(compiled / "pipe", 0o444)
    with pytest.raises(ValueError):
        file_digests(compiled)


@pytest.mark.parametrize("gateway", [False, True])
@pytest.mark.parametrize("fault", ["clean", "change-index", "change-text", "missing", "extra", "wrong-version"])
def test_host_checks_exact_render_against_image(gateway: bool, fault: str) -> None:
    catalogue = ROOT / ("gateway/compiled_notices/data" if gateway else "deploy/compiled-licences")
    package = json.loads((catalogue / "catalogue.json").read_bytes())["wheels"]["pydantic-core"]
    profile = package["profiles"]["aarch64"]
    elf = dict.fromkeys(profile["elf"], Binary(tuple(profile["crates"]), tuple(profile["rust"])))
    wheel = Wheel(package["version"], tuple(profile["notices"]), elf)
    contents = render(catalogue, {"pydantic-core": wheel}, architecture="aarch64", full=False)
    files = {name: hashlib.sha256(data).hexdigest() for name, data in contents.items()}
    text = next(name for name in files if name.startswith("texts/"))
    if fault == "change-index":
        files["INDEX.txt"] = "0" * 64
    elif fault == "change-text":
        files[text] = "0" * 64
    elif fault == "missing":
        del files[text]
    elif fault == "extra":
        files["unexpected"] = "0" * 64
    elif fault == "wrong-version":
        wheel = Wheel("unknown", wheel.notices, wheel.elf)
    output = json.dumps({"wheels": {"pydantic-core": asdict(wheel)}, "architecture": "aarch64", "files": files}).encode()
    with patch("subprocess.run", autospec=True, return_value=subprocess.CompletedProcess([], 0, output)) as run:
        if fault == "clean":
            check_image("example", gateway=gateway)
        else:
            with pytest.raises(ValueError):
                check_image("example", gateway=gateway)
    interpreter = "/venv/bin/python" if gateway else "/opt/venv/bin/python"
    run.assert_called_once_with(
        ["docker", "run", "--rm", "--network", "none", "--read-only", "-i", "--entrypoint", interpreter, "example", "-B", "-"],
        input=(ROOT / "gateway/compiled_notices/inventory.py").read_bytes(),
        stdout=subprocess.PIPE,
        check=True,
    )


def test_release_checks_each_image_after_upstream_checks_or_gateway_pull() -> None:
    shell = (ROOT / "scripts/cicd/check_shipped_licences.sh").read_text()
    assert '    done\n    python3 -m scripts.cicd.native_notices.check "$image"\n' in shell
    workflow = yaml.safe_load((ROOT / ".github/workflows/build-push.yaml").read_text())
    steps = workflow["jobs"]["smoke-test"]["steps"]
    run = next(step["run"] for step in steps if step["name"] == "Verify published gateway digest runtime contract")
    assert 'docker pull "$image"\npython3 -m scripts.cicd.native_notices.check --gateway "$image"\n' in run
