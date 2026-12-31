---
name: operating-azure-container-apps
description: >
  Use when publishing, deploying, restarting, validating, testing, or
  diagnosing the ELSPETH web container on an existing Azure Container Apps
  environment. Covers digest-preserving registry publication, revision
  rollout in single revision mode, the doctor Jobs, health and readiness
  probes, NFS storage and Key Vault secret references, replica-aware
  diagnosis, targeted tests, and rollback decisions. Do not use for AWS ECS
  or VM deployments, or as permission to create a new Azure environment from
  scratch.
---

# Operating the ELSPETH Azure Container Apps container

**Current policy: new stores only.** Existing-store redeployment, transition,
and rollback are held, even if an older compatibility record permits rollback.
The [existing-service runbook](../../../docs/runbooks/azure-container-apps-existing-service-redeploy.md)
is the authority. Do not execute the historical existing-service workflow below
while this hold remains. For an authorized first install, follow the
[cold-install runbook](../../../docs/runbooks/azure-container-apps-cold-install.md)
from step 1 using fresh stores; after image publication resume its step 3.
Do not redirect a first install into the existing-app command sheet.

The historical container loop is:

`code -> targeted tests -> GHCR digest -> registry copy -> doctor Job -> revision -> live checks`

Keep it operational. Image digests, revision identity, database
compatibility, the managed identity and runtime evidence protect real
artifacts and behaviour. The platform facts every command relies on are
recorded in the
[archived platform facts](https://github.com/dta-au/elspeth/blob/58b25d524d9c5a2550b0f895ea8f70e1dea9ea51/docs/plans/2026-09-05-phase6b-azure-container-apps-platform-facts.md); the
procedures are `docs/runbooks/azure-container-apps-cold-install.md`,
`docs/runbooks/azure-container-apps-existing-service-redeploy.md` and
`docs/runbooks/azure-container-apps-deployment.md`.

> **Status.** The implemented ACA slice received desktop acceptance:
> `elspeth-5ec3befc1a` closed on 2026-09-10. The supported configuration retains
> Single/sticky routing, with PostgreSQL progress and shared budgets verified
> through local mechanism/integration evidence. No live cloud
> acceptance is claimed. A future receipt at
> `docs/operator/evidence/azure-container-apps/0.8.22.json` must come from actual
> operator execution; it is no longer a closure or documentation-promotion gate.

## Scope first

Choose one mode before doing anything:

- **Inspect/diagnose**: read-only `az` queries, probes and Log Analytics.
- **Publish only**: copy a tested GHCR digest into the registry and pin it.
- **Deploy existing app**: held by the current new-stores-only policy.
- **Stop/resume**: scale to zero or back without deleting infrastructure.
- **Bootstrap/destroy environment**: out of scope unless the user explicitly
  asks; that is the cold-install runbook and the acceptance runbook.

Do not merge branches merely to deploy. Deploy from the worktree and commit
the user selected. ELSPETH worktrees symlink `.venv` to the main checkout, so
never install or sync dependencies from a worktree. Bind Python imports to
the selected worktree with an explicit `PYTHONPATH` covering `src` and
`elspeth-lints/src`, and execute the existing `.venv/bin/*` tools directly
(`.venv/bin/pytest`, `.venv/bin/python`). `az login` state lives under
`~/.azure` and is shared across worktrees.

## Rules that prevent the expensive mistakes

1. **Discover, do not remember.** Resolve the subscription, resource group,
   environment, app, active revision, replica names, identity, registry,
   runtime and schema-owner Key Vaults and workspace from live Azure state.
2. **One immutable identity, one digest.** The registry image is a
   digest-preserving copy of the GHCR image (`docker buildx imagetools
   create`); a second build never shares a digest. Deploy `@sha256:`, never a
   tag.
3. **Single revision mode is the rollout primitive.** The platform activates
   the candidate, waits for startup and readiness, shifts traffic and
   deprovisions the previous revision. Prove it with `revision list` and
   `replica list`; do not script your own traffic shift in production.
4. **Session affinity exists only in single revision mode.** Multiple mode
   (the acceptance's two labelled revisions) cannot carry `sticky`.
5. **Run the doctor Job before mutating the app.** `elspeth doctor
   deployment --json` is the deployment/schema gate; `--init-schema` only for
   a fresh `MISSING` schema with the schema-owner URLs; `STALE` is a stop.
6. **Treat readiness and liveness differently.** `/api/health` is liveness
   (and the startup probe); `/api/ready` is the traffic gate; both must be
   exact HTTP 200 and readiness must report `ready: true`.
7. **Storage contract, stated once.** Both databases on Azure Database for
   PostgreSQL Flexible Server; `data`, `data/blobs`, `payloads` on one NFS 4.1
   Azure Files share at `/mnt/elspeth`; SMB is not supported; no SQLite at
   replicas > 1. **Azure Files carries no database.**
8. **The Bicep transport ceiling is 31–240 s.** The ingress request
   timeout is fixed. Bicep requires `composerTransportIdleCeilingSeconds` and
   sets `ELSPETH_WEB__COMPOSER_TRANSPORT_IDLE_CEILING_SECONDS` to the minimum
   across every hop.
9. **Never bake credentials into the image or the template.** Secrets are
   versioned Key Vault references. Only `doctor-schema-init` attaches the
   schema-owner identity and reads owner URLs from its dedicated vault. Web
   and runtime Jobs attach the runtime identity; the web `AZURE_CLIENT_ID`
   must match its client ID. The root provisioner has no identity. Never
   print a value or a resolved reference.
10. **Rollback is held.** An older `rollback_permitted: true` record does not
    override the current new-stores-only policy. Preserve stores and diagnose;
    do not run an image rollback or an existing-store transition.
11. **Do not run the full suite by reflex.** Run the tests covering the
    changed surface; the full suite runs once when the body of work is done.

## Historical existing-service workflow — held

For an older shared-identity installation, complete the existing-service
runbook's **One-time credential isolation migration** first: rotate the owner
password, remove old owner secrets from the runtime vault, revoke old access
and deploy the full workload configuration. New parameters and an image-only
update cannot revoke credentials already exposed by the old vault.

Load [the command cheat sheet](references/command-cheatsheet.md) and follow
it in order.

### 1. Establish live identity and inventory

- Require explicit `AZURE_SUBSCRIPTION_ID`, `RESOURCE_GROUP` and
  `CONTAINER_APP`; run `az account show` first and ask the human to run
  `az login` when the session has expired.
- Capture the active revision name and image digest as
  `PREVIOUS_REVISION` / `PREVIOUS_IMAGE` before changing anything.
- Require exactly one active revision at 100 % with all replicas `Running`.

### 2. Select verification from the change

Use [the test and triage matrix](references/test-and-triage.md). The default
container lane is the deployment/doctor/readiness unit tests, the
runbook-contract test, the bundle test, and the focused PostgreSQL
testcontainer files for doctor, schema, startup and readiness. Run them with
`PYTHONPATH` bound to the worktree and `.venv/bin/pytest` executed directly.

### 3. Publish by digest

For building the ACA image and publishing it to GHCR, use
[Build and push the ACA container](references/build-and-push-ghcr.md), including
its Docker configuration, Buildx builder and source-archive traps.

- Resolve the GHCR digest for the exact commit.
- Copy it into the registry with `docker buildx imagetools create` and assert
  `az acr manifest show-metadata` returns the same digest.
- Pull by digest, compare `org.opencontainers.image.revision` to the image
  source SHA, and run `--version` and `health --json` in that image.
- An unsigned RC is supported when selected by the user. CI signing is not a
  prerequisite. For a signed release, `cosign verify` the signed GHCR
  reference; an image-index copy does not copy separate signature artifacts.
  Only verify an ACR signature when that ACR reference was actually signed.
- The image source SHA may differ from the checkout containing deployment
  configuration repairs. Preserve and report both; configuration-only fixes
  do not force a rebuild of an existing RC.

### 4. Run the doctor Job with the candidate digest

Load the concrete operator-local `WORKLOAD_PARAMETERS` retained from cold
install, create a new candidate file, validate it with
`deploy/azure-container-apps/scripts/validate-workload-parameters.jq`, and run
what-if. Never deploy the tracked placeholder example. Update Jobs using
`deployWebApp=false` in Incremental mode and run `doctor-runtime` with
`scripts/run-job.sh`, which waits on the exact execution it started. Require
`Succeeded`. Classify a failure first: contract/config, Key Vault reference
or version, PostgreSQL connectivity or TLS, schema state, NFS mount or
ownership, identity role assignment (role assignments can take up to 24 h to
reach a cached token), or a missing image.

For a cold start the resolver also requires `APPLICATION_PARAMETERS` (flat
Bicep parameter names to values) and `SECRET_VERSION_DIR` containing captured
`<secret-name>.version` files. Use `application.example.json` as the editable
operator input. The four mandatory Composer budgets, prompt-token limit and
transport ceiling must reach web and both doctors; `extraEnvironment` only
reaches web. Choose nonlocal authentication,
closed registration, quota defaults and the first administrator subject.
Complete both Composer model roles, pipeline LLM profiles and versioned
`extraSecrets` for every SSO/provider `secretRef`.

### 5. Roll the revision

`az containerapp update --image <digest> --revision-suffix r<sha12>` with
`ELSPETH_WEB__OPERATOR_TELEMETRY_RELEASE` and
`ELSPETH_ACCEPTANCE_CANDIDATE_SHA` set to the full candidate SHA; then
independently require one active revision at 100 % with the candidate image,
`N` replicas `Running`, HTTP 200 on both probes, an `X-Elspeth-Instance`
header and the expected `/api/system/status` facts.

### 6. Prove behaviour

At minimum the two probes, `/api/system/status`, an authenticated browser or
API flow appropriate to the change, and a console-log query by revision name
without a new unhandled startup or runtime failure (Log Analytics lags by
minutes).
For a first launch, verify first-admin login and grant an explicit workload
role, then make a real Composer request and a small LLM pipeline run. An admin
grant alone does not grant author/run access. Require the ACA doctor's
`session_tls`/`landscape_tls` checks: these measure its initial preflight
schema-inspection connections, using the configured runtime URLs. They do not
measure every web connection or initialization's separate final verification
connection. Keep verified TLS URLs and follow the cold-install runbook.

For the disposable acceptance, `scripts/acceptance.sh all` includes the final
`single-revision` stage after the labelled P1/P2/P4/P3 probes. It deploys
`r<sha12>-single` with sticky affinity and exactly two replicas, then runs fresh
P1 and P4a probes through cookie clients on the default ingress. The standalone
stage requires retained parameter/observer files and an existing acceptance
bearer token before deployment. Inspect `single-p1.receipt.json` and
`single-p4.receipt.json` and their actual replica bindings; implementation and
local tests do not establish completed live acceptance. See the acceptance
runbook's final Single-revision pass for the exact inputs and artifacts.

## Diagnosis loop

1. Identify the failing layer: image copy, revision provisioning, Job
   execution, doctor, readiness, ingress, authentication, application run,
   or Azure API.
2. Capture the revision name, replica name, execution name, `runningState`,
   the system-log message for the revision, and a bounded console-log window.
3. Form one hypothesis and run the narrowest discriminating check.
4. Fix the cause, republish only if the image changed, and repeat from the
   earliest invalidated stage.

Common interpretations:

- `Provisioning failed` with `ErrImagePull`: the identity lacks `AcrPull` on
  this registry or the digest is absent; `ContainerCrashing`: read the console
  logs, then the doctor Job.
- A revision `Degraded`: at least one replica fails readiness; the platform
  restarts it up to the failure threshold.
- `mount.nfs: access denied by server while mounting` in the system log:
  encryption in transit is still required on the storage account, or the NSG
  blocks 2049.
- `409 Session operation is already active` from a second replica is the
  fence working, not a defect; correlate by session id and
  `X-Elspeth-Instance`.
- `503 /api/ready` is a dependency/readiness failure, not a liveness failure.
- A `504` after roughly four minutes is the ingress request timeout, not a
  platform failure of the deployment.
- Fatal membership or orphan-sweeper failure must stop the actual host, drain
  services, and let the platform replace the process. A cancelled lifespan
  task with a still-serving Uvicorn main loop is a defect. Correlate process
  exit and replica replacement with membership transitions, not health alone.
- Membership generation and revision use the platform's
  `CONTAINER_APP_REVISION`; image provenance uses the candidate SHA bound in
  `ELSPETH_WEB__OPERATOR_TELEMETRY_RELEASE`. Never substitute the package version.

## Stop, resume, rollback, destroy

- **Stop:** `az containerapp update --min-replicas 0 --max-replicas 0`.
- **Resume:** restore the production scale settings and repeat the rollout
  proof.
- **Rollback:** held, including when an older compatibility record permits it.
  Do not activate an older image against existing stores.
- **Destroy:** delete the resource group that owns the environment (the
  acceptance runbook); never delete parts of the dependency graph by hand.

## Repository authority map

- `deploy/azure-container-apps/` — the Bicep bundle, parameter examples, KQL
  evidence queries and the acceptance driver.
- [Archived platform facts](https://github.com/dta-au/elspeth/blob/58b25d524d9c5a2550b0f895ea8f70e1dea9ea51/docs/plans/2026-09-05-phase6b-azure-container-apps-platform-facts.md) —
  historical platform literals and their provenance; current procedures are in the maintained runbooks.
- `src/elspeth/web/deployment_contract.py` — the external-PostgreSQL target
  contract; `src/elspeth/web/doctor.py` — `doctor deployment`.
- `src/elspeth/web/key_derivation.py` and
  `tests/unit/web/test_key_derivation_wiring.py` — which rotations invalidate
  which derived keys.
- `tests/unit/web/test_azure_container_apps_runbook_contract.py` — the
  runbook and skill contract, including the epoch literals.
