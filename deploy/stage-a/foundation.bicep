targetScope = 'resourceGroup'

@description('Approved Azure region for the dedicated Stage A foundation.')
@minLength(1)
param location string
param tags object
param registryName string
@allowed(['Basic', 'Standard'])
param registrySku string
param storageAccountName string
@allowed(['Standard_LRS', 'Standard_ZRS'])
param storageSku string
param inputContainerName string
param outputContainerName string
param identityName string
param environmentName string

@description('The supported network shape requires approval for Entra-authenticated public service endpoints; no anonymous data access. Private Link/controlled egress require a different reviewed landing-zone design.')
param endpointAccess 'Enabled'

@description('Approved lifecycle deletion age in days for review artifacts, including versions and snapshots.')
@minValue(1)
param outputRetentionDays int
@description('Approved lifecycle deletion age in days for release manifests, including versions and snapshots. Cover the approved rollback window.')
@minValue(1)
param releaseRetentionDays int
@description('Approved additional recovery window for soft-deleted blobs and containers.')
@minValue(1)
@maxValue(365)
param softDeleteDays int

param workspaceName string
@description('Approved Log Analytics retention in days.')
@minValue(30)
@maxValue(730)
param logRetentionDays int
param actionGroupName string
@description('Approved Azure Monitor action group location. Check regional action group support before provisioning.')
@minLength(1)
param actionGroupLocation string
@minLength(1)
@maxLength(12)
param actionGroupShortName string
@description('Approved operations notification mailbox; never an alert product recipient or runtime credential.')
@secure()
@minLength(1)
param operationsEmail string

param budgetName string
@description('Approved monthly budget amount in the subscription billing currency.')
@minValue(1)
param monthlyBudgetAmount int
@description('Approved first day of a calendar month (UTC ISO 8601).')
@minLength(1)
param budgetStartDate string
@description('Approved budget expiry (UTC ISO 8601); Cost Management stops evaluating at expiry.')
@minLength(1)
param budgetEndDate string
@description('Approved threshold as a percent of the monthly budget.')
@minValue(1)
@maxValue(1000)
param budgetThresholdPercent int

var stageTags = union(tags, { environment: 'nonproduction', stage: 'A' })
var distinctOutputName = toLower(outputContainerName) != toLower(inputContainerName)
  ? outputContainerName
  : fail('Stage A input and output containers must differ.')

resource registry 'Microsoft.ContainerRegistry/registries@2025-11-01' = {
  name: registryName
  location: location
  tags: stageTags
  sku: {
    name: registrySku
  }
  properties: {
    adminUserEnabled: false
    anonymousPullEnabled: false
    publicNetworkAccess: endpointAccess
    // This dedicated registry deliberately uses AcrPull, not the ABAC repository role model.
    roleAssignmentMode: 'LegacyRegistryPermissions'
    policies: {
      // Required by Container Apps managed-identity image pulls.
      azureADAuthenticationAsArmPolicy: {
        status: 'enabled'
      }
    }
  }
}

resource storage 'Microsoft.Storage/storageAccounts@2025-01-01' = {
  name: storageAccountName
  location: location
  tags: stageTags
  kind: 'StorageV2'
  sku: {
    name: storageSku
  }
  properties: {
    isHnsEnabled: false
    isNfsV3Enabled: false
    isSftpEnabled: false
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false
    allowCrossTenantReplication: false
    defaultToOAuthAuthentication: true
    supportsHttpsTrafficOnly: true
    minimumTlsVersion: 'TLS1_2'
    publicNetworkAccess: endpointAccess
  }
}

resource blobService 'Microsoft.Storage/storageAccounts/blobServices@2025-01-01' = {
  parent: storage
  name: 'default'
  properties: {
    isVersioningEnabled: true
    deleteRetentionPolicy: {
      enabled: true
      days: softDeleteDays
    }
    containerDeleteRetentionPolicy: {
      enabled: true
      days: softDeleteDays
    }
  }
}

resource input 'Microsoft.Storage/storageAccounts/blobServices/containers@2025-01-01' = {
  parent: blobService
  name: inputContainerName
  properties: {
    publicAccess: 'None'
  }
}

resource output 'Microsoft.Storage/storageAccounts/blobServices/containers@2025-01-01' = {
  parent: blobService
  name: distinctOutputName
  properties: {
    publicAccess: 'None'
  }
}

resource lifecyclePolicy 'Microsoft.Storage/storageAccounts/managementPolicies@2025-01-01' = {
  parent: storage
  name: 'default'
  properties: {
    policy: {
      rules: [for policy in [
        { name: 'expire-release-input', container: input.name, days: releaseRetentionDays }
        { name: 'expire-review-artifacts', container: output.name, days: outputRetentionDays }
      ]: {
        name: policy.name
        enabled: true
        type: 'Lifecycle'
        definition: {
          filters: {
            blobTypes: ['blockBlob']
            prefixMatch: ['${policy.container}/']
          }
          // Expiry is asynchronous; soft-deleted data has a separate recovery interval.
          actions: {
            baseBlob: {
              delete: {
                daysAfterCreationGreaterThan: policy.days
              }
            }
            version: {
              delete: {
                daysAfterCreationGreaterThan: policy.days
              }
            }
            snapshot: {
              delete: {
                daysAfterCreationGreaterThan: policy.days
              }
            }
          }
        }
      }]
    }
  }
}

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: identityName
  location: location
  tags: stageTags
}

