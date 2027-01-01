# Runbook: Configure Azure Key Vault for ELSPETH Secrets

Set up Azure Key Vault as the secret store for an ELSPETH pipeline.

---

## Symptoms

You need to:
- Load API keys and tokens from Azure Key Vault instead of environment variables
- Ensure secrets are not logged or committed to version control
- Audit which secrets were accessed and when
- Use the same secrets across multiple pipeline runs and environments

---

## Prerequisites

- Azure subscription with permissions to create resources
- `az` CLI installed and logged in (`az login`)
- A resource group where you can create a Key Vault
- Contributor access to the resource group and permission to assign roles on the vault
- ELSPETH with the `azure` and `llm` extras for the pipeline below
- For production: Managed Identity configured (if running on Azure VMs, App Service, AKS)

**Check CLI access:**

```bash
az account show
# Should show your subscription info

az group list --query "[].{name:name,id:id}" | head -5
# List available resource groups
```

---

## Step 1: Create Azure Key Vault

Create a Key Vault instance with appropriate access controls.

### 1.1 Create the Vault

```bash
# Set variables
VAULT_NAME="elspeth-prod-vault"          # Must be globally unique (3-24 chars, alphanumeric + hyphen)
RESOURCE_GROUP="my-resource-group"
LOCATION="eastus"

# Create the vault
az keyvault create \
  --name "$VAULT_NAME" \
  --resource-group "$RESOURCE_GROUP" \
  --location "$LOCATION" \
  --enable-rbac-authorization
```

The `--enable-rbac-authorization` flag is recommended for production. It uses Azure RBAC (Role-Based Access Control) instead of vault policies.

### 1.2 Verify the Vault

```bash
# Get the vault URL
VAULT_URL=$(az keyvault show \
  --name "$VAULT_NAME" \
  --resource-group "$RESOURCE_GROUP" \
  --query properties.vaultUri \
  --output tsv)

echo "Vault URL: $VAULT_URL"
# Output: https://elspeth-prod-vault.vault.azure.net/
```

---

## Step 2: Grant Access to the Vault

Give your user and/or service principal permission to read secrets.

### 2.1 Grant Access to Your User Account

```bash
# Get your Azure user object ID
USER_OBJECT_ID=$(az ad signed-in-user show --query id -o tsv)

# Assign the "Key Vault Secrets Officer" role
# This allows reading, writing, and managing secrets
az role assignment create \
  --role "Key Vault Secrets Officer" \
  --assignee-object-id "$USER_OBJECT_ID" \
  --scope "/subscriptions/$(az account show --query id -o tsv)/resourceGroups/$RESOURCE_GROUP/providers/Microsoft.KeyVault/vaults/$VAULT_NAME"
```

### 2.2 Grant Access to a Service Principal (for production)

If your pipeline runs on an Azure-managed service (VM, App Service, AKS), grant the Managed Identity access:

```bash
# Choose one identity. For App Service:
SERVICE_PRINCIPAL_ID=$(az webapp identity show \
  --name my-app-service \
  --resource-group "$RESOURCE_GROUP" \
  --query principalId \
  -o tsv)

# For AKS instead, set SERVICE_PRINCIPAL_ID to the object ID of the
# managed identity bound to the pod's service account.

# Assign the "Key Vault Secrets User" role (read-only)
az role assignment create \
  --role "Key Vault Secrets User" \
  --assignee-object-id "$SERVICE_PRINCIPAL_ID" \
  --scope "/subscriptions/$(az account show --query id -o tsv)/resourceGroups/$RESOURCE_GROUP/providers/Microsoft.KeyVault/vaults/$VAULT_NAME"
```

### 2.3 Verify Access

```bash
# Test that you can access the vault (should not error)
az keyvault secret list --vault-name "$VAULT_NAME"
```

---

## Step 3: Create Secrets in Key Vault

Add the secrets your pipeline needs.

### 3.1 Common Secrets

Use a mode-0600 temporary file so secret values do not appear in command-line
arguments. Load the provider key from an approved secret source first:

