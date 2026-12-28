# Test selection and failure triage

## Verification matrix

Choose the smallest set that can falsify the change. Combine rows when a
change crosses surfaces. Run every lane with `PYTHONPATH` bound to the
worktree's `src` and `elspeth-lints/src` and `.venv/bin/pytest` executed
directly; never sync into the shared `.venv` from a worktree.

| Changed surface | Before publish | After deploy |
|---|---|---|
| Dockerfile, lockfile, extras | deployment/startup unit lane; local image smoke | doctor Job; revision image digest; both probes |
| Deployment contract, doctor, readiness | `tests/unit/web/test_deployment_contract.py`, doctor and readiness tests; focused PostgreSQL testcontainers | doctor Job; revision/replica facts; both probes |
| Bicep bundle or parameters | `tests/unit/deployment/test_azure_container_apps_bundle.py` (compiled ARM, never Bicep text) | `what-if` shows only the intended change |
| Runbooks or this skill | `tests/unit/web/test_azure_container_apps_runbook_contract.py` | no container redeploy |
| Session or Landscape schema | affected unit/integration tests; PostgreSQL testcontainers | doctor read-only; `--init-schema` only for a fresh `MISSING` schema |
| Frontend | `npm ci`, typecheck, lint, frontend tests | authenticated browser flow |
| Azure Blob source/sink | targeted blob tests | the `verify-blob-managed-identity` Job |
| Auth/SSO | auth unit/frontend tests | fresh login, `/api/auth/me`, refresh, logout |
| Composer/tutorial | targeted composer/tutorial tests | authenticated create/save/run flow |
| Config or secret reference only | validation/profile tests | new Key Vault secret version, new revision, doctor, affected live check |

The repository's default pytest options exclude `slow`, `stress`,
`performance`, `live_provider`, `timing_sensitive` and `testcontainer`; `-m testcontainer -n 0` selects the container
lane explicitly.

## Failure ladder

### 1. Authentication or subscription

`az account show` fails or names the wrong subscription: the human runs
`az login`; never edit `~/.azure` around the failure.

### 2. Image copy

`imagetools create` fails: the selected GHCR digest does not exist
or `az acr login` expired. A digest mismatch after the
copy means something rebuilt instead of copying; stop.
Unsigned RCs use digest/source-label/CLI verification; missing CI signatures
are expected. Only run signature verification for a selected signed release.

### 3. Revision provisioning

`Provisioning failed` with `ErrImagePull`: the user-assigned identity lacks
`AcrPull` on this registry (role assignments can take up to 24 h to reach a
cached token), the registry is ABAC-enabled and ignores that role, ARM-token
authentication is disabled, the VNet cannot reach the registry, or the digest
is absent. Inspect the registry before changing shared settings.
`ContainerCrashing`: read the console
logs, then run the doctor Job. `Timeout`: the startup budget (15 s × 10) is
too small for the SKU; raise CPU/memory before the period.

### 4. Doctor or startup

If `settings_load` fails, check the four mandatory Composer budgets, prompt-token
limit and transport ceiling in the shared Bicep contract environment.
Web-only extras do not flow to doctors.
Check endpoint URL/key pairing independently for primary and advisor roles.
Classify from the `--json` report: `session_schema`/`landscape_schema`
(`MISSING` needs the schema-owner init Job; `STALE` is a compatibility
decision), `payload_store_writable`/
`blob_writable` (NFS ownership; the `provision-storage` Job runs as root
with `NoRootSquash`), or a Key Vault reference version that does not exist.
Require the ACA doctor's `session_tls`/`landscape_tls` checks on its initial
preflight schema-inspection connections. Failed TLS preflight blocks schema
initialization. Separate initialization/final-verification connections are not
independently measured by these checks. For TLS errors,
retain `sslmode=verify-full&sslrootcert=system`; fix the server FQDN, private
DNS and CA trust. Weaker modes with system roots are rejected by libpq.
The cold-install runbook distinguishes the doctor's runtime-credential
connections from an operator's separate connection. Neither observes every
subsequent web socket or establishes live Azure acceptance.

### 5. Readiness

`Degraded`: one replica fails `/api/ready`; the platform restarts it up to
the failure threshold. `503` is a dependency failure, not liveness.

### 6. HTTP and authentication

`401 /api/auth/me` before login is expected. A `504` after roughly four
minutes is the fixed ingress request timeout; the composer transport ceiling
must not exceed it.

### 7. Replica behaviour

A `409 Session operation is already active` from the other replica is the
fence working. Correlate by session id and `X-Elspeth-Instance`; a repeated
409 after the lease (30 s) has expired points at the membership writer or
the orphan sweep.

## Rollback decision

**Current policy: new stores only.** Existing-store redeployment, transition,
and rollback are held, even if an older compatibility record permits rollback.
Follow the [existing-service runbook](../../../../docs/runbooks/azure-container-apps-existing-service-redeploy.md).
Preserve the existing stores and diagnose the failure; this matrix does not
authorize a transition. An authorized fresh installation follows the
[cold-install runbook](../../../../docs/runbooks/azure-container-apps-cold-install.md).

## Full environment acceptance caveat

`docs/runbooks/azure-container-apps-deployment.md` is the disposable
replica > 1 acceptance program with its four probes and evidence
collection. It is not the everyday redeploy workflow, and until its
sanitized receipt exists it describes a program under acceptance.
