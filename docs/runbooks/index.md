# Runbooks

Operational procedures for ELSPETH pipeline management.

---

## Quick Reference

| Runbook | When to Use |
|---------|-------------|
| [Store compatibility](staging-session-db-recreation.md#current-procedure) | Prepare empty stores and preserve existing data |
| [Identity cutover](identity-workflow-cutover.md) | Admit people in a new installation |
| [Azure Composer troubleshooting](azure-llm-composer-troubleshooting.md) | Diagnose model service issues |
| [Key Vault secrets](configure-keyvault-secrets.md) | Supply deployment secrets |
| [CSV row retention](csv-required-row-retention.md) | Investigate required fields |
| [Resume Failed Run](resume-failed-run.md) | Pipeline crashed or was interrupted |
| [Investigate Routing](investigate-routing.md) | Need to explain why a row was routed |
| [Scheduler Lease Recovery](scheduler-lease-recovery.md) | Token work items stuck `leased`, SCREAM invariant fired, `attempt` churn from lease expiries, or (N>1) dead-leader takeover, a wedged lock-holder, or follower recovery |
| [Sink Effect Recovery](sink-effect-recovery.md) | Sink publication is response-lost, an effect lease expired, reconciliation is `UNKNOWN`, or a successor is blocked |
| [Database Maintenance](database-maintenance.md) | Audit DB growing large, need cleanup |
| [Incident Response](incident-response.md) | Production issue needs investigation |
| [Backup and Recovery](backup-and-recovery.md) | Backup audit trail, restore from backup |
| [Staging Hardware Upgrade Recovery](staging-hardware-upgrade-recovery.md) | Capture a single-host Docker recovery set and check which archives passed verification, recover after a VM resize or replacement, and resume Composer tests on a copied graph with the `scripts/staging/` tools |
| [Composer Edit Battery](composer-edit-battery.md) | Measure a long run of small Composer edits on a very large graph through ordinary chat: per-edit verdicts, history shedding, provider and server time, and the K-of-N gold measure |
| [VM Live-Container Composer Hotfix](vm-live-container-composer-hotfix.md) | Proposed, reviewed method for installing a small tested Python change into a stopped container's writable layer, with code-only rollback |
| [Deployment Platforms](../reference/deployment-platforms.md) | Choose Compose, AWS ECS, native Linux, Azure Ubuntu VM, or Azure Container Apps; ACA has desktop acceptance for Single/sticky with local PostgreSQL runtime evidence; Kubernetes is BYO |
| [Native Linux and Azure Ubuntu VM Deployment](ansible-ubuntu-deployment.md) | Install one systemd-managed web process on Ubuntu; Azure may use one VM behind Front Door |
| [Caddy Development Install Refresh](caddy-development-refresh.md) | Rebuild the frontend and restart the repository-specific source-checkout service behind Caddy |
| [AWS ECS Cold Install](aws-ecs-cold-install.md) | Create a complete disposable stack with the tracked Scenario A Terraform package, including Aurora, monitoring, and Bedrock |
| [AWS ECS Existing-Service Redeploy](aws-ecs-existing-service-redeploy.md) | Build, scan, and deploy an immutable image to an existing ECS/Fargate service |
| [AWS ECS Full Disposable Acceptance](aws-ecs-deployment.md) | Stop before provisioning. Read the stop notice first. Full Scenario A acceptance is on hold in 0.8.22. |
| [AWS ECS Bedrock Opus and Sonnet](aws-ecs-bedrock-opus-sonnet.md) | Configure and validate operator-approved Bedrock Opus and Sonnet profiles on ECS |
| [Azure Container Apps Cold Install](azure-container-apps-cold-install.md) | Install a new environment using the Bicep bundle, external PostgreSQL and NFS Azure Files |
| [Azure Container Apps Existing-Service Redeploy](azure-container-apps-existing-service-redeploy.md) | On hold in 0.8.22. Read the notice first. Existing installations keep their application and stores |
| [Azure Container Apps Full Disposable Acceptance](azure-container-apps-deployment.md) | Live acceptance is on hold in 0.8.22. Read the notice first |
| [Audit Tier-1 Violation](audit-tier1-violation.md) | Compose-loop audit counters or audit-grade transcript logging fail |

---

## For maintainers

- [Branch protection](ci-branch-protection.md)
- [Staging browser checks](staging-playwright.md)

## Common Tasks

### Check Pipeline Status

[Confirm the audit database](database-maintenance.md#assess-current-state) before using the example path `runs/audit.db`. The CLI default is `data/audit.db`.

```bash
# Validate configuration
elspeth validate --settings pipeline.yaml

# List recent runs
sqlite3 -readonly runs/audit.db "SELECT run_id, status, started_at FROM runs ORDER BY started_at DESC LIMIT 10;"
```

### Quick Health Check

```bash
elspeth health --verbose
```

### View Available Plugins

```bash
elspeth plugins list
```

---

## Emergency Contacts

> **⚠️ Customize This Section:** Replace these generic contacts with your organization's actual contacts before deploying these runbooks.

| Issue | Contact |
|-------|---------|
| Pipeline failures | On-call engineer (e.g., PagerDuty, Slack #oncall) |
| Data integrity concerns | Data team lead |
| Audit trail questions | Compliance team |

---

## See Also

- [Configuration Reference](../reference/configuration.md)
- [Docker Guide](../guides/docker.md)
- [Your First Pipeline](../guides/your-first-pipeline.md)