```bash
set +x
set -Eeuo pipefail
: "${AZURE_OPENAI_API_KEY:?load the Azure OpenAI key from the secret store}"
: "${AZURE_OPENAI_ENDPOINT:?set the Azure OpenAI endpoint}"

umask 077
: "${SECRET_DIR:?set an approved private directory for temporary secrets}"
SECRET_FILE=$(mktemp "$SECRET_DIR/elspeth.XXXXXXXX")
chmod 600 "$SECRET_FILE"
trap 'rm -f -- "$SECRET_FILE"' EXIT HUP INT TERM

# Azure OpenAI API key
printf '%s' "$AZURE_OPENAI_API_KEY" >"$SECRET_FILE"
az keyvault secret set \
  --vault-name "$VAULT_NAME" \
  --name "azure-openai-key" \
  --file "$SECRET_FILE" \
  --encoding utf-8 \
  --output none
unset AZURE_OPENAI_API_KEY

# Azure OpenAI endpoint
az keyvault secret set \
  --vault-name "$VAULT_NAME" \
  --name "openai-endpoint" \
  --value "$AZURE_OPENAI_ENDPOINT" \
  --output none

# Generate the audit fingerprint key once for a new installation. Keep it for later runs.
fingerprint_key=$(openssl rand -hex 32)
printf '%s' "$fingerprint_key" >"$SECRET_FILE"
unset fingerprint_key
az keyvault secret set \
  --vault-name "$VAULT_NAME" \
  --name "elspeth-fingerprint-key" \
  --file "$SECRET_FILE" \
  --encoding utf-8 \
  --output none
```

### 3.2 Verify Secrets

```bash
# List all secret names (not values)
az keyvault secret list --vault-name "$VAULT_NAME" --query "[].name"

# Verify a specific secret exists without printing its value
az keyvault secret show \
  --vault-name "$VAULT_NAME" \
  --name "azure-openai-key" \
  --query id \
  --output tsv
```

### 3.3 Rotate Secrets (Later)

Repeat the API key upload in Step 3.1 with the new value.
New CLI runs fetch the new version. Running pipelines keep the old value.

---

## Step 4: Configure Your Pipeline

Update your ELSPETH pipeline settings to load secrets from Key Vault.

### 4.1 Create settings.yaml with Secrets Section

Use your vault URL and Azure deployment name. Provide `input/data.csv`
with a `category` column and create the `output` and `runs` directories.

```yaml
# settings.yaml

# Top-level pipeline config
sources:
  primary:
    plugin: csv
    on_success: classify_input
    options:
      path: input/data.csv
      schema:
        mode: fixed
        fields: ["category: str"]
      on_validation_failure: discard

sinks:
  output:
    plugin: csv
    on_write_failure: discard
    options:
      path: output/results.csv
      schema:
        mode: observed

landscape:
  url: sqlite:///runs/audit.db

# Load secrets from Azure Key Vault
secrets:
  source: keyvault
  vault_url: https://elspeth-prod-vault.vault.azure.net
  mapping:
    AZURE_OPENAI_KEY: azure-openai-key
    AZURE_OPENAI_ENDPOINT: openai-endpoint
    ELSPETH_FINGERPRINT_KEY: elspeth-fingerprint-key

# Now you can use ${AZURE_OPENAI_KEY} in other config sections
transforms:
  - name: classify
    plugin: llm
    input: classify_input
    on_success: output
    on_error: discard
    options:
      provider: azure
      api_key: ${AZURE_OPENAI_KEY}
      endpoint: ${AZURE_OPENAI_ENDPOINT}
      deployment_name: my-deployment
      prompt_template: "Classify this record: {{ row.category }}"
      required_input_fields: [category]
      response_field: classification
      schema:
        mode: observed
```

### 4.2 Important: Vault URL Must Be Literal

The `vault_url` field MUST be a literal HTTPS URL. Environment variable references are NOT supported:

```yaml
# WRONG - This will fail
secrets:
  source: keyvault
  vault_url: ${AZURE_KEYVAULT_URL}  # ERROR: Variables not expanded here
  mapping: ...

# CORRECT - Literal URL
secrets:
  source: keyvault
  vault_url: https://elspeth-prod-vault.vault.azure.net
  mapping: ...
```

### 4.3 Vault URL Is Restricted to Approved Azure Key Vault Endpoints

