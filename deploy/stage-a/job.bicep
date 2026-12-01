targetScope = 'resourceGroup'

// Deploy only after the approved foundation exists, the protected image is published,
// and the corresponding release manifest has been created and versioned in Blob.
param registryName string
param storageAccountName string
param inputContainerName string
param outputContainerName string
param identityName string
param environmentName string
param jobName string
@description('Approved Azure region matching the foundation Container Apps environment.')
@minLength(1)
param location string
param tags object

@description('Protected release repository path in the dedicated Stage A ACR, without a registry, tag or digest.')
@minLength(1)
@maxLength(255)
param imageRepository string
@description('Protected Stage A image manifest digest, including sha256:.')
@minLength(71)
@maxLength(71)
param imageDigest string
@description('SHA-256 of the exact versioned release manifest bytes, in bare lowercase hex.')
@minLength(64)
@maxLength(64)
param releaseSha256 string
@description('Opaque Azure Blob version ID returned when publishing the release manifest.')
@minLength(1)
@maxLength(64)
param releaseVersion string
@description('Approved finite execution timeout for the synthetic runner, in seconds.')
@minValue(1)
param replicaTimeoutSeconds int

func charactersIn(value string, alphabet string) bool => empty(filter(range(0, length(value)), i => !contains(alphabet, substring(value, i, 1))))

var validRepository = charactersIn(imageRepository, 'abcdefghijklmnopqrstuvwxyz0123456789._-/') && !startsWith(imageRepository, '/') && !endsWith(imageRepository, '/') && !contains(imageRepository, '//')
var validImageDigest = substring(imageDigest, 0, 7) == 'sha256:' && charactersIn(substring(imageDigest, 7, 64), '0123456789abcdef')
var pinnedImage = validRepository && validImageDigest
  ? '${registry.properties.loginServer}/${imageRepository}@${imageDigest}'
  : fail('Provide an ACR repository path and a sha256: digest with 64 lowercase hexadecimal characters.')
var manifestSha = charactersIn(releaseSha256, '0123456789abcdef')
  ? releaseSha256
  : fail('Provide the 64 lowercase hexadecimal characters of the release manifest SHA-256.')
var manifestVersion = charactersIn(releaseVersion, '0123456789T:.Z-')
  ? releaseVersion
  : fail('Provide the Azure Blob version ID of the release manifest.')
var distinctOutputName = toLower(outputContainerName) != toLower(inputContainerName)
  ? outputContainerName
  : fail('Stage A input and output containers must differ.')

resource registry 'Microsoft.ContainerRegistry/registries@2025-11-01' existing = {
  name: registryName
}

resource environment 'Microsoft.App/managedEnvironments@2025-07-01' existing = {
  name: environmentName
}

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: identityName
}

// This pins the default template, not an arbitrary Start request: Azure allows
// callers with jobs/start/action to replace images, commands, and environment variables.
resource job 'Microsoft.App/jobs@2025-07-01' = {
  name: jobName
  location: location
  tags: union(tags, { environment: 'nonproduction', stage: 'A' })
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${identity.id}': {}
    }
  }
  properties: {
    environmentId: environment.id
    workloadProfileName: 'Consumption'
    configuration: {
      triggerType: 'Manual'
      replicaTimeout: replicaTimeoutSeconds
      replicaRetryLimit: 0
      manualTriggerConfig: {
        parallelism: 1
        replicaCompletionCount: 1
      }
      registries: [
        {
          server: registry.properties.loginServer
          identity: identity.id
        }
      ]
    }
    template: {
      containers: [
        {
          name: 'consultation-evidence'
          image: pinnedImage
          args: ['azure']
          env: [
            { name: 'AOTS_STAGE_A_STORAGE_ACCOUNT', value: storageAccountName }
            { name: 'AOTS_STAGE_A_INPUT_CONTAINER', value: inputContainerName }
            { name: 'AOTS_STAGE_A_OUTPUT_CONTAINER', value: distinctOutputName }
            { name: 'AOTS_STAGE_A_RELEASE_SHA256', value: manifestSha }
            { name: 'AOTS_STAGE_A_RELEASE_VERSION', value: manifestVersion }
            { name: 'AOTS_STAGE_A_IDENTITY_CLIENT_ID', value: identity.properties.clientId }
          ]
          resources: {
            cpu: json('0.25')
            memory: '0.5Gi'
          }
        }
      ]
    }
  }
}

output jobResourceId string = job.id
output deployedImageReference string = pinnedImage