// Only the job's identity is granted access here. No release or human principals.
resource acrPull 'Microsoft.Authorization/roleDefinitions@2022-04-01' existing = {
  scope: subscription()
  name: '7f951dda-4ed3-4680-a7ca-43fe172d538d'
}

resource blobRead 'Microsoft.Authorization/roleDefinitions@2022-04-01' existing = {
  scope: subscription()
  name: '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1'
}

resource blobWrite 'Microsoft.Authorization/roleDefinitions@2022-04-01' = {
  name: guid(resourceGroup().id, 'stage-a-blob-write')
  properties: {
    roleName: 'Stage A blob writer ${uniqueString(resourceGroup().id)}'
    type: 'CustomRole'
    description: 'Writes Stage A block blobs, without read, list, delete, container management, or delegation-key rights.'
    assignableScopes: [resourceGroup().id]
    permissions: [
      {
        actions: []
        // Multipart block uploads need write; create-only add/action cannot commit a block list.
        // Version pinning plus the runner's conditional writes are not a WORM policy.
        dataActions: ['Microsoft.Storage/storageAccounts/blobServices/containers/blobs/write']
      }
    ]
  }
}

resource pullAssignment 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: registry
  name: guid(registry.id, identity.id, acrPull.id)
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: acrPull.id
  }
}

resource inputAssignment 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: input
  name: guid(input.id, identity.id, blobRead.id)
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: blobRead.id
  }
}

resource outputAssignment 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: output
  name: guid(output.id, identity.id, blobWrite.id)
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: blobWrite.id
  }
}

resource workspace 'Microsoft.OperationalInsights/workspaces@2025-02-01' = {
  name: workspaceName
  location: location
  tags: stageTags
  properties: {
    sku: {
      name: 'PerGB2018'
    }
    retentionInDays: logRetentionDays
    features: {
      disableLocalAuth: true
      enableLogAccessUsingOnlyResourcePermissions: false
    }
    // Azure resource diagnostic settings are not subject to AMPLS ingestion restrictions.
    publicNetworkAccessForIngestion: 'Disabled'
    publicNetworkAccessForQuery: endpointAccess
  }
}

resource environment 'Microsoft.App/managedEnvironments@2025-07-01' = {
  name: environmentName
  location: location
  tags: stageTags
  properties: {
    publicNetworkAccess: 'Disabled'
    workloadProfiles: [
      {
        name: 'Consumption'
        workloadProfileType: 'Consumption'
      }
    ]
    appLogsConfiguration: {
      destination: 'azure-monitor'
    }
  }
}

resource environmentDiagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  scope: environment
  name: 'stage-a-log-analytics'
  properties: {
    workspaceId: workspace.id
    logAnalyticsDestinationType: 'Dedicated'
    logs: [
      { category: 'ContainerAppConsoleLogs', enabled: true }
      { category: 'ContainerAppSystemLogs', enabled: true }
    ]
  }
}

resource actionGroup 'Microsoft.Insights/actionGroups@2023-01-01' = {
  name: actionGroupName
  location: actionGroupLocation
  tags: stageTags
  properties: {
    groupShortName: actionGroupShortName
    enabled: true
    emailReceivers: [
      {
        name: 'Stage A operations'
        emailAddress: operationsEmail
        useCommonAlertSchema: true
      }
    ]
  }
}

resource budget 'Microsoft.Consumption/budgets@2024-08-01' = {
  name: budgetName
  properties: {
    category: 'Cost'
    amount: monthlyBudgetAmount
    timeGrain: 'Monthly'
    timePeriod: {
      startDate: budgetStartDate
      endDate: budgetEndDate
    }
    notifications: {
      actualSpend: {
        enabled: true
        operator: 'GreaterThanOrEqualTo'
        threshold: budgetThresholdPercent
        thresholdType: 'Actual'
        contactEmails: []
        contactGroups: [actionGroup.id]
      }
    }
  }
}

output registryLoginServer string = registry.properties.loginServer
output registryResourceId string = registry.id
output storageAccount string = storage.name
output releaseContainer string = input.name
output releaseContainerResourceId string = input.id
output reviewContainer string = output.name
output reviewContainerResourceId string = output.id
output runtimeIdentityResourceId string = identity.id
output environmentResourceId string = environment.id
output workspaceResourceId string = workspace.id
output actionGroupResourceId string = actionGroup.id