For security, `vault_url` is validated as a real Azure Key Vault endpoint at
config load — before ELSPETH ever authenticates to it. This prevents a settings
file from aiming ELSPETH's Azure credentials at an arbitrary host. The URL must:

- use HTTPS;
- carry no userinfo (`user:pass@`), no path beyond an optional trailing slash, no query string, and no fragment;
- use no port other than 443;
- have a host ending in an approved Azure Key Vault suffix — `.vault.azure.net`
  (public cloud), `.vault.azure.cn` (China), `.vault.usgovcloudapi.net`
  (US Government), or `.vault.microsoftazure.de` (legacy Germany). Private Link
  keeps the public `<vault>.vault.azure.net` host, so it is already covered.

Anything else is rejected before a credentialed request is made.

#### Optional: pin to exact vaults (deployment allowlist)

The suffix check still permits *any* Azure Key Vault, including one in another
tenant. To close that gap, a deployment can pin the exact vault URL(s) it trusts
via the `ELSPETH_KEYVAULT_ALLOWED_VAULT_URLS` environment variable — set by the
deployment/operator, **never** in pipeline YAML:

```bash
# Comma- or space-separated list of exact vault URLs
export ELSPETH_KEYVAULT_ALLOWED_VAULT_URLS="https://elspeth-prod-vault.vault.azure.net"
```

With a non-empty list, ELSPETH requires an exact match after removing trailing
slashes. With an empty or unset list, the suffix check above is the floor.

Why? Secrets must be loaded before Dynaconf resolves `${VAR}` syntax. The vault URL is needed to fetch the secrets in the first place.

### 4.3 Mapping Format

The `mapping` section maps environment variable names to Key Vault secret names:

```yaml
mapping:
  AZURE_OPENAI_KEY: azure-openai-key           # Env var name -> Vault secret name
  AZURE_OPENAI_ENDPOINT: openai-endpoint
  ELSPETH_FINGERPRINT_KEY: elspeth-fingerprint-key
```

When the pipeline starts:
1. ELSPETH connects to Key Vault using DefaultAzureCredential
2. Fetches the secret value for each entry in `mapping`
3. Injects into environment (e.g., `AZURE_OPENAI_KEY=<secret-value>`)
4. Then Dynaconf resolves `${AZURE_OPENAI_KEY}` to the secret value

---

## Step 5: Verify Setup with Dry-Run

Test that everything works before running the full pipeline.

### 5.1 Run Validation

```bash
# Load the mapped secrets and validate the pipeline
elspeth validate --settings settings.yaml

# Look for "Pipeline configuration valid!"
```

### 5.2 Test Secret Loading (Dry-Run)

```bash
# Load config and secrets without executing any transforms
# This tests authentication and secret resolution
elspeth run \
  --settings settings.yaml \
  --dry-run

# Look for "Dry run mode - would execute:" and the sources, transforms and sinks.
```

### 5.3 Full Pipeline Test

Validation and dry runs write the same begin/outcome secret-access evidence
as execution. They do not create a run merely to hold that evidence.

```bash
# Run the actual pipeline
elspeth run --settings settings.yaml --execute

# Monitor progress
# If successful: all rows processed, no auth errors
# If failed: see Troubleshooting section below
```

### 5.4 Check Secret Resolution Audit Trail

```bash
# Query the audit database for secret resolutions
sqlite3 runs/audit.db "
  SELECT
    occurrence_kind,
    env_var_name,
    source,
    secret_name,
    outcome,
    failure_class,
    fingerprint,
    resolution_latency_ms,
    timestamp
  FROM secret_resolutions
  ORDER BY timestamp DESC
  LIMIT 10;
"

# Output shows:
# - occurrence_kind: which command, request or worker made the access
# - env_var_name and source: the trusted declaration and its source
# - secret_name: the Key Vault name when source is keyvault
# - outcome: pending, success or failure; pending has no terminal meaning
# - failure_class: closed failure category, present only on failure
# - fingerprint: optional HMAC fingerprint on success (not the value itself)
# - resolution_latency_ms: access time when settled
# - timestamp: when the access began (Unix seconds)
```

When present, the fingerprint allows auditors to compare successful accesses
under the same fingerprint key without storing the secret value.

---

## Troubleshooting

### Error: "DefaultAzureCredential could not find valid credentials"

