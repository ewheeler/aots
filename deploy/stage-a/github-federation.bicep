targetScope = 'resourceGroup'

// Deploy in an independently owned release-identity resource group, not the Stage A
// workload resource group. This identity is not attached to the job or assigned roles here.
@description('Approved workload resource group name, which must differ from this release-identity group.')
@minLength(1)
param stageAResourceGroupName string
param identityName string
param federatedCredentialName string
@description('Approved Azure region for the release identity.')
@minLength(1)
param location string
param tags object

@description('Approved GitHub owner/repository slug, with the exact capitalization used by workflow_ref.')
@minLength(3)
param githubRepository string
@description('Immutable GitHub repository owner ID.')
@minValue(1)
param githubRepositoryOwnerId int
@description('Immutable GitHub repository ID.')
@minValue(1)
param githubRepositoryId int
@description('Exact, independently confirmed GitHub subject. No repository-, ref-, or environment-only subjects are accepted.')
@minLength(1)
@maxLength(600)
param approvedGitHubSubject string

// GitHub include_claim_keys (ordered): repository_owner_id, repository_id, workflow_ref, context, event_name.
// Check the observed subject and protected environment configuration independently before authorizing federation.
var expectedSubject = 'repository_owner_id:${githubRepositoryOwnerId}:repository_id:${githubRepositoryId}:workflow_ref:${githubRepository}/.github/workflows/stage-a-release.yml@refs/heads/main:environment:stage-a-release:event_name:workflow_dispatch'
var subject = approvedGitHubSubject == expectedSubject
  ? approvedGitHubSubject
  : fail('The approved subject must match the exact immutable repository, Stage A workflow, main ref, protected environment, and manual event.')
var releaseIdentityName = toLower(stageAResourceGroupName) != toLower(resourceGroup().name)
  ? identityName
  : fail('Deploy the release identity in its own approved resource group, not the Stage A workload resource group.')

resource releaseIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: releaseIdentityName
  location: location
  tags: union(tags, { environment: 'nonproduction', stage: 'A' })
}

resource federation 'Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials@2024-11-30' = {
  parent: releaseIdentity
  name: federatedCredentialName
  properties: {
    issuer: 'https://token.actions.githubusercontent.com'
    audiences: ['api://AzureADTokenExchange']
    subject: subject
  }
}

output releaseIdentityResourceId string = releaseIdentity.id
output releaseClientId string = releaseIdentity.properties.clientId
output releasePrincipalId string = releaseIdentity.properties.principalId
