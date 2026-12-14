targetScope = 'resourceGroup'

@description('Dedicated operational dashboard Key Vault name.')
param vaultName string
@description('Dedicated operational dashboard managed identity name.')
param identityName string
param location string
param tags object
@description('Object ID of the person authorized to manage dashboard secrets.')
param secretAdministratorObjectId string
@description('Verified dashboard NAT public IPv4 address, without a prefix length.')
param outboundPublicIpAddress string

var workloadTags = union(tags, { workload: 'operational-dashboard' })

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: identityName
  location: location
  tags: workloadTags
}

resource vault 'Microsoft.KeyVault/vaults@2023-07-01' = {
  name: vaultName
  location: location
  tags: workloadTags
  properties: {
    tenantId: tenant().tenantId
    sku: {
      family: 'A'
      name: 'standard'
    }
    accessPolicies: []
    enableRbacAuthorization: true
    enableSoftDelete: true
    softDeleteRetentionInDays: 90
    enabledForDeployment: false
    enabledForDiskEncryption: false
    enabledForTemplateDeployment: false
    publicNetworkAccess: 'Enabled'
    networkAcls: {
      bypass: 'None'
      defaultAction: 'Deny'
      ipRules: [
        { value: '${outboundPublicIpAddress}/32' }
      ]
      virtualNetworkRules: []
    }
  }
}

resource secretReader 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(vault.id, identity.id, 'Key Vault Secrets User')
  scope: vault
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '4633458b-17de-408a-b874-0445c86b69e6')
  }
}

resource secretAdministrator 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(vault.id, secretAdministratorObjectId, 'Key Vault Secrets Officer')
  scope: vault
  properties: {
    principalId: secretAdministratorObjectId
    principalType: 'User'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'b86a8fe4-44ce-4948-aee5-eccb2c155cd7')
  }
}

output vaultUri string = vault.properties.vaultUri
output identityResourceId string = identity.id
output identityPrincipalId string = identity.properties.principalId
