# elspeth-lints

`elspeth-lints` is the workspace-only static analyzer for ELSPETH-specific
CI/CD invariants. It is an internal monorepo package, not a PyPI distribution.

The package contains the shared CLI shell, registry, AST walker,
protocol/finding models, allowlist loader, and the migrated built-in rules that
back the current static-analysis gates.

`check` runs locally. `justify`, `reaudit` and `check-judge-quality` can send
source excerpts and review material to the configured model provider and incur
charges on its account. Confirm approval and budget first. Signing is for the maintainer.

## Built-In Rule Coverage

The built-in registry currently covers:

- CI/CD manifest policy: no new bespoke CI enforcers outside the lints package.
- Trust-tier and trust-boundary policy: tier-model patterns, boundary test
  coverage, source-parameter scope, and Tier-3 decorator usage.
- Plugin contracts: options metadata, component type declarations, and plugin
  version/source-hash declarations.
- Composer contracts: exception catch ordering and tool-error channel hygiene.
- Contract invariants: session-engine factory usage and validation-theatre
  branches.
- Immutability contracts: recursive freeze guards and frozen dataclass
  annotations.
- Audit-evidence contracts: nominal audit bases, Tier-1 exception decoration,
  read-side guard symmetry, and graph-validation attribution.
- Manifest inventories: declaration-contract parity, source-symbol inventory,
  and test-to-source mapping inventory.

## Local Usage

Run every registered rule through `uv` from the repository root. Without the
judge-metadata signing key, select the keyless diagnostic mode, or the
tier-model allowlist cannot be loaded and the command exits 2:

```bash
ELSPETH_JUDGE_METADATA_SIGNATURE_VERIFY_MODE=shape-only-when-key-missing \
  uv run elspeth-lints check --rules all --root src/elspeth --repo-root .
```

Known trust-tier findings can give exit 1. [Compare before and after](../CONTRIBUTING.md#gate-trust-tier-lint-corpus).
This diagnostic cannot establish signature clearance. The operator verifies signatures.

For a smaller local smoke check, pass changed files explicitly:

```bash
uv run elspeth-lints check --rules contract_invariants.validation_theatre --root . --repo-root . --files src/elspeth/contracts/identity.py
```

To run one migrated rule, pass its rule id:

```bash
uv run elspeth-lints check --rules meta.no-new-bespoke-cicd-enforcer --root . --repo-root . --files .github/workflows/ci.yaml
```

For the toolchain decision, see
[ADR-023: Custom Python Static Analyzer for ELSPETH-Specific CI Invariants](../docs/architecture/adr/023-custom-python-ci-analyzer.md).

For the rule taxonomy and lifecycle rationale, see
[the elspeth-lints rationale](../docs/elspeth-lints/rationale.md).

For implementation lifecycle context, use the rationale, rule author guide, and
git history. Older master-order planning documents may exist in maintainer-local
archives, but they are not part of the public documentation surface.

For rule authorship and protocol details, see
[the rule author guide](../docs/elspeth-lints/rule-author-guide.md) and
[the protocol reference](../docs/elspeth-lints/protocols.md).

## Runtime Release Artifacts

The release verifier uses `elspeth_lints.release.gateway_attestations` for
gateway SBOM and SLSA v1 qualification. This validates captured registry values
at publication time; it is not a source-tree lint rule. Its standard-library
implementation is called through the existing release verifier:

```bash
PYTHONPATH=elspeth-lints/src python3 scripts/cicd/check_release_required_checks.py gateway-attestations --help
```

Both the required-checks mode and this post-build qualification must pass,
followed by image scans, signing and smoke checks.

During migration, `scripts/cicd/parity_harness.py` compares each `shadow`
manifest entry's legacy-script findings against the corresponding
`elspeth-lints` rule findings before the old gate can be cut over.
