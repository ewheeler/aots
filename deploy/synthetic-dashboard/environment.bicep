targetScope = 'resourceGroup'

@description('Dedicated public-ingress environment for the synthetic dashboard only.')
param environmentName string
@description('Existing Log Analytics workspace in the approved nonproduction resource group.')
param workspaceName string
@description('Approved Azure region.')
param location string
param tags object

resource workspace 'Microsoft.OperationalInsights/workspaces@2025-02-01' existing = {
  name: workspaceName
}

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
      destination: 'azure-monitor'
    }
  }
}

resource diagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  scope: environment
  name: 'synthetic-dashboard-log-analytics'
  properties: {
    workspaceId: workspace.id
    logAnalyticsDestinationType: 'Dedicated'
    logs: [
      { category: 'ContainerAppConsoleLogs', enabled: true }
      { category: 'ContainerAppSystemLogs', enabled: true }
      { category: 'ContainerAppHTTPLogs', enabled: false }
    ]
  }
}

output environmentResourceId string = environment.id
