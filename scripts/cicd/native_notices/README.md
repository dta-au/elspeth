# Refreshing the native notices

Both Dockerfiles generate `/usr/share/doc/elspeth/compiled/INDEX.txt` and its
`texts/` directory offline. The generator lives in `gateway/compiled_notices`
so it also works in the standalone gateway build context. The application
uses `deploy/compiled-licences`. The gateway uses `gateway/compiled_notices/data`.
The separately shipped tokenizers licence remains in `deploy/third-party-licences`.

## When a native wheel changes

1. Inspect the installed environment **after** the final dependency sync in
   the builder. Use each image's own Python on Linux x86_64 and aarch64.
   To inspect a changed wheel before the catalogue check, make a local copy of
   the Dockerfile ending just before the `compiled_notices.generate` step.
   Build that copy with the normal build context. In `/build` in the resulting
   inspection image, use the command below (`/venv/bin/python` for the gateway).
   Keep the release Dockerfiles intact and rebuild both with the check enabled.

   ```bash
   /opt/venv/bin/python -B - <<'PY'
   import json, platform
   from compiled_notices.generate import evidence
   from compiled_notices.inventory import inventory

   for name, wheel in inventory().items():
       print(name, wheel.version, platform.machine(), json.dumps(evidence(wheel)))
   PY
   ```

2. In `catalogue.json`, compare each wheel version and its `profiles` to
   the old records. Check the actual ELF files, including console programs,
   their library dependencies and bundled source, and the installed
   attributions. Inspect source builds separately. A missing installed
   notice needs a reviewed upstream copy, its image path in `upstream`
   and an image check. Dependency policy and approval remain separate.
3. For Rust extensions, pin the source distribution URL and digest, the
   Cargo.lock member and digest, and the build features in `graph`.
   Review the normal Cargo dependency tree for both targets, including
   feature selections from the Python build. Compare the result with the
   paths embedded in the shipped binaries. Record the union in
   `dependencies` and keep additional Git and native components in
   `supplements`. Match each rustc revision to its published compiler
   distribution and library notices. Embedded strings identify a subset.
   Some conservative candidates may never be linked.
4. Fetch exact registry releases using
   `scripts.cicd.native_notices.rust.collect_crate(name, version)`.
   The helper checks the archive against the registry checksum. For an
   offline refresh supply a populated `cache` directory and a reviewed
   `sha256`. Inspect the returned texts, notice and author information,
   and resolve every `review` entry against upstream. Include nested
   third-party notices. For each entry in `sources`, record the download
   URL, SHA-256 of the source, declared licence where available, and
   `files` mapping each member or supplementary URL to the SHA-256 of
   its original UTF-8 bytes. Keep line endings intact.
5. The compressed pool is a JSON object keyed by those text digests.
   Keep just the texts referenced by the reviewed catalogue. Given
   `directory` as a Path, `catalogue` as its parsed JSON and
   `additions` mapping new digests to verified bytes, rebuild it with
   Python 3.14 as follows.

   ```python
   import gzip, hashlib, json

   pool = directory / "texts.json.gz"
   texts = json.loads(gzip.decompress(pool.read_bytes()))
   for digest, raw in additions.items():
       assert hashlib.sha256(raw).hexdigest() == digest
       texts[digest] = raw.decode("utf-8")
   needed = {d for src in catalogue["sources"].values() for d in src["files"].values()}
   payload = json.dumps({d: texts[d] for d in needed}, sort_keys=True, ensure_ascii=False)
   pool.write_bytes(gzip.compress(payload.encode(), compresslevel=9, mtime=0))
   ```

The tiktoken 0.12.0 distribution has no published lockfile. Its candidate
list uses the paths in the wheels and compatible releases available at the
time of publication. The index labels this inference explicitly. The
SeaHash supplement comes from the immediate successor of the release
commit in the upstream mirror. Recheck these choices when replacing either
dependency. Treat the index as an inventory for review.

## Verification

Run the native notice tests in `tests/unit/cicd/`, including the image,
selection and source controls. Build the full application, the lean
`webui llm aws postgres` selection and the standalone gateway for both
architectures. Check each local image from the repository root.

```bash
bash scripts/cicd/check_shipped_licences.sh "$FULL_IMAGE" "$LEAN_IMAGE"
python3 -m scripts.cicd.native_notices.check --gateway "$GATEWAY_IMAGE"
```

These checks read the final image as its runtime user with networking
disabled, verify file types, ownership and permissions, and compare every
generated file with a fresh rendering from the checkout. The full build
also requires every catalogued native wheel. An extras selection may use
a subset. New wheels and changed profiles require review in either case.
