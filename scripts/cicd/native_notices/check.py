"""Verify compiled dependency notices in a release image."""

import argparse
import json
import subprocess
from hashlib import sha256
from pathlib import Path

from gateway.compiled_notices.generate import render
from gateway.compiled_notices.inventory import Binary, Wheel

ROOT = Path(__file__).resolve().parents[3]


def check_image(image: str, *, gateway: bool) -> None:
    interpreter = "/venv/bin/python" if gateway else "/opt/venv/bin/python"
    catalogue = ROOT / ("gateway/compiled_notices/data" if gateway else "deploy/compiled-licences")
    result = subprocess.run(
        ["docker", "run", "--rm", "--network", "none", "--read-only", "-i", "--entrypoint", interpreter, image, "-B", "-"],
        input=(ROOT / "gateway/compiled_notices/inventory.py").read_bytes(),
        stdout=subprocess.PIPE,
        check=True,
    )
    report = json.loads(result.stdout)
    wheels = {
        name: Wheel(
            wheel["version"],
            tuple(wheel["notices"]),
            {path: Binary(tuple(binary["crates"]), tuple(binary["rust"])) for path, binary in wheel["elf"].items()},
        )
        for name, wheel in report["wheels"].items()
    }
    contents = render(catalogue, wheels, architecture=report["architecture"], full=False)
    expected = {path: sha256(data).hexdigest() for path, data in contents.items()}
    actual = report["files"]
    if actual != expected:
        missing = sorted(expected.keys() - actual.keys())
        extra = sorted(actual.keys() - expected.keys())
        changed = sorted(name for name in expected.keys() & actual.keys() if actual[name] != expected[name])
        raise ValueError(f"{image} compiled notices differ. Missing {missing}, unexpected {extra}, changed {changed}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway", action="store_true")
    parser.add_argument("image")
    args = parser.parse_args()
    check_image(args.image, gateway=args.gateway)