**Symptom:** Pipeline fails during secret loading with authentication error.

**Causes & Solutions:**

1. **Not logged in to Azure CLI:**
   ```bash
   az login
   # Complete the browser-based login flow
   ```

2. **Using service principal with wrong credentials:**
   ```bash
   # Authenticate through the deployment's approved workload identity or
   # protected service-principal flow; do not paste a client secret here.
   az account show --query tenantId
   ```

3. **Running on Azure VM without Managed Identity:**
   - If using App Service: Configure Managed Identity in Settings → Identity
   - If using AKS: Enable workload identity and bind it to the pod
   - If using VM: Assign a Managed Identity in the Azure portal

4. **Credential cache expired:**
   ```bash
   az logout && az login
   ```

### Error: "Secret 'XXX' not found in Key Vault"

**Symptom:** Pipeline fails with "Secret not found" error for a specific secret name.

**Causes & Solutions:**

1. **Wrong secret name in mapping:**
   ```yaml
   # Check what secrets exist in your vault
   # (Wrong name in mapping)
   mapping:
     AZURE_OPENAI_KEY: azure-openai-kee  # TYPO!

   # Correct:
   mapping:
     AZURE_OPENAI_KEY: azure-openai-key
   ```

2. **Secret doesn't exist in vault:**
   ```bash
   # List all secrets to verify
   az keyvault secret list \
     --vault-name "elspeth-prod-vault" \
     --query "[].name"

   # If missing, repeat Step 3.1's file-backed secret creation procedure.
   ```

3. **Wrong vault name in settings:**
   ```yaml
   # Wrong vault URL
   vault_url: https://elspeth-dev-vault.vault.azure.net

   # Correct (matches where you created the vault)
   vault_url: https://elspeth-prod-vault.vault.azure.net
   ```

### Error: "Forbidden" or "Access Denied"

**Symptom:** Authentication succeeds but secret fetch fails with permission error.

**Causes & Solutions:**

1. **Missing RBAC role assignment:**
   ```bash
   # Check your role assignment
   az role assignment list \
     --assignee "operator@example.com" \
     --resource-group "my-resource-group" \
     --query "[].roleDefinitionName"

   # Should show "Key Vault Secrets Officer" or "Key Vault Secrets User"

   # If missing, grant access (see Step 2 above)
   ```

2. **Service principal is not in the correct scope:**
   ```bash
   # If using Managed Identity on App Service:
   az webapp identity show --name my-app --resource-group my-group

   # Copy the principalId and create role assignment to the vault
   az role assignment create \
     --role "Key Vault Secrets User" \
     --assignee-object-id "<principalId>" \
     --scope "/subscriptions/.../vaults/elspeth-prod-vault"
   ```

3. **RBAC changes need time to propagate:**
   ```bash
   # Wait 1-2 minutes for Azure RBAC to propagate
   # Then retry
   sleep 60
   elspeth run --settings settings.yaml --execute
   ```

### Error: "vault_url cannot contain ${VAR}"

**Symptom:** Configuration error when vault_url uses environment variable syntax.

**Causes & Solutions:**

```yaml
# WRONG - Causes error
secrets:
  source: keyvault
  vault_url: ${AZURE_KEYVAULT_URL}  # Not allowed!
  mapping: ...

# CORRECT - Use literal URL
secrets:
  source: keyvault
  vault_url: https://elspeth-prod-vault.vault.azure.net
  mapping: ...
```

**Why?** ELSPETH checks the literal `vault_url` before expanding variables, even when the variable is already set.

**If you need dynamic vault URLs:**

Option 1: Use a literal URL per environment:
```yaml
# dev-settings.yaml
vault_url: https://elspeth-dev-vault.vault.azure.net

# prod-settings.yaml
vault_url: https://elspeth-prod-vault.vault.azure.net
```

Option 2: Use environment variable BEFORE ELSPETH starts:
```bash
# Shell script
VAULT_NAME="elspeth-${ENVIRONMENT}-vault"
VAULT_URL="https://${VAULT_NAME}.vault.azure.net"

# Dynamically generate settings.yaml with the URL
sed "s|VAULT_URL_PLACEHOLDER|$VAULT_URL|g" settings.template.yaml > settings.yaml

# Then run pipeline
elspeth run --settings settings.yaml --execute
```

