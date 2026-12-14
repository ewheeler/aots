targetScope = 'resourceGroup'

@description('Dedicated public-ingress environment for the synthetic dashboard only.')
param environmentName string
@description('Approved Azure region.')
param location string
param tags object

resource environment 'Microsoft.App/managedEnvironments@2025-07-01' = {
  name: environmentName
  location: location
  tags: union(tags, { environment: 'nonproduction', component: 'synthetic-dashboard' })
  properties: {
    publicNetworkAccess: 'Enabled'
    workloadProfiles: [
      {
        name: 'Consumption'
        workloadProfileType: 'Consumption'
      }
    ]
    appLogsConfiguration: {
      destination: null
    }
  }
}

output environmentResourceId string = environment.id
