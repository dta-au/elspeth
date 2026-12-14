#!/usr/bin/env bash
set -euo pipefail

repo_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)

read_install_extras() {
    local interpreter=$1 workflow_path=$2
    "$interpreter" -IB - "$workflow_path" <<'PY'
import re
import sys

import yaml

step_name = "Verify lean PostgreSQL image contract"
with open(sys.argv[1], "rb") as workflow_file:
    workflow = yaml.safe_load(workflow_file)
steps = [step for step in workflow["jobs"]["build-push"]["steps"] if step.get("name") == step_name]
if len(steps) != 1:
    raise SystemExit(f"Expected exactly one step named {step_name!r}, found {len(steps)}")
run = steps[0].get("run")
if not isinstance(run, str):
    raise SystemExit(f"Expected a run block in step {step_name!r}")
assignments = [line for line in run.splitlines() if line.lstrip().startswith("INSTALL_EXTRAS=")]
if len(assignments) != 1:
    raise SystemExit(f"Expected exactly one INSTALL_EXTRAS= line in step {step_name!r}, found {len(assignments)}")
match = re.fullmatch(r'INSTALL_EXTRAS="([a-z0-9-]+(?: [a-z0-9-]+)*)"', assignments[0])
if match is None:
    raise SystemExit(f"Invalid INSTALL_EXTRAS assignment in step {step_name!r}")
assignment = match[1]
extras = assignment.split()
if len(set(extras)) != len(extras) or {"all", "dev"}.intersection(extras):
    raise SystemExit("Invalid lean profile in the image verification step")
print(assignment)
PY
}

