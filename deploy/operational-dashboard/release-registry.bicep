targetScope = 'resourceGroup'

@description('New dedicated private registry for operational dashboard images.')
param registryName string
@description('New identity used only by the protected operational image release.')
param releaseIdentityName string
param location string
param tags object

var workloadTags = union(tags, { workload: 'operational-dashboard' })
var subject = 'repository_owner_id:15692:repository_id:1260292823:workflow_ref:ewheeler/aots/.github/workflows/operational-dashboard-release.yml@refs/heads/main:environment:operational-dashboard-release:event_name:workflow_dispatch'

resource registry 'Microsoft.ContainerRegistry/registries@2025-11-01' = {
  name: registryName
  location: location
  tags: workloadTags
  sku: {
    name: 'Basic'
  }
  properties: {
    adminUserEnabled: false
    anonymousPullEnabled: false
    publicNetworkAccess: 'Enabled'
    roleAssignmentMode: 'LegacyRegistryPermissions'
    policies: {
      azureADAuthenticationAsArmPolicy: {
        status: 'enabled'
      }
    }
  }
}

resource releaseIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: releaseIdentityName
  location: location
  tags: workloadTags
}

resource federation 'Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials@2024-11-30' = {
  parent: releaseIdentity
  name: 'github-operational-dashboard-release'
  properties: {
    issuer: 'https://token.actions.githubusercontent.com'
    audiences: ['api://AzureADTokenExchange']
    subject: subject
  }
}

resource push 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(registry.id, releaseIdentity.id, 'AcrPush')
  scope: registry
  properties: {
    principalId: releaseIdentity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '8311e382-0749-4cb8-b61a-304f252e45ec')
  }
}

output registryLoginServer string = registry.properties.loginServer
output releaseIdentityClientId string = releaseIdentity.properties.clientId
output releaseIdentityPrincipalId string = releaseIdentity.properties.principalId