### Error: "ELSPETH_FINGERPRINT_KEY is required when loading secrets from Key Vault"

**Symptom:** Pipeline fails before loading Key Vault secrets because no fingerprint key is available.

**Why:** Key Vault secret loading records audit fingerprints for every resolved secret. ELSPETH requires `ELSPETH_FINGERPRINT_KEY` either in the environment before startup or in the Key Vault mapping.

**Solution:**

```bash
# Create a random fingerprint key
# Repeat Step 3.1's file-backed fingerprint-key creation procedure.

# Or set the fingerprint key in the process environment before ELSPETH starts
export ELSPETH_FINGERPRINT_KEY="$(openssl rand -hex 32)"
```

If you use the environment approach, remove it from the Key Vault mapping:

```yaml
mapping:
  AZURE_OPENAI_KEY: azure-openai-key
  AZURE_OPENAI_ENDPOINT: openai-endpoint
  # ELSPETH_FINGERPRINT_KEY: elspeth-fingerprint-key  <- Remove this line
```

---

## Migration from Old Approach

If you previously used environment variables for secrets, migrate to Key Vault.

### Before (Environment Variables)

```bash
# Old: secrets stored in .env or exported in shell
export AZURE_OPENAI_KEY="fake_azure_openai_key_for_docs_only"
export AZURE_OPENAI_ENDPOINT="https://example-resource.openai.azure.com/"

# .env file (only for local development, and never committed)
AZURE_OPENAI_KEY=fake_azure_openai_key_for_docs_only
AZURE_OPENAI_ENDPOINT=https://example-resource.openai.azure.com/

# The Step 4.1 pipeline used ${AZURE_OPENAI_KEY} without a secrets section.
```

**Problems with old approach:**
- Secrets can be accidentally committed to git if in .env
- Hard to rotate secrets across multiple pipelines
- No audit trail of which secrets were used when
- Different secrets needed per environment = multiple .env files

### After (Key Vault)

```yaml
# settings.yaml
secrets:
  source: keyvault
  vault_url: https://elspeth-prod-vault.vault.azure.net
  mapping:
    AZURE_OPENAI_KEY: azure-openai-key
    AZURE_OPENAI_ENDPOINT: openai-endpoint
    ELSPETH_FINGERPRINT_KEY: elspeth-fingerprint-key

# Keep the pipeline and its ${AZURE_OPENAI_KEY} reference as in Step 4.1.
```

**Properties:**
- Secret values are fetched at startup and injected into the process environment; plaintext is not stored in ELSPETH's audit records
- RBAC controls who can access each secret
- Audit trail shows when/which secrets were accessed
- Same settings template across environments, with a literal vault URL for each
- New CLI runs fetch rotated values at startup

### Provisioning Steps

1. **Create Key Vault** (Step 1 above)

2. **Grant access to your user/service** (Step 2 above)

3. **Check for exposure before storing secrets.** If `.env` was ever committed,
   treat every secret it contained as exposed. Follow your incident procedure,
   issue replacements and revoke the exposed credentials at the provider.
   Use Step 3.1 to store only unexposed values and Step 3.2 to verify them.

4. **Update settings.yaml** to add `secrets:` section (Step 4 above)

5. **Test with dry-run** (Step 5.2 above)

6. **Stop tracking `.env`** if it is still tracked. This leaves earlier commits
   and existing copies unchanged. Review the staged changes before committing.
   ```bash
   umask 077
   git rm --cached -- .env
   printf '\n.env\n' >> .gitignore
   git add -- .gitignore
   git diff --cached --name-status
   ```

7. **Record the vault authentication and access-grant steps in the deployment instructions.**

---

## Audit Trail: Secret Resolutions

ELSPETH records every access named by its trusted secret declarations. Accesses
with a writable Landscape use `secret_resolutions`. Web commits a begin before
the access; command-line processes commit completed accesses together when the
Landscape opens. An access needed before the store can open uses a structured
operational outcome entry, and command-line Key Vault calls also emit a pending
begin marker before the provider call.

### Viewing Secret Resolutions

