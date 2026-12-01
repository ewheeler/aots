targetScope = 'resourceGroup'

// Deploy once the job exists, before an approved reviewer starts it. Release updates
// do not have to redeploy alerts or change diagnostic settings.
param jobName string
param environmentName string
param workspaceName string
param actionGroupName string
@description('Approved Log Analytics location for the scheduled query rule.')
param location string
param tags object
@description('Approved time, in minutes, for the job and both telemetry exports to arrive before alerting.')
@minValue(1)
@maxValue(90)
param telemetryGraceMinutes int

var stageTags = union(tags, { environment: 'nonproduction', stage: 'A' })

resource job 'Microsoft.App/jobs@2025-07-01' existing = {
  name: jobName
}

resource environment 'Microsoft.App/managedEnvironments@2025-07-01' existing = {
  name: environmentName
}

resource workspace 'Microsoft.OperationalInsights/workspaces@2025-02-01' existing = {
  name: workspaceName
}

resource actionGroup 'Microsoft.Insights/actionGroups@2023-01-01' existing = {
  name: actionGroupName
}

resource executionMetrics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  scope: job
  name: 'stage-a-execution-metrics'
  properties: {
    workspaceId: workspace.id
    metrics: [
      { category: 'AllMetrics', enabled: true }
    ]
  }
}

// Independent of the workspace and runner output; catches image pull and early startup failures.
resource executionFailed 'Microsoft.Insights/metricAlerts@2018-03-01' = {
  name: '${jobName}-execution-failed'
  location: 'global' // Required by the metric-alert resource provider, not a workload location.
  tags: stageTags
  properties: {
    description: 'Stage A job failed. Review the execution status and bounded runner and platform logs before retrying.'
    enabled: true
    autoMitigate: true
    evaluationFrequency: 'PT5M'
    windowSize: 'PT15M'
    severity: 2
    scopes: [job.id]
    actions: [{ actionGroupId: actionGroup.id }]
    criteria: {
      'odata.type': 'Microsoft.Azure.Monitor.SingleResourceMultipleMetricCriteria'
      allOf: [
        {
          name: 'FailedExecutions'
          criterionType: 'StaticThresholdCriterion'
          metricName: 'Executions'
          metricNamespace: 'Microsoft.App/jobs'
          timeAggregation: 'Total'
          operator: 'GreaterThan'
          threshold: 0
          dimensions: [
            { name: 'state', operator: 'Include', values: ['Failed'] }
          ]
        }
      ]
    }
  }
}

// An idle manual job should not page. Exported metrics lose the execution name,
// so reconcile ARM execution IDs out of band as well as testing this alert.
var telemetryQuery = replace(replace(replace('''
let grace = __GRACE__m;
let executions = toscalar(
  union isfuzzy=true AzureMetrics, (datatable(TimeGenerated: datetime, _ResourceId: string, MetricName: string, Total: real)[])
  | where _ResourceId =~ '__JOB_ID__' and MetricName == 'Executions' and Total > 0
  | where TimeGenerated < ago(grace)
  | count
);
union isfuzzy=true ContainerAppConsoleLogs, (datatable(TimeGenerated: datetime, _ResourceId: string, JobName: string, Log: string)[])
| where _ResourceId in~ ('__ENVIRONMENT_ID__', '__JOB_ID__')
    and (JobName =~ '__JOB_NAME__' or JobName startswith '__JOB_NAME__-')
| extend signal = parse_json(Log)
| where tostring(signal.schema_version) == 'stage-a-telemetry-v1'
    and tostring(signal.component) == 'consultation-evidence'
    and tostring(signal.event) == 'stage_a_run'
    and tostring(signal.environment) == 'azure-nonproduction'
| extend RunId = tostring(signal.run_id), Outcome = tostring(signal.outcome)
| where isnotempty(RunId)
| summarize StartedAt = minif(TimeGenerated, Outcome == 'started'),
    Terminal = countif(Outcome in ('success', 'failed')) by RunId
| summarize TerminalEvents = sum(Terminal), StalledRuns = countif(StartedAt < ago(grace) and Terminal == 0)
| where StalledRuns > 0 or (executions > 0 and TerminalEvents == 0)
''', '__JOB_ID__', job.id), '__ENVIRONMENT_ID__', environment.id), '__JOB_NAME__', job.name)

resource telemetryGap 'Microsoft.Insights/scheduledQueryRules@2023-12-01' = {
  name: '${jobName}-telemetry-gap'
  location: location
  kind: 'LogAlert'
  tags: stageTags
  properties: {
    displayName: 'Stage A terminal telemetry absent after execution'
    description: 'Stage A started or emitted execution metrics without terminal console telemetry. Check execution status, diagnostic routing, and ingestion.'
    enabled: true
    autoMitigate: true
    evaluationFrequency: 'PT5M'
    windowSize: 'PT2H'
    severity: 2
    scopes: [workspace.id]
    skipQueryValidation: true // A new workspace does not create resource log tables before its first events.
    actions: {
      actionGroups: [actionGroup.id]
    }
    criteria: {
      allOf: [
        {
          query: replace(telemetryQuery, '__GRACE__', string(telemetryGraceMinutes))
          timeAggregation: 'Count'
          operator: 'GreaterThan'
          threshold: 0
        }
      ]
    }
  }
  dependsOn: [executionMetrics]
}

// Resource Health evaluates rule availability outside the Log Analytics query.
resource telemetryRuleHealth 'Microsoft.Insights/activityLogAlerts@2020-10-01' = {
  name: '${jobName}-telemetry-rule-health'
  location: 'global'
  tags: stageTags
  properties: {
    description: 'Azure reports that the Stage A telemetry-gap rule cannot evaluate reliably. Inspect rule health and reconcile active executions.'
    enabled: true
    scopes: [resourceGroup().id]
    actions: {
      actionGroups: [{ actionGroupId: actionGroup.id }]
    }
    condition: {
      allOf: [
        { field: 'category', equals: 'ResourceHealth' }
        { field: 'resourceId', equals: telemetryGap.id }
        {
          anyOf: [
            { field: 'properties.currentHealthStatus', equals: 'Unavailable' }
            { field: 'properties.currentHealthStatus', equals: 'Degraded' }
          ]
        }
      ]
    }
  }
}
