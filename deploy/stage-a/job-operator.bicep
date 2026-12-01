targetScope = 'resourceGroup'

// Separate from workload promotion: jobs/start/action supports execution template overrides.
// Only trusted approvers allowed to use the job's runtime identity may receive this grant.
param jobName string
@description('Object ID of the explicitly approved user, reviewer group or execution service principal, not a client ID.')
@minLength(36)
@maxLength(36)
param approvedOperatorPrincipalId string
param approvedOperatorPrincipalType 'User' | 'Group' | 'ServicePrincipal'

resource job 'Microsoft.App/jobs@2025-07-01' existing = {
  name: jobName
}

resource operator 'Microsoft.Authorization/roleDefinitions@2022-04-01' = {
  name: guid(resourceGroup().id, 'stage-a-job-operator')
  properties: {
    roleName: 'Stage A manual job operator ${uniqueString(resourceGroup().id)}'
    type: 'CustomRole'
    description: 'Read and manually start the Stage A job, including execution status; only for trusted operators.'
    assignableScopes: [resourceGroup().id]
    permissions: [
      {
        actions: [
          'Microsoft.App/jobs/read'
          'Microsoft.App/jobs/start/action'
          'Microsoft.App/jobs/executions/read'
          'Microsoft.App/jobs/execution/read'
        ]
        dataActions: []
      }
    ]
  }
}

resource jobOperator 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: job
  name: guid(job.id, approvedOperatorPrincipalId, operator.id)
  properties: {
    principalId: approvedOperatorPrincipalId
    principalType: approvedOperatorPrincipalType
    roleDefinitionId: operator.id
  }
}
