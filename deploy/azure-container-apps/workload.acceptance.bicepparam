// Acceptance probe shape: Multiple revision mode, one replica per revision, no
// session affinity (unsupported outside single revision mode), and a runtime
// role label. This is a compilation fixture. The driver uses resolved nonlocal
// auth parameters with both roles' URLs, selects a then b by runtimeRoleLabel
// with distinct revision suffixes and splits traffic 50/50 by label.
using 'workload.bicep'

param environmentResourceId = '/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/elspeth-acc-RUN-ID/providers/Microsoft.App/managedEnvironments/elspeth-env'
param identityResourceId = '/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/elspeth-acc-RUN-ID/providers/Microsoft.ManagedIdentity/userAssignedIdentities/elspeth-id'
param identityClientId = '00000000-0000-0000-0000-000000000000'
param schemaOwnerIdentityResourceId = '/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/elspeth-acc-RUN-ID/providers/Microsoft.ManagedIdentity/userAssignedIdentities/elspeth-schema-owner-id'
param nfsStorageName = 'elspeth'
param candidateSourceSha = '0000000000000000000000000000000000000000'
param containerAppName = 'elspeth-web'
param image = 'elspethregistry.azurecr.io/elspeth@sha256:0000000000000000000000000000000000000000000000000000000000000000'
param provisionStorageImage = 'mcr.microsoft.com/azurelinux/base/core@sha256:0000000000000000000000000000000000000000000000000000000000000000'
param revisionSuffix = 'candidate-a'
param activeRevisionsMode = 'Multiple'
param stickySessionsAffinity = 'none'
param minReplicas = 1
param maxReplicas = 1
param terminationGracePeriodSeconds = 60
param composerTransportIdleCeilingSeconds = 210
param composerMaxCompositionTurns = 50
// Placeholder: set to your model gateway's prompt-token limit before deploying.
param composerContextMaxPromptTokens = 200000
param composerMaxDiscoveryTurns = 20
param composerTimeoutSeconds = 180
param composerRateLimitPerMinute = 10
// Disposable acceptance registers its test user through the local-auth harness.
// Production uses SSO with registration closed; never reuse this auth shape there.
param authProvider = 'local'
param registrationMode = 'open'
param composerModel = 'gpt-5.5'
param composerAdvisorModel = 'anthropic/claude-sonnet-4-6'
param runtimeRoleLabel = 'a'
param acceptanceRuntimeSecretUrls = {
  a: {
    sessionDbUrl: 'https://elspeth-kv-example.vault.azure.net/secrets/elspeth-session-db-url-runtime-a/00000000000000000000000000000000'
    landscapeUrl: 'https://elspeth-kv-example.vault.azure.net/secrets/elspeth-landscape-url-runtime-a/00000000000000000000000000000000'
  }
  b: {
    sessionDbUrl: 'https://elspeth-kv-example.vault.azure.net/secrets/elspeth-session-db-url-runtime-b/00000000000000000000000000000000'
    landscapeUrl: 'https://elspeth-kv-example.vault.azure.net/secrets/elspeth-landscape-url-runtime-b/00000000000000000000000000000000'
  }
}
param webCpu = '1.0'
param webMemory = '2Gi'
param sessionDbUrlRuntimeSecretUrl = 'https://elspeth-kv-example.vault.azure.net/secrets/elspeth-session-db-url-runtime/00000000000000000000000000000000'
param landscapeUrlRuntimeSecretUrl = 'https://elspeth-kv-example.vault.azure.net/secrets/elspeth-landscape-url-runtime/00000000000000000000000000000000'
param sessionDbUrlSchemaOwnerSecretUrl = 'https://elspeth-skv-example.vault.azure.net/secrets/elspeth-session-db-url-schema-owner/00000000000000000000000000000000'
param landscapeUrlSchemaOwnerSecretUrl = 'https://elspeth-skv-example.vault.azure.net/secrets/elspeth-landscape-url-schema-owner/00000000000000000000000000000000'
param secretKeySecretUrl = 'https://elspeth-kv-example.vault.azure.net/secrets/elspeth-secret-key/00000000000000000000000000000000'
param shareableLinkSigningKeySecretUrl = 'https://elspeth-kv-example.vault.azure.net/secrets/elspeth-shareable-link-signing-key/00000000000000000000000000000000'
param fingerprintKeySecretUrl = 'https://elspeth-kv-example.vault.azure.net/secrets/elspeth-fingerprint-key/00000000000000000000000000000000'
param operatorMetricsBearerTokenSecretUrl = 'https://elspeth-kv-example.vault.azure.net/secrets/elspeth-operator-metrics-bearer-token/00000000000000000000000000000000'
param composerEndpointApiKeySecretUrl = ''
param extraEnvironment = []
param tags = {
  'elspeth.stack': 'acceptance'
}
