# ELSPETH

**E**xtensible **L**ayered **S**ystem for **P**rocessing, **E**valuation, **T**ransformation and **H**andling

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.14](https://img.shields.io/badge/python-3.14-blue.svg)](https://www.python.org/downloads/)
![Status: 0.8.22](https://img.shields.io/badge/status-0.8.22-green.svg)

ELSPETH builds, validates, runs, and audits data and LLM workflows whose
outputs need to be reviewed and explained. You can author a pipeline in
version-controlled YAML or through the authenticated Web Composer. Both paths
use the same plugin contracts, graph validation, execution engine, and
Landscape audit trail.

> **Pre-release status:** ELSPETH may be suitable for carefully evaluated,
> use-case-specific applications, but it is not yet ready for general production use.
> Before relying on it, validate ELSPETH against your requirements and risk controls.
>
> **AI-generated code:** ELSPETH is a rapid prototype, generated and reviewed by AI,
> that is in active development with major systems subject to change. Limited user
> testing has been conducted on a small set of use cases.

## What it does

- **Builds explicit pipelines.** Sources, transforms, gates, barriers, and sinks
  form a directed graph with named edges and declared data contracts.
- **Validates before execution.** ELSPETH checks settings, plugin declarations,
  graph structure, routes, and compatible schemas. Runtime checks also hold
  plugins to declarations that validation relied on.
- **Records what happened.** Landscape stores source and token lineage,
  external calls, routing, terminal outcomes, and output evidence. Logs and
  telemetry support operations; they do not replace the audit record.
- **Supports recovery.** Durable work records, checkpoints, and sink effect
  protocols support interrupted runs within their documented limits.
- **Offers two authoring paths.** YAML supports direct review and version
  control. The Web Composer uses a provider-driven tool loop to propose changes
  to versioned session state, with validation and review before execution.

```mermaid
flowchart LR
    YAML["YAML + CLI"] --> V["Settings, plugins and graph validation"]
    WEB["Web Composer"] --> V
    V --> E["Engine and plugins"]
    E --> L["Landscape audit and lineage"]
```

The web and CLI paths converge at runtime assembly and execution. They do not
yet run a shared, persisted compiled-pipeline artifact. The
[architecture guide](ARCHITECTURE.md) describes the current boundaries.

## Try a YAML pipeline

You need Python 3.14 and [uv](https://docs.astral.sh/uv/). From a
source checkout:

```bash
git clone https://github.com/dta-au/elspeth.git
cd elspeth
uv sync --frozen
uv run elspeth validate --settings examples/threshold_gate/settings.yaml
uv run elspeth run --settings examples/threshold_gate/settings.yaml --execute
```

The example writes its output under `examples/threshold_gate/output/` and its
Landscape database at the path configured in its settings file. The
[first-pipeline guide](docs/guides/your-first-pipeline.md) walks through the
configuration, results, and lineage. Use `uv run elspeth plugins list` to see
the registered plugins in your checkout.

## Try the Web Composer

The Web Composer adds a FastAPI service and React frontend for authenticated
authoring, validation, review, execution, and run inspection. Its LLM planner
needs a configured model provider; a local login alone does not configure one.
Follow the [local web setup guide](docs/guides/web-local-development.md) for
dependencies, development credentials, model settings, and startup. For a
user walkthrough, see the [Composer guide](docs/release/composer-guide.md).

## Audit and trust

Landscape is the runtime evidence store. ELSPETH distinguishes engine-owned
audit and control records, validated pipeline rows, and untrusted external
input. Source data and provider responses are validated at their entry
boundaries; corruption of audit records fails closed. See
[data trust and error handling](docs/guides/data-trust-and-error-handling.md)
and the [current audit and lineage guarantees](docs/release/guarantees.md).

ELSPETH supports audit export and optional signing. The
[export settings and limits](docs/reference/configuration.md#export-settings)
describe what is exported and how to configure it.

## What changed in 0.8.22

Composer lists what each edit changed, including settings removed when you
replace a step. A refused edit leaves the pipeline unchanged. Open reviews
stay visible. The run page explains why a model is waiting and, when known,
when it will retry.

Coming from 0.8.19, the last published version? Update clients for the
removal of `known_costs` from `/validate` in 0.8.20. Since 0.8.21 every
gate needs an error route. Add any prompt shield and content check your
deployment requires. Composer refuses edits that omit them. New audit
exports use `audit-export-v4`. ELSPETH keeps stored payload files, so
[plan disk space](docs/runbooks/database-maintenance.md#payload-retention).

The default service rate is now 200 requests per minute. Set an explicit
rate to keep 60. See the [desktop API changes](docs/reference/remote-desktop-api/0.8.22.md)
for client updates.

Package metadata is 0.8.22. The package version alone does not establish
qualification or image publication. Automatic image publication from main
is held. Verify the release tag and image digest before installing an image.

## Upgrading from earlier releases

Apply each release's upgrade actions in order, oldest first. When upgrading
directly to 0.8.22, use the intervening notes for settings, pipelines and
clients. Provision stores only once, for 0.8.22. See the
[release notes](CHANGELOG.md) and [deployment runbooks](docs/runbooks/index.md).
There is no backwards compatibility before 1.0. Version 1.0 will carry full
backwards compatibility. None of these releases authorizes an in-place
migration, reset or downgrade.

### 0.8.23 (unreleased)

Follow the [0.8.23 upgrade notes](CHANGELOG.md#0823-unreleased).
Finish or abandon interrupted runs. Export pipelines and save uploaded
files with the old application before upgrading. Preserve that installation
with its databases and files. Provision a fresh Landscape database (epoch 61)
and an empty payload folder. For the Web, also provision a fresh Sessions
store (epoch 90). Earlier stores are refused. There is no migration.

Audit exports use `audit-export-v5`. If you set
`landscape.export.serialization_version`, set it to `audit-export-v5` or remove it.
The portable records file is `audit_records.v5.jsonl`.

### 0.8.22

Follow the [0.8.22 upgrade notes](CHANGELOG.md#0822---2027-01-02).
Finish or abandon interrupted runs. Export pipelines and save uploaded
files with the old application before upgrading. Preserve that installation
with its databases and files. Provision a fresh Landscape database (epoch 59)
and an empty payload folder. For the Web, also provision a fresh Sessions
store (epoch 89). Earlier stores are refused. There is no migration.

### 0.8.21

Finish pending imports and audit exports with the old application.
Keep it to verify existing bundles. The [0.8.21 upgrade notes](CHANGELOG.md#0821---2026-12-28)
require fresh stores (Sessions epoch 85 and Landscape epoch 57) and an empty
payload folder. Reissue review links and republish library entries you need.

### 0.8.20

0.8.20 changed no schema epoch; 0.8.19 session and Landscape stores open
unchanged. Finish or abandon interrupted runs before upgrading: every
interrupted web run is refused on resume, and so is a CLI run with an LLM
step, a config gate, a coalesce, a queue or a row union. Upgrading from
0.8.18 or earlier means applying the 0.8.19 and 0.8.18 upgrade notes first.

- The `/validate` response no longer carries `known_costs`.

### 0.8.19

0.8.19 changed no schema epoch; 0.8.18 session and Landscape stores open
unchanged. Finish or abandon interrupted runs before upgrading: every
interrupted web run is refused on resume, and so is a CLI run with an LLM
step, a config gate, a coalesce, a queue or a row union. Upgrading from
0.8.17 or earlier means applying the 0.8.18 and 0.8.17 upgrade notes first.

- A run that web server recovery settles ends `cancelled` with cancellation
  source `reconciler` and `settlement: stopped_by_system`; anything that reads
  `cancelled` as a user's decision should check `cancellation_source` or
  `settlement`.
- Prompt-guard audit records are version 3, and a custom `PromptGuardClient`
  subclass must implement `plan_calls`, `inspect_call` and `request_context`.

### 0.8.18

0.8.18 changed no schema epoch; 0.8.17 session and Landscape stores open
unchanged. Finish CLI runs and interrupted web runs before upgrading: a run
recorded before canonical version `sha256-rfc8785-v2` cannot be continued, and
a web run admitted under 0.8.17 is refused on resume as
`IMPLEMENTATION_CHANGED`. Upgrading from 0.8.16 or earlier means applying the
0.8.17 and 0.8.16 upgrade notes first.

- Chroma support is removed: settings and saved pipelines that name
  `chroma_sink` or `rag_retrieval`, or set `collection_probes`, are refused;
  `azure_ai_search` is the retrieval transform.
- On PostgreSQL, size `max_connections` for 12 session-database connections
  per web process.

### 0.8.17 and earlier

The [release notes](CHANGELOG.md) carry the upgrade notes of 0.8.17 and every
earlier release. Stores older than the current epochs are refused at startup:
preserve them and provision new ones.

## Recovery and deployment

To resume an interrupted run, replace the ID in
`elspeth resume <run_id> --execute` with the run you intend to resume, for
example `elspeth resume abc123 --execute`. For both execution and preview,
add `--settings <path>` unless the pipeline settings are in `./settings.yaml`.
For a managed deployment, use `elspeth --managed resume` and always pass
`--settings <path>`.
Without `--execute`,
`elspeth resume <run_id>` checks whether the run can be resumed without
changing it. See the [recovery runbook](docs/runbooks/resume-failed-run.md)
for the eligibility checks and operator procedure.

Set `IMAGE_TAG` only after confirming that the intended container tag was
published; the [Docker guide](docs/guides/docker.md) shows how to inspect it.
The [AWS ECS cold-install runbook](docs/runbooks/aws-ecs-cold-install.md)
describes the tracked Terraform package. Azure Container Apps has
Single/sticky desktop acceptance; live cloud acceptance is a separate gate.
See the [deployment platform reference](docs/reference/deployment-platforms.md)
for the precise support limits.

## Documentation

| Start here | For |
| --- | --- |
| [First pipeline](docs/guides/your-first-pipeline.md) | YAML walkthrough and result inspection |
| [Local web setup](docs/guides/web-local-development.md) | Web Composer development setup |
| [User manual](docs/guides/user-manual.md) | Product workflows and commands |
| [Architecture](ARCHITECTURE.md) | Components, boundaries, stores, and execution paths |
| [Plugin guide](PLUGIN.md) | Writing and testing plugins |
| [Configuration](docs/reference/configuration.md) and [environment variables](docs/reference/environment-variables.md) | Settings and deployment options |
| [Deployment platforms](docs/reference/deployment-platforms.md) | Supported profiles and acceptance limits |
| [Release notes](CHANGELOG.md) and [roadmap](ROADMAP.md) | Changes and planned work |

ELSPETH includes a separate [LLM compatibility gateway](gateway/README.md)
for certain provider integrations. It deploys independently from the engine.

## Contributing and support

GitHub hosts CI on `ubuntu-24.04`. Manual live-provider acceptance runs on
temporary AWS runners.

See [CONTRIBUTING.md](CONTRIBUTING.md) for development checks and pull request
guidance, [GOVERNANCE.md](GOVERNANCE.md) and
[CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) for project participation,
[SECURITY.md](SECURITY.md) for private vulnerability reporting, and
[SUPPORT.md](SUPPORT.md) for help channels and current support limits.

ELSPETH is available under the [MIT License](LICENSE).
