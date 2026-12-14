targetScope = 'resourceGroup'

@description('New dashboard name; do not use the name of the existing operational app.')
param appName string
@description('New, dedicated dashboard managed identity name.')
param identityName string
param location string
param tags object
@description('Output appServicePlanId from the dashboard foundation.')
param appServicePlanId string
@description('Output integrationSubnetId from the dashboard foundation.')
param integrationSubnetId string
@description('Existing registry in this resource group containing both approved images.')
param registryName string
@description('Approved gateway image, pinned by sha256 digest.')
param gatewayImage string
@description('Approved operational dashboard image, pinned by sha256 digest.')
param dashboardImage string
@description('Versioned Key Vault secret URI for the gateway htpasswd record.')
param htpasswdSecretUri string
@description('Versioned Key Vault secret URI for the dedicated read-only Snowflake credential.')
param snowflakeCredentialSecretUri string
@description('Versioned Key Vault secret URI for the container-scoped read-only Blob SAS.')
param blobSasSecretUri string
param snowflakeAccount string
param snowflakeUser string
param snowflakeWarehouse string
param blobAccountUrl string
param blobContainerName string
@description('Enable only after the release, secret access, and network checks have passed.')
param publicAccessEnabled bool = false

var gatewayParts = split(gatewayImage, '@sha256:')
var dashboardParts = split(dashboardImage, '@sha256:')
var checkedGatewayImage = length(gatewayParts) == 2 && length(last(gatewayParts)) == 64
  ? gatewayImage
  : fail('The gateway image must be pinned by sha256 digest.')
var checkedDashboardImage = length(dashboardParts) == 2 && length(last(dashboardParts)) == 64
  ? dashboardImage
  : fail('The dashboard image must be pinned by sha256 digest.')
var workloadTags = union(tags, { workload: 'operational-dashboard' })

resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = {
  name: registryName
}
resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: identityName
  location: location
  tags: workloadTags
}
resource registryPull 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(registry.id, identity.id, 'AcrPull')
  scope: registry
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '7f951dda-4ed3-4680-a7ca-43fe172d538d')
  }
}
resource app 'Microsoft.Web/sites@2025-03-01' = {
  name: appName
  location: location
  kind: 'app,linux,container'
  tags: workloadTags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${identity.id}': {}
    }
  }
  properties: {
    serverFarmId: appServicePlanId
    virtualNetworkSubnetId: integrationSubnetId
    outboundVnetRouting: {
      allTraffic: true
    }
    keyVaultReferenceIdentity: identity.id
    httpsOnly: true
    publicNetworkAccess: publicAccessEnabled ? 'Enabled' : 'Disabled'
    siteConfig: {
      linuxFxVersion: 'sitecontainers'
      alwaysOn: true
      minTlsVersion: '1.2'
      ftpsState: 'Disabled'
      healthCheckPath: '/health'
      appSettings: [
        { name: 'AOTS_DASHBOARD_HTPASSWD', value: '@Microsoft.KeyVault(SecretUri=${htpasswdSecretUri})' }
        { name: 'SNOWFLAKE_PASSWORD', value: '@Microsoft.KeyVault(SecretUri=${snowflakeCredentialSecretUri})' }
        { name: 'ADLS_SAS_TOKEN', value: '@Microsoft.KeyVault(SecretUri=${blobSasSecretUri})' }
        { name: 'SNOWFLAKE_ACCOUNT', value: snowflakeAccount }
        { name: 'SNOWFLAKE_USER', value: snowflakeUser }
        { name: 'SNOWFLAKE_WAREHOUSE', value: snowflakeWarehouse }
        { name: 'SNOWFLAKE_DATABASE', value: 'AOTS' }
        { name: 'SNOWFLAKE_SCHEMA', value: 'TC_ECMWF' }
        { name: 'SNOWFLAKE_STAGE_NAME', value: 'AOTS_ANALYSIS' }
        { name: 'ADLS_ACCOUNT_URL', value: blobAccountUrl }
        { name: 'ADLS_CONTAINER_NAME', value: blobContainerName }
        { name: 'IMPACT_DATA_STORE', value: 'SNOWFLAKE' }
        { name: 'SPCS_RUN', value: 'false' }
        { name: 'VIEWS_DIR', value: 'aos_views' }
        { name: 'ROOT_DATA_DIR', value: 'geodb' }
        { name: 'PORT', value: '8000' }
      ]
    }
  }
}
resource gateway 'Microsoft.Web/sites/sitecontainers@2025-03-01' = {
  parent: app
  name: 'gateway'
  properties: {
    image: checkedGatewayImage
    isMain: true
    targetPort: '8080'
    authType: 'UserAssigned'
    userManagedIdentityClientId: identity.properties.clientId
    inheritAppSettingsAndConnectionStrings: false
    environmentVariables: [
      { name: 'AOTS_DASHBOARD_HTPASSWD', value: 'AOTS_DASHBOARD_HTPASSWD' }
    ]
  }
}
resource dashboard 'Microsoft.Web/sites/sitecontainers@2025-03-01' = {
  parent: app
  name: 'dashboard'
  properties: {
    image: checkedDashboardImage
    isMain: false
    targetPort: '8000'
    authType: 'UserAssigned'
    userManagedIdentityClientId: identity.properties.clientId
    inheritAppSettingsAndConnectionStrings: false
    environmentVariables: [
      for setting in [
        'SNOWFLAKE_PASSWORD'
        'ADLS_SAS_TOKEN'
        'SNOWFLAKE_ACCOUNT'
        'SNOWFLAKE_USER'
        'SNOWFLAKE_WAREHOUSE'
        'SNOWFLAKE_DATABASE'
        'SNOWFLAKE_SCHEMA'
        'SNOWFLAKE_STAGE_NAME'
        'ADLS_ACCOUNT_URL'
        'ADLS_CONTAINER_NAME'
        'IMPACT_DATA_STORE'
        'SPCS_RUN'
        'VIEWS_DIR'
        'ROOT_DATA_DIR'
        'PORT'
      ]: { name: setting, value: setting }
    ]
  }
}

output appId string = app.id
output identityPrincipalId string = identity.properties.principalId
output identityResourceId string = identity.id