```bash
# Connect to the audit database
sqlite3 runs/audit.db

# Query secret resolution records
SELECT
  occurrence_id,
  occurrence_kind,
  run_id,
  principal_id,
  env_var_name,
  source,
  vault_url,
  secret_name,
  outcome,
  failure_class,
  fingerprint,
  resolution_latency_ms,
  timestamp,
  settled_at
FROM secret_resolutions
WHERE run_id = '<RUN_ID>'
ORDER BY timestamp, resolution_id;
```

### What Gets Recorded

| Field | What It Contains | Why |
|-------|------------------|-----|
| `occurrence_id`, `occurrence_kind` | The command, request, server or worker occurrence | Keeps independent resolvers distinct |
| `run_id` | The pipeline run ID, when a run exists | Links an access to its run without requiring one |
| `principal_id` | The requesting Web principal, for Web accesses | Keeps accesses attributable without storing a value |
| `env_var_name`, `source` | Trusted declaration name and `env`, `keyvault` or `user` | Identifies the ELSPETH access and source |
| `vault_url`, `secret_name` | Key Vault identity, only for `keyvault` | Identifies the requested vault entry |
| `timestamp`, `settled_at` | Begin and terminal time | A missing settlement leaves the access pending |
| `outcome`, `failure_class` | Pending, success, or one closed failure class | Distinguishes terminal outcomes without provider text |
| `fingerprint` | Optional HMAC-SHA256 on success | Compares successful values under the same fingerprint key |
| `resolution_latency_ms` | Access time when settled | Supports operational timing review |

### Why Fingerprints Instead of Values?

For audit integrity, we record a fingerprint (HMAC) of the secret, not the secret itself:

```python
# Never stored in audit trail:
secret_value = "fake_secret_value_for_docs_only"

# Stored instead:
fingerprint = hmac.new(
    fingerprint_key.encode(),
    secret_value.encode(),
    hashlib.sha256
).hexdigest()
# Result: a1b2c3d4e5f6... (deterministic, no way to reverse)
```

**Benefits:**
- Auditors can compare successful accesses under the same fingerprint key.
- An operator can identify every recorded use of a selected fingerprint.
- Pending, successful and failed accesses remain distinguishable.
- The resolution record stores no secret value or value length.

---

## Performance Considerations

### Secret Loading Latency

The first lookup initialises the Azure client. The loader caches successful lookups by secret name for its lifetime.

```bash
# Check resolution_latency_ms in audit trail
sqlite3 runs/audit.db "
  SELECT
    secret_name,
    AVG(resolution_latency_ms) as avg_latency,
    MAX(resolution_latency_ms) as max_latency
  FROM secret_resolutions
  GROUP BY secret_name;
"

# Example output:
# secret_name                | avg_latency | max_latency
# azure-openai-key           | 45          | 230
# openai-endpoint            | 15          | 18
# elspeth-fingerprint-key    | 12          | 15
```

### Optimization

For pipelines with many runs, consider:

1. **Reduce secret count:** Only load secrets your pipeline actually uses

   ```yaml
   # Don't add unused secrets to mapping
   mapping:
     AZURE_OPENAI_KEY: azure-openai-key        # Used
     # DATABASE_PASSWORD: db-password           # Commented out (not used)
   ```

2. **Cache in environment:** For settings files using `secrets.source: env`,
   pre-load the required values, including the fingerprint key, before running
   multiple pipelines.

   ```bash
   # Load once
   export AZURE_OPENAI_KEY=$(az keyvault secret show \
     --vault-name "elspeth-prod-vault" \
     --name "azure-openai-key" \
     --query value --output tsv)

   # Run 100 pipelines - env vars reused, no Key Vault calls
   for i in {1..100}; do
     elspeth run --settings settings-$i.yaml --execute
   done
   ```

   With `secrets.source: env`, ELSPETH records each access to a trusted
   declaration with source `env`; no Key Vault request is made. Credentials
   that a provider SDK obtains through its own default credential chain are
   resolved by the SDK and are not ELSPETH accesses.

---

## See Also

- [Configuration Reference](../reference/configuration.md#secrets-settings) - Complete secrets section documentation
- [Resume Failed Run](resume-failed-run.md) - How to resume if secret loading fails
- [Incident Response](incident-response.md) - Troubleshooting any pipeline issues
