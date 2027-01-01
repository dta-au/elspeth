# Runbook: Redeploy an existing Azure Container Apps service

> **On hold.** Do not run the image rollout or rollback.
> **Not yet met in 0.8.22:** The release does not support in-place redeployment.
> Keep the installed image, databases and stored files together. Install this
> release separately with new, empty stores. [Credential isolation](#one-time-credential-isolation)
> is a separate maintenance procedure.

For a first installation use
[Azure Container Apps cold install](azure-container-apps-cold-install.md); for
the release-specific replica > 1 acceptance program use
[Full disposable Azure Container Apps acceptance](azure-container-apps-deployment.md).
Every platform literal below is measured in the
[platform facts](https://github.com/dta-au/elspeth/blob/58b25d524d9c5a2550b0f895ea8f70e1dea9ea51/docs/plans/2026-09-05-phase6b-azure-container-apps-platform-facts.md).

> **Status.** The desktop acceptance review closed on 2026-09-10. No live cloud
> acceptance is claimed. Steps marked **LIVE** require live measurements. A future acceptance receipt at
> `docs/operator/evidence/azure-container-apps/0.8.22.json` is no longer a tracker
> closure or documentation-promotion condition.

The supported configuration retains `Single` revision mode, `sticky` session
affinity and 2–4 replicas with one web process per replica. External PostgreSQL
provides single-use tickets and durable run-event replay on authorized peer
reconnect, renewable Composer request leases with saved progress and current
inflight accounting, and shared budgets for auth, writes and Composer/execution
work. An interrupted provider request is not automatically resumed. Automatic
run handoff covers durable admission, permit-bound PREPARED initialization and
eligible checkpoint resume, using fresh web and Landscape authority. A run that
the next server cannot continue ends with a message for its user; unsafe
effects, unavailable inputs and identity failures remain `recovery_required`.
See the [handoff contract](../reference/deployment-platforms.md#durable-run-handoff).
Local PostgreSQL tests cover run handoff in
`tests/testcontainer/web/test_cross_process_engine_handoff_postgres.py`.
Evidence remains limited to
local PostgreSQL mechanism and integration evidence, with no cloud receipt or
no-affinity deployment qualification. The legacy v2 P4b receipt remains
conservative `cannot_pass`; it does not measure the new runtime capabilities.
Receipt evolution is deferred.

## One-time credential isolation

Use a separate maintenance window to give the schema owner a dedicated
managed identity and vault. Keep the installed image digest and source SHA.
Leave both schemas and all stored data in place. Keep the service in
maintenance until rotation, secret removal and access checks are complete.
Never print secret values or resolved references.

1. Confirm the subscription, resource group, registry, app, Jobs, identities
   and vaults against live Azure state. Save the concrete environment and
   workload parameters privately and compare them with the live resources.
   Review direct and inherited role assignments. Incremental deployment
   leaves unlisted grants and secrets in place. Confirm permissions to manage
   the resources and role assignments, including registry access.
2. Review the what-if for `deploy/azure-container-apps/environment.bicep`
   with the retained environment inputs. Stop on unrelated changes or
   resource replacement. Deploy in Incremental mode. Save the outputs,
   including `schemaOwnerKeyVaultName`, `schemaOwnerKeyVaultUri`,
   `schemaOwnerIdentityResourceId`, `identityResourceId` and `identityClientId`.
   Grant the operator Key Vault Secrets Officer separately on both vaults
   as in [environment setup](azure-container-apps-cold-install.md#2-deploy-the-environment).
   Both identities need registry pull and runtime vault read access.
   Remove any direct or inherited grant giving the runtime identity access
   to the owner vault or owner credentials.
3. Rotate the PostgreSQL password for `elspeth_schema_owner` through the
   private database administration process and terminate existing sessions
   for that role. Store the two updated database URLs only in the owner vault
   as `elspeth-session-db-url-schema-owner` and `elspeth-landscape-url-schema-owner`.
   Capture their versioned IDs. Remove all versions of owner URLs and any
   owner password secrets from the runtime vault. Do not run
   `bootstrap-roles.sql` or `doctor-schema-init` on this installation.
4. Copy the retained workload parameters. Confirm the runtime
   `identityResourceId`, set `identityClientId` and `schemaOwnerIdentityResourceId`
   from the outputs and pin `sessionDbUrlSchemaOwnerSecretUrl` and
   `landscapeUrlSchemaOwnerSecretUrl` to the captured IDs. Use a fresh
   `revisionSuffix` for the configuration change. Preserve runtime URL and
   application secret versions. Validate the copy with
   `jq -e -f deploy/azure-container-apps/scripts/validate-workload-parameters.jq "$WORKLOAD_PARAMETERS" >/dev/null`
   where `WORKLOAD_PARAMETERS` points to the copy. Stop on failure.
5. Review the full `workload.bicep` what-if. Check the identity and secret
   references on `doctor-schema-init`, the identity-free `provision-storage`
   Job and the runtime `AZURE_CLIENT_ID` on web and `doctor-runtime`.
   Stop on any unrelated change. Apply the reviewed configuration in
   Incremental mode with `deployWebApp=false`. Run
   `bash deploy/azure-container-apps/scripts/run-job.sh "$RESOURCE_GROUP" doctor-runtime`
   for the confirmed group. Require `Succeeded` before applying the same
   configuration with `deployWebApp=true` in Incremental mode.
6. Verify that only `doctor-schema-init` attaches the owner identity and
   that the root provisioner has no identity. Confirm the owner identity
   can read both pinned owner secrets without displaying their values.
   Require an access denial for the runtime identity on the same secrets.
   A connection failure is inconclusive. Confirm that the runtime
   vault contains no owner credentials. Exercise an Azure plugin from the
   web container with managed identity. Require one active revision at
   100 % traffic with the installed digest, all expected replicas running,
   HTTP 200 from `/api/health` and `/api/ready` with `ready: true` on the latter,
   and an `X-Elspeth-Instance` header on `/api/system/status`. Confirm
   `deployment_target: azure-container-apps` and check the instance,
   `composer_available`, `composer_missing_keys` and `tutorial_ready`.
   Sign in, verify `/api/auth/me` and run
   a small pipeline through Composer as a user with a workload role.
   Inspect its output and audit history. Review the revision logs and
   retain the verified parameters. Preserve this separation on future changes.

## Image rollout (on hold)

The remaining sections are for reference only. Stop here.

## Safety contract

- Keep the existing infrastructure. Stop if an image-only change would
  create or destroy Azure resources.
- Discover the subscription, resource group, environment, app, active
  revision, image digest, identity and registry from live Azure state; never
  from memory.
- Build or copy a clean, exact Git commit and deploy the registry
  `@sha256:` digest, never a tag.
- Change only the image and the release identity values. Preserve the
  storage mount, every Key Vault secret reference and version, probes, scale
  settings, identity and ingress settings.
- Run the `doctor` Job with the candidate digest before mutating the app.
- Keep `activeRevisionsMode: Single`: the platform activates the candidate
  revision, waits for its replicas to pass startup and readiness, shifts
  traffic and deprovisions the previous revision. The overlap is an
  equal-key overlap the session fences serialise; the epoch sentinel refuses
  an unequal-epoch candidate before it is ready. Both databases stay on Azure
  Database for PostgreSQL Flexible Server; **Azure Files carries no database.**
- Treat `/api/health` as liveness and `/api/ready` as the traffic gate.
- Never print secret values or the resolved secret references.

## Prerequisites

Complete [one-time credential isolation](#one-time-credential-isolation) first.
An image-only update cannot change vault access, Job identities or the web
container's `AZURE_CLIENT_ID`.

- Azure CLI with the `containerapp` extension, `jq`, `curl`, Docker Buildx,
  and an authenticated `az login` context with `Contributor` on the
  resource group and `AcrPush` (or an existing copy) on the registry.
  Install `cosign` only for a signed release. An unsigned RC is supported;
  verify its digest, source label and CLI smoke below.
- A clean source checkout; Python imports bound to it with `PYTHONPATH`.
- The current app is stable: one active revision at 100 % with all replicas
  `Running`.
- The schemas are already current; `--init-schema` is only for an explicitly
  approved fresh database reported `MISSING`, and `STALE` is a stop.

```bash
printf '%s\n' compatibility_transition_unsupported >&2
exit 64
set -Eeuo pipefail
umask 077
export AZURE_CORE_OUTPUT=json
: "${AZURE_SUBSCRIPTION_ID:?set the subscription id}"
: "${RESOURCE_GROUP:?set the resource group}"
: "${CONTAINER_APP:?set the container app name}"
: "${DEPLOY_REF:?set the exact branch, tag, or commit to deploy}"
: "${GHCR_DIGEST:?set the published digest for that image source commit}"
: "${ELSPETH_BASE_URL:?set the exact public HTTPS origin without a trailing slash}"

CANDIDATE_SHA=$(git rev-parse "${DEPLOY_REF}^{commit}")
DEPLOYMENT_CONFIG_SHA=$(git rev-parse HEAD)
test -z "$(git status --porcelain)"
: "${WORKLOAD_PARAMETERS:?absolute path to the concrete workload ARM JSON retained from cold install}"
OPERATOR_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/elspeth/azure-container-apps/${RESOURCE_GROUP}"
mkdir -p "$OPERATOR_DIR"
chmod 700 "$OPERATOR_DIR"
az account set --subscription "$AZURE_SUBSCRIPTION_ID"
```

## 1. Capture the live deployment

```bash
az containerapp show --name "$CONTAINER_APP" --resource-group "$RESOURCE_GROUP" >"$OPERATOR_DIR/live-app.json"
PREVIOUS_REVISION=$(jq -r '.properties.latestReadyRevisionName' "$OPERATOR_DIR/live-app.json")
PREVIOUS_IMAGE=$(jq -r '.properties.template.containers[] | select(.name=="elspeth-web") | .image' "$OPERATOR_DIR/live-app.json")
ACR_LOGIN_SERVER=$(jq -r '.properties.configuration.registries[0].server' "$OPERATOR_DIR/live-app.json")
jq '{mode: .properties.configuration.activeRevisionsMode,
     affinity: .properties.configuration.ingress.stickySessions.affinity,
     scale: .properties.template.scale,
     grace: .properties.template.terminationGracePeriodSeconds}' "$OPERATOR_DIR/live-app.json"
az containerapp revision list --name "$CONTAINER_APP" --resource-group "$RESOURCE_GROUP" \
  --query "[?properties.active].{name:name,traffic:properties.trafficWeight,state:properties.runningState}"
```

Require `activeRevisionsMode == "Single"`, exactly one active revision at
100 %, and a `@sha256:` image reference. Stop on anything else.

## 2. Verify and publish the exact source

`CANDIDATE_SHA` is the image source; `DEPLOYMENT_CONFIG_SHA` is the checkout
containing the deployment templates. They may differ when deploying an
existing RC with corrected Bicep. Use the cold-install registry checks for
ACR role assignment mode, ARM audience authentication and network access.

```bash
test "$(docker buildx imagetools inspect "ghcr.io/dta-au/elspeth@${GHCR_DIGEST}" \
  --format '{{.Manifest.Digest}}')" = "$GHCR_DIGEST"
docker pull --platform linux/amd64 "ghcr.io/dta-au/elspeth@${GHCR_DIGEST}"
test "$(docker image inspect "ghcr.io/dta-au/elspeth@${GHCR_DIGEST}" \
  --format '{{index .Config.Labels "org.opencontainers.image.revision"}}')" = "$CANDIDATE_SHA"
docker run --rm --platform linux/amd64 "ghcr.io/dta-au/elspeth@${GHCR_DIGEST}" --version
docker run --rm --platform linux/amd64 "ghcr.io/dta-au/elspeth@${GHCR_DIGEST}" health --json
az acr login --name "${ACR_LOGIN_SERVER%%.*}"
docker buildx imagetools create --tag "${ACR_LOGIN_SERVER}/elspeth:sha-${CANDIDATE_SHA}" \
  "ghcr.io/dta-au/elspeth@${GHCR_DIGEST}"
ACR_DIGEST=$(az acr manifest show-metadata "${ACR_LOGIN_SERVER}/elspeth:sha-${CANDIDATE_SHA}" \
  --query digest --output tsv)
test "$ACR_DIGEST" = "$GHCR_DIGEST"
CANDIDATE_IMAGE="${ACR_LOGIN_SERVER}/elspeth@${ACR_DIGEST}"
```

For a signed release, additionally verify its signature before deployment:

```bash
cosign verify "ghcr.io/dta-au/elspeth@${GHCR_DIGEST}" \
  --certificate-identity-regexp '^https://github.com/dta-au/elspeth/' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com >/dev/null
```

Skip that signature command for an unsigned RC. Copying an OCI image index
does not automatically copy separate Cosign signature artifacts; an ACR
signature check is meaningful only when that reference was separately signed.

## 3. Review the change with what-if

Use the operator-local ARM JSON retained from installation, never the tracked
`workload.production.bicepparam` compilation example. If that file is missing,
recover the concrete parameter set from the last successful workload deployment
(`az deployment group show --query properties.parameters`) into a new local ARM
parameter envelope before continuing. Compare it to the captured app and Jobs;
do not regenerate secret IDs from the latest Key Vault versions during redeploy.
The local source parameter file remains the rollback reference. Prepare a new
candidate file with only the image and release identity changed:

```bash
NEXT_WORKLOAD_PARAMETERS="$OPERATOR_DIR/workload-${CANDIDATE_SHA}.parameters.json"
test "$WORKLOAD_PARAMETERS" != "$NEXT_WORKLOAD_PARAMETERS"
test ! -e "$NEXT_WORKLOAD_PARAMETERS"
jq --arg image "$CANDIDATE_IMAGE" --arg sha "$CANDIDATE_SHA" '
  .parameters.image.value = $image |
  .parameters.candidateSourceSha.value = $sha |
  .parameters.revisionSuffix.value = ("r" + $sha[0:12])
' "$WORKLOAD_PARAMETERS" >"$NEXT_WORKLOAD_PARAMETERS"
jq -e -f deploy/azure-container-apps/scripts/validate-workload-parameters.jq "$NEXT_WORKLOAD_PARAMETERS" >/dev/null
jq -e --arg name "$CONTAINER_APP" '.parameters.containerAppName.value == $name' "$NEXT_WORKLOAD_PARAMETERS" >/dev/null
az deployment group what-if --resource-group "$RESOURCE_GROUP" \
  --template-file deploy/azure-container-apps/workload.bicep \
  --parameters "@$NEXT_WORKLOAD_PARAMETERS"
```

The expected changes are the container image, revision suffix and candidate
SHA in `ELSPETH_WEB__OPERATOR_TELEMETRY_RELEASE` and
`ELSPETH_ACCEPTANCE_CANDIDATE_SHA` on the app and doctor Jobs.
Any change to secrets, volumes, probes, scale or ingress is a stop.

## 4. Run the doctor Job with the candidate digest

```bash
az deployment group create --name "elspeth-jobs-${CANDIDATE_SHA:0:12}" --resource-group "$RESOURCE_GROUP" \
  --template-file deploy/azure-container-apps/workload.bicep \
  --parameters "@$NEXT_WORKLOAD_PARAMETERS" --parameters deployWebApp=false --mode Incremental
bash deploy/azure-container-apps/scripts/run-job.sh "$RESOURCE_GROUP" doctor-runtime
```

The Job runs `elspeth doctor deployment --json`. Require `Succeeded`.
Stop on `STALE` and leave the stores unchanged.

## 5. Deploy the candidate revision

```bash
az containerapp update --name "$CONTAINER_APP" --resource-group "$RESOURCE_GROUP" \
  --image "$CANDIDATE_IMAGE" --revision-suffix "r${CANDIDATE_SHA:0:12}" \
  --set-env-vars "ELSPETH_ACCEPTANCE_CANDIDATE_SHA=${CANDIDATE_SHA}" \
    "ELSPETH_WEB__OPERATOR_TELEMETRY_RELEASE=${CANDIDATE_SHA}"
```

## 6. Prove the rollout

```bash
az containerapp revision list --name "$CONTAINER_APP" --resource-group "$RESOURCE_GROUP" \
  --query "[?properties.active].{name:name,traffic:properties.trafficWeight,state:properties.runningState,image:properties.template.containers[0].image}"
az containerapp replica list --name "$CONTAINER_APP" --resource-group "$RESOURCE_GROUP" \
  --revision "${CONTAINER_APP}--r${CANDIDATE_SHA:0:12}" --query '[].{name:name,state:properties.runningState}'
```

Require exactly one active revision at 100 % whose image is
`CANDIDATE_IMAGE`, `N` replicas `Running`, and the previous revision
inactive. The platform's own readiness wait is the rollout primitive; the
checks above are the proof.

After successful verification, retain `NEXT_WORKLOAD_PARAMETERS` as the
`WORKLOAD_PARAMETERS` input for the next redeploy. A configuration change uses
the same reviewed concrete parameters with `deployWebApp=true`; the direct
`az containerapp update` above is the image-only path.

## 7. Prove public behaviour and identity

```bash
curl --silent --fail-with-body "$ELSPETH_BASE_URL/api/health"
curl --silent --fail-with-body "$ELSPETH_BASE_URL/api/ready" | jq -e '.ready == true'
curl --silent --fail-with-body --dump-header - "$ELSPETH_BASE_URL/api/system/status" \
  | grep -i '^X-Elspeth-Instance:'
curl --silent --fail-with-body "$ELSPETH_BASE_URL/api/system/status" \
  | jq '{deployment_target, frontend_build, instance_id}'
```

Require HTTP 200 on both probes, an `X-Elspeth-Instance` header and
`deployment_target: azure-container-apps`. Then run the authenticated flow
appropriate to the change: verify `/api/auth/me`, perform a real Composer
request as a user with a workload role, execute a small pipeline through the
configured LLM profile, and inspect its output/audit history. Check
`composer_available`, `composer_missing_keys` and `tutorial_ready` in system
status; health alone does not prove LLM or login setup.

> **LIVE:** the console-log query by revision name that shows no new
> unhandled startup or runtime failure.

## Rollback

Leave the original application and its stores together. For a fresh installation
the record requires `rollback_permitted: false`. Stop and repair forward.
