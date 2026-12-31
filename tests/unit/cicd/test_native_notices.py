"""The build must account for the actual native artifacts and preserve their notices."""

import gzip
import hashlib
import json
import subprocess
from pathlib import Path

import pytest
from gateway.compiled_notices.generate import generate, render
from gateway.compiled_notices.inventory import Binary, Wheel

_ROOT = Path(__file__).resolve().parents[3]
_LICENSE = "Example attribution\n"
_DIGEST = hashlib.sha256(_LICENSE.encode()).hexdigest()
_WHEEL = Wheel("1.2.3", ("demo.dist-info/licenses/COPYING",), {"demo/lib.so.1": Binary(("demo-1.0.1",), ("a" * 40,))})


def _catalogue(path: Path) -> None:
    profile = {
        "elf": ["demo/lib.so.1"],
        "notices": ["demo.dist-info/licenses/COPYING"],
        "crates": ["demo-1.0.1"],
        "rust": ["a" * 40],
    }
    entry = {
        "version": "1.2.3",
        "profiles": {"x86_64": profile},
        "dependencies": ["crate/demo-1.0.1", "crate/transitive-1.0.1"],
        "supplements": ["native/extra"],
        "upstream": "",
        "graph": {
            "url": "https://example.org/demo.tar.gz",
            "sha256": "c" * 64,
            "lockfile": "demo/Cargo.lock",
            "lock_sha256": "d" * 64,
            "features": ["python"],
        },
    }
    source = {"url": "https://example.org/demo", "sha256": "b" * 64, "files": {"COPYING": _DIGEST}, "licence": "MIT"}
    sources = dict.fromkeys([*entry["dependencies"], *entry["supplements"], f"rust/{'a' * 40}"], source)
    (path / "catalogue.json").write_text(json.dumps({"wheels": {"demo": entry}, "sources": sources}))
    (path / "texts.json.gz").write_bytes(gzip.compress(json.dumps({_DIGEST: _LICENSE}).encode()))


def test_native_notices_use_measured_artifacts_and_include_candidate_sources(tmp_path: Path) -> None:
    _catalogue(tmp_path)
    out = tmp_path / "compiled"
    generate(tmp_path, out, {"demo": _WHEEL}, architecture="x86_64", full=True)
    index = (out / "INDEX.txt").read_text()
    assert "demo 1.2.3" in index and "demo/lib.so.1" in index and "demo.dist-info/licenses/COPYING" in index
    assert "crate/demo-1.0.1" in index and "crate/transitive-1.0.1" in index
    assert "native/extra" in index and "rust/" + "a" * 40 in index
    assert "https://example.org/demo" in index and "b" * 64 in index
    assert "https://example.org/demo.tar.gz" in index and "c" * 64 in index
    assert "demo/Cargo.lock" in index and "d" * 64 in index
    assert "Features  python" in index
    assert f"texts/{_DIGEST}.txt" in index
    assert [(p.name, p.read_text()) for p in (out / "texts").iterdir()] == [(f"{_DIGEST}.txt", _LICENSE)]


@pytest.mark.parametrize(
    "replacement",
    [
        {},
        {"other": _WHEEL},
        {"demo": Wheel("2", _WHEEL.notices, _WHEEL.elf)},
        {"demo": Wheel("1.2.3", (), _WHEEL.elf)},
        {"demo": Wheel("1.2.3", _WHEEL.notices, {**_WHEEL.elf, "extra.so": Binary((), ())})},
        {"demo": Wheel("1.2.3", _WHEEL.notices, {"demo/lib.so.1": Binary(("new-3.4.2",), ("a" * 40,))})},
        {"demo": Wheel("1.2.3", _WHEEL.notices, {"demo/lib.so.1": Binary(("demo-1.0.1",), ("c" * 40,))})},
    ],
)
def test_native_notices_refuse_unreviewed_changes(tmp_path: Path, replacement: dict[str, Wheel]) -> None:
    _catalogue(tmp_path)
    with pytest.raises(ValueError):
        generate(tmp_path, tmp_path / "out", replacement, architecture="x86_64", full=True)


@pytest.mark.parametrize("mutation", ["remove-crate", "lose-text", "substitute-text", "drop-supplement", "lose-graph"])
def test_native_notices_require_every_reference(tmp_path: Path, mutation: str) -> None:
    _catalogue(tmp_path)
    path = tmp_path / "catalogue.json"
    catalog = json.loads(path.read_text())
    if mutation == "remove-crate":
        catalog["wheels"]["demo"]["dependencies"].remove("crate/demo-1.0.1")
    elif mutation == "drop-supplement":
        del catalog["sources"]["native/extra"]
    elif mutation == "lose-graph":
        del catalog["wheels"]["demo"]["graph"]
    else:
        texts = {} if mutation == "lose-text" else {_DIGEST: "substituted"}
        (tmp_path / "texts.json.gz").write_bytes(gzip.compress(json.dumps(texts).encode()))
    path.write_text(json.dumps(catalog))
    with pytest.raises(ValueError):
        generate(tmp_path, tmp_path / "out", {"demo": _WHEEL}, architecture="x86_64", full=True)


