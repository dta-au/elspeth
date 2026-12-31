# ELSPETH

**E**xtensible **L**ayered **S**ystem for **P**rocessing, **E**valuation, **T**ransformation and **H**andling

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.14](https://img.shields.io/badge/python-3.14-blue.svg)](https://www.python.org/downloads/)
![Status: 0.8.21](https://img.shields.io/badge/status-0.8.21-green.svg)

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

## What changed in 0.8.21

In 0.8.21 the Web Composer no longer adds a required prompt-shield or
content-safety control for you: an edit that would leave an LLM step without
a control the deployment requires is refused and changes nothing. In an
admitted Sessions store, Composer conversations with tool calls recorded by an
earlier release cannot show their transcript or continue; the pipeline, its
YAML export and its runs stay readable. Composer reads saved graphs only in the
current snapshot format. ELSPETH removes no stored payload files in this release.
Review [payload storage and capacity](docs/runbooks/database-maintenance.md#payload-retention)
before deployment.
See the [release notes](CHANGELOG.md) for the specific behaviour and upgrade
actions.

Before upgrading, use the earlier application to finish interrupted runs and
export what you need, including pipeline YAML. Sessions epoch 85 records
the version of the credential check as 3 and stores advisor checkpoint records
without `email_redactions`. Epoch 84 records
the operation that every completed web Composer tool call was admitted as.
Epoch 83 records the tools required by each post-call hint and omits hints
from stored source and sink inventories.
Epoch 82 records shared pipeline imports,
their files and publication attempts. The current schema retains the Composer
tool effect receipt table introduced in epoch 80 and the two indexed keys
for replaying private Composer evidence introduced in epoch 81.

ELSPETH refuses Sessions stores from earlier releases on open. It also
refuses epoch-80, epoch-81, epoch-82, epoch-83 and epoch-84 stores from earlier 0.8.21 builds.
ELSPETH refuses epoch-51 Landscape stores, including those from 0.8.20.
It also refuses Landscape epochs 52 through 56 from earlier 0.8.21 builds.
Preserve the old installation with its databases and payload folder.
Provision a fresh Landscape database (epoch 57), an empty payload folder
and a fresh Sessions store (epoch 85) together. This includes upgrades
from Landscape epoch 56 and earlier builds of Sessions epoch 85, where
`shared_imports` had a different layout. There is no migration.
Reissue review links in version 3 and republish library entries you need.
Finish pending audit exports with the earlier application and retain it to
verify existing bundles. New exports use `audit-export-v4` and record the run's
rate limit policy and each call's wait separately from provider latency.
See [Rate Limit Settings](docs/reference/configuration.md#rate-limit-settings)
to bound waits or override an inherited service rate.

Earlier releases refuse stores created by 0.8.21. Resuming
a run across a release is not supported; finish or abandon interrupted runs
before upgrading. Upgrading from 0.8.19 or earlier means applying the 0.8.20
and 0.8.19 upgrade notes first; the upgrading section below lists what each
release from 0.8.18 on requires. There is no
backwards compatibility before 1.0; 1.0 will carry full backwards
compatibility. This release authorizes no in-place migration, reset or
downgrade. Package metadata
is 0.8.21; the package version alone does not establish qualification or image
publication. Automatic image publication from main is held; verify the release
tag and image digest before installing a published image.

## Upgrading from earlier releases

Apply each release's upgrade actions in order, oldest first. This section
holds only what an operator must do or know from 0.8.18 on; the
[release notes](CHANGELOG.md) carry every release's full upgrade notes, and the
[deployment runbooks](docs/runbooks/index.md) cover the procedures. There is
no backwards compatibility before 1.0; 1.0 will carry full backwards
compatibility. None of these releases authorizes an in-place migration,
reset or downgrade.

### 0.8.22

Sessions epoch 89 records the published pipeline version separately from
turn checkpoints and uses credential detector version 4. It preserves
declaration order in Composer results and prompt inputs and distinguishes
automatic source decisions from user answers. It binds the review card of an
unchecked model step to the inputs of that step. Landscape epoch 58 records
the order in which a step emits siblings. Landscape epoch 59 records declared
secret value resolutions, and it records each external call before it is sent,
with its effect and the time of its outcome. Web secret accesses have a
committed begin and one outcome; command-line accesses commit their completed
outcomes together when the Landscape opens.

Finish interrupted runs and export pipelines with the old application
before upgrading. Preserve that installation with its databases and files.
Provision a fresh Sessions store (epoch 89),
a fresh Landscape database (epoch 59) and an empty payload folder together.
The new application refuses earlier Sessions stores. There is no migration.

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
