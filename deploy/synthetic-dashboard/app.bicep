targetScope = 'resourceGroup'

@description('Existing Container Apps environment in the approved nonproduction resource group.')
param environmentName string
@description('Dedicated dashboard registry in the approved nonproduction resource group.')
param registryName string
@description('Existing dashboard image-pull-only managed identity.')
param pullIdentityName string
@description('Synthetic dashboard Container App name.')
param appName string
@description('Approved Azure region matching the Container Apps environment.')
param location string
param tags object
@description('Protected dashboard image index digest, including sha256:.')
@minLength(71)
@maxLength(71)
param imageDigest string
@description('A bcrypt htpasswd record supplied securely, never an unhashed password.')
@secure()
param dashboardAuth string

func charactersIn(value string, alphabet string) bool => empty(filter(range(0, length(value)), i => !contains(alphabet, substring(value, i, 1))))

var pinnedImage = startsWith(imageDigest, 'sha256:') && charactersIn(substring(imageDigest, 7, 64), '0123456789abcdef')
  ? '${registry.properties.loginServer}/synthetic-dashboard@${imageDigest}'
  : fail('Provide a sha256: image digest with 64 lowercase hexadecimal characters.')

resource registry 'Microsoft.ContainerRegistry/registries@2025-11-01' existing = {
  name: registryName
}

resource environment 'Microsoft.App/managedEnvironments@2025-07-01' existing = {
  name: environmentName
}

resource pullIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: pullIdentityName
}

resource app 'Microsoft.App/containerApps@2025-07-01' = {
  name: appName
  location: location
  tags: union(tags, { environment: 'nonproduction', component: 'synthetic-dashboard' })
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${pullIdentity.id}': {}
    }
  }
  properties: {
    environmentId: environment.id
    workloadProfileName: 'Consumption'
    configuration: {
      activeRevisionsMode: 'Single'
      identitySettings: [
        {
          identity: pullIdentity.id
          lifecycle: 'None'
        }
      ]
      ingress: {
        external: true
        allowInsecure: false
        targetPort: 8000
        transport: 'http'
      }
      registries: [
        {
          server: registry.properties.loginServer
          identity: pullIdentity.id
        }
      ]
      secrets: [
        {
          name: 'dashboard-auth'
          value: dashboardAuth
        }
      ]
    }
    template: {
      containers: [
        {
          name: 'dashboard'
          image: pinnedImage
          resources: {
            cpu: json('0.5')
            memory: '1Gi'
          }
          volumeMounts: [
            {
              volumeName: 'dashboard-auth'
              mountPath: '/run/secrets/aots'
            }
          ]
          probes: [
            {
              type: 'Startup'
              httpGet: { path: '/health', port: 8000 }
              periodSeconds: 10
              timeoutSeconds: 3
              failureThreshold: 18
            }
            {
              type: 'Liveness'
              httpGet: { path: '/health', port: 8000 }
              periodSeconds: 30
              timeoutSeconds: 3
              failureThreshold: 3
            }
            {
              type: 'Readiness'
              httpGet: { path: '/health', port: 8000 }
              periodSeconds: 5
              timeoutSeconds: 3
              failureThreshold: 3
            }
          ]
        }
      ]
      scale: {
        minReplicas: 0
        maxReplicas: 1
      }
      volumes: [
        {
          name: 'dashboard-auth'
          storageType: 'Secret'
          secrets: [
            { secretRef: 'dashboard-auth', path: 'dashboard-auth' }
          ]
        }
      ]
    }
  }
}

output dashboardResourceId string = app.id
output dashboardHostname string = app.properties.configuration.ingress.fqdn