@pytest.mark.parametrize(("found", "expected"), [("1:3:444", "owner 1:3, expected 0:0"), ("0:0:644", "mode 644, expected 444")])
def test_image_failure_reports_the_property_compared(found: str, expected: str) -> None:
    shell = (_ROOT / "scripts/cicd/check_shipped_licences.sh").read_text()
    cases = shell.split("case $found in", 1)[1].split("esac", 1)[0]
    check = 'fail() { echo "$2"; exit 1; }\nf=notice\nfound=$1\ncase $found in' + cases + "esac"
    result = subprocess.run(["/bin/sh", "-c", check, "sh", found], capture_output=True, text=True, check=False)
    assert result.returncode == 1 and result.stdout.strip() == expected


@pytest.mark.parametrize("gateway", [False, True])
def test_native_notices_cover_the_installed_image_and_survive_the_final_copy(gateway: bool) -> None:
    root = _ROOT / "gateway" if gateway else _ROOT
    dockerfile = (root / "Dockerfile").read_text()
    generate_call = "/venv/bin/python -B -m compiled_notices.generate"
    dest = "/usr/share/doc/elspeth/compiled"
    build, runtime = dockerfile.rsplit("\nFROM ", 1)
    installed = "uv pip install" if gateway else "--no-editable --active --no-binary-package lxml"
    assert build.index(installed) < build.index(generate_call)
    assert dest in build
    if gateway:
        assert f"COPY --from=builder {dest} {dest}" in runtime
    else:
        assert "COPY --from=builder /runtime-root/ /" in runtime
        assert '--extras "$INSTALL_EXTRAS"' in build
    assert "compiled_notices" not in runtime


def _measured_subset(path: Path, arch: str, *names: str) -> str:
    data = json.loads((path / "catalogue.json").read_text())
    selected = list(names) if names else list(data["wheels"])
    wheels = {}
    for name in selected:
        entry = data["wheels"][name]
        profile = entry["profiles"][arch]
        files = dict.fromkeys(profile["elf"], Binary((), ()))
        files[profile["elf"][0]] = Binary(tuple(profile["crates"]), tuple(profile["rust"]))
        wheels[name] = Wheel(entry["version"], tuple(profile["notices"]), files)
    return render(path, wheels, architecture=arch, full=not names)["INDEX.txt"].decode()


@pytest.mark.parametrize("arch", ["x86_64", "aarch64"])
def test_catalogue_pins_transitive_components_and_references(arch: str) -> None:
    data = _ROOT / "deploy/compiled-licences"
    index = _measured_subset(data, arch)
    assert "Embedded path" in index and "crate/onig_sys-69.9.3" in index
    assert "inferred from published versions" in _measured_subset(data, arch, "tiktoken")
    tokenizer = _measured_subset(data, arch, "tokenizers")
    assert "/third-party/tokenizers-0.22.2/LICENSE" in tokenizer
    assert "crate/onig_sys-69.9.1" in tokenizer and "oniguruma/COPYING" in tokenizer
    for driver, version in (("psycopg-binary", "18.0"), ("psycopg2-binary", "17.9")):
        postgres = _measured_subset(data, arch, driver)
        assert f"native/pg-{version}-COPYRIGHT" in postgres
        assert "native/arm-openssl-1.1.1k" in postgres and "native/arm-pcre2" in postgres
    gateway = _measured_subset(_ROOT / "gateway/compiled_notices/data", arch)
    assert "gateway-libgcc-12.4.0-COPYING.RUNTIME" in gateway


@pytest.mark.parametrize("arch", ["x86_64", "aarch64"])
def test_optional_wheel_notices_do_not_depend_on_other_extra_selections(arch: str) -> None:
    data = _ROOT / "deploy/compiled-licences"
    crypto = _measured_subset(data, arch, "cryptography")
    assert "openssl-4.0.2/LICENSE.txt" in crypto and "openssl-4.0.2/AUTHORS.md" in crypto


@pytest.mark.parametrize("arch", ["x86_64", "aarch64"])
def test_protobuf_carries_its_own_utf8_range_terms(arch: str) -> None:
    data = _ROOT / "deploy/compiled-licences"
    assert "native/grpc-utf8_range.txt" in _measured_subset(data, arch, "protobuf")
