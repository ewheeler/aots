targetScope = 'subscription'

@description('Approved dedicated nonproduction resource group name.')
@minLength(1)
param resourceGroupName string

@description('Approved Azure region for the resource group and Stage A foundation.')
@minLength(1)
param location string

@description('Approved ownership, operations, and cost tags. Stage A fixes the environment and stage tags.')
param tags object

resource stageA 'Microsoft.Resources/resourceGroups@2024-03-01' = {
  name: resourceGroupName
  location: location
  tags: union(tags, { environment: 'nonproduction', stage: 'A' })
}

output resourceGroupId string = stageA.id