if [[ $# == 2 && $1 == --read-extras && -n $2 ]]; then
    read_install_extras python3 "$2"
    exit 0
fi

if [[ $# != 1 || -z $1 || $1 == --read-extras || -L $1 ]]; then
    echo "Usage: bash $0 <new-venv-path-outside-the-checkout>" >&2
    echo "       bash $0 --read-extras <workflow-path> (requires Python 3 with PyYAML)" >&2
    exit 2
fi

venv=$(realpath -m -- "$1")
case "$venv" in
    /tmp|/tmp/*|"$repo_root"|"$repo_root"/*)
        echo "The venv path must be outside the checkout and /tmp: $venv" >&2
        exit 2
        ;;
esac

# Claim only a fresh path, so cleanup cannot remove an existing environment.
mkdir -- "$venv"
trap 'rm -rf -- "$venv" || exit 1' EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

unset PYTHONPATH PYTHONHOME VIRTUAL_ENV
export TMPDIR="$venv/tmp" UV_NO_CACHE=true UV_PYTHON_PREFERENCE=only-system
export UV_PYTHON_DOWNLOADS=never
mkdir -- "$TMPDIR"

cd -- "$repo_root"
build_python=$(uv python find --system "${UV_PYTHON:-3.14}")
uv venv --allow-existing --python "$build_python" "$venv"
python="$venv/bin/python"

# PyYAML is a base runtime dependency. Bootstrap just its locked distribution
# so the profile can be read from the image check's parsed workflow step.
"$python" -IB - uv.lock > "$venv/parser-requirements.txt" <<'PY'
import sys
import tomllib

with open(sys.argv[1], "rb") as lockfile:
    lock = tomllib.load(lockfile)
(package,) = (entry for entry in lock["package"] if entry["name"] == "pyyaml")
artifacts = [package["sdist"], *package["wheels"]]
print(f"pyyaml=={package['version']}", *(f"--hash={artifact['hash']}" for artifact in artifacts))
PY
# The pip steps take dependency inputs from the lock and wheel. Ignore uv
# configuration files so project constraints and user settings stay out.
uv pip install --no-config --python "$python" --require-hashes --no-deps -r "$venv/parser-requirements.txt"

install_extras=$(read_install_extras "$python" .github/workflows/build-push.yaml)
read -r -a extras <<< "$install_extras"
extra_args=()
for extra in "${extras[@]}"; do
    extra_args+=(--extra "$extra")
done

uv build --wheel --python "$build_python" --out-dir "$venv/wheel"
wheel=("$venv"/wheel/*.whl)
if [[ ${#wheel[@]} != 1 || ! -f ${wheel[0]} ]]; then
    echo "Expected one ELSPETH wheel" >&2
    exit 1
fi

uv export --frozen --no-default-groups --no-emit-project "${extra_args[@]}" \
    --output-file "$venv/requirements.txt" > /dev/null
run_dir="$venv/run"
mkdir -- "$run_dir" "$run_dir/home"
cd -- "$run_dir"

# Install the complete locked closure with hashes. Then admit the wheel with
# dependency resolution enabled and no index, so its metadata is checked
# against the installed closure and cannot pull in an unpinned dependency.
uv pip sync --no-config --python "$python" --require-hashes "$venv/requirements.txt"
uv pip install --no-config --python "$python" --offline --no-index "${wheel[0]}[${install_extras// /,}]"

clean() {
    env -i HOME="$run_dir/home" PATH="$venv/bin:/usr/bin:/bin" TMPDIR="$TMPDIR" \
        PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1 LITELLM_LOCAL_MODEL_COST_MAP=True "$@"
}

failed=0
probe() {
    local label=$1
    shift
    if clean "$@" > "$run_dir/probe.log" 2>&1; then
        printf 'PASS %s\n' "$label"
    else
        printf 'FAIL %s\n' "$label"
        cat -- "$run_dir/probe.log"
        failed=1
    fi
}

probe 'installed package and web factory imports' "$python" -IB - <<'PY'
from pathlib import Path
import sysconfig

import elspeth
from elspeth.web import app

site_packages = Path(sysconfig.get_path("purelib")).resolve()
assert Path(elspeth.__file__).resolve().is_relative_to(site_packages), elspeth.__file__
assert Path(app.__file__).resolve().is_relative_to(site_packages), app.__file__
assert callable(app.create_app)
PY

probe 'web factory and plugin catalogue' "$python" -IB - "$run_dir/data" <<'PY'
import os
import sys
from base64 import b64encode
from secrets import token_bytes, token_urlsafe

from elspeth.web.app import create_app
from elspeth.web.config import WebSettings

probe_values = {
    "data_dir": sys.argv[1],
    "secret_key": token_urlsafe(48),
    "composer_max_composition_turns": "1",
    "composer_max_discovery_turns": "1",
    "composer_context_max_prompt_tokens": "1024",
    "composer_planner_max_request_bytes": "8192",
    "composer_timeout_seconds": "30",
    "composer_rate_limit_per_minute": "1",
    "shareable_link_signing_key": b64encode(token_bytes(32)).decode("ascii"),
}
required_fields = {name for name, field in WebSettings.model_fields.items() if field.is_required()}
missing = sorted(f"ELSPETH_WEB__{name.upper()}" for name in required_fields - probe_values.keys())
if missing:
    raise RuntimeError(f"Missing lean web probe values for {', '.join(missing)}")
os.environ.update({f"ELSPETH_WEB__{name.upper()}": value for name, value in probe_values.items()})
try:
    app = create_app()
except SystemExit as exc:
    raise RuntimeError("Web factory exited before returning the app") from exc
assert any(source.name == "csv" and source.composer_hints for source in app.state.catalog_service.list_sources())
PY

probe 'elspeth --help' "$venv/bin/elspeth" --help
probe 'elspeth web --help' "$venv/bin/elspeth" web --help

probe 'development and out-of-profile packages absent' "$python" -IB - <<'PY'
from importlib.metadata import PackageNotFoundError, version

unexpected = []
for name in ("pytest", "hypothesis", "ruff", "azure-storage-blob"):
    try:
        version(name)
    except PackageNotFoundError:
        continue
    unexpected.append(name)
assert not unexpected, f"Unexpected distributions in lean venv: {unexpected}"
PY

exit "$failed"
