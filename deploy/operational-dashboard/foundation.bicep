targetScope = 'resourceGroup'

// Deploy incrementally with names reserved for this dashboard, not names of shared or legacy resources.
@description('Approved Azure region for the plan, network and future dashboard app.')
@minLength(1)
param location string
param planName string
param virtualNetworkName string
param integrationSubnetName string
param natGatewayName string
param publicIpName string
param tags object

@description('Approved, non-overlapping IPv4 CIDR for the dedicated dashboard virtual network.')
param virtualNetworkAddressPrefix string
@description('IPv4 CIDR inside the virtual network, /28 or larger. Reserve space for the planned maximum instance count, scaling and platform upgrades.')
param integrationSubnetAddressPrefix string

@description('Choose Microsoft.Storage for same-region accounts or Microsoft.Storage.Global for any region. This does not grant access on a Storage account.')
@allowed(['Microsoft.Storage', 'Microsoft.Storage.Global'])
param storageServiceEndpoint string

@allowed(['P1mv3', 'P2mv3', 'P3mv3', 'P4mv3', 'P5mv3'])
param planSku string = 'P2mv3'
@minValue(1)
@maxValue(30)
param planInstanceCount int = 1

var foundationTags = union(tags, { workload: 'operational-dashboard' })
var subnetCidr = parseCidr(integrationSubnetAddressPrefix)

resource appServicePlan 'Microsoft.Web/serverfarms@2024-11-01' = {
  name: planName
  location: location
  tags: foundationTags
  kind: 'linux'
  sku: {
    name: planSku
    tier: 'PremiumV3'
    capacity: planInstanceCount
  }
  properties: {
    reserved: true
  }
}

resource publicIp 'Microsoft.Network/publicIPAddresses@2025-01-01' = {
  name: publicIpName
  location: location
  tags: foundationTags
  sku: {
    name: 'Standard'
    tier: 'Regional'
  }
  properties: {
    publicIPAddressVersion: 'IPv4'
    publicIPAllocationMethod: 'Static'
  }
}

resource natGateway 'Microsoft.Network/natGateways@2025-01-01' = {
  name: natGatewayName
  location: location
  tags: foundationTags
  sku: {
    name: 'Standard'
  }
  properties: {
    publicIpAddresses: [
      {
        id: publicIp.id
      }
    ]
  }
}

resource virtualNetwork 'Microsoft.Network/virtualNetworks@2025-01-01' = {
  name: virtualNetworkName
  location: location
  tags: foundationTags
  properties: {
    addressSpace: {
      addressPrefixes: [virtualNetworkAddressPrefix]
    }
  }
}

// Subnets don't support tags. Manage this one as a child to keep the parent PUT independent.
resource integrationSubnet 'Microsoft.Network/virtualNetworks/subnets@2025-01-01' = {
  parent: virtualNetwork
  name: integrationSubnetName
  properties: {
    addressPrefix: !contains(subnetCidr.network, ':') && subnetCidr.cidr <= 28
      ? integrationSubnetAddressPrefix
      : fail('App Service integration requires an IPv4 subnet of /28 or larger.')
    delegations: [
      {
        name: 'app-service'
        properties: {
          serviceName: 'Microsoft.Web/serverFarms'
        }
      }
    ]
    natGateway: {
      id: natGateway.id
    }
    // Azure Storage uses this endpoint (or Private Link), never the NAT public IP.
    serviceEndpoints: [
      {
        service: storageServiceEndpoint
      }
    ]
  }
}

@description('Set the dashboard app serverFarmId to this dedicated Linux plan.')
output appServicePlanId string = appServicePlan.id
@description('Set the dashboard app virtualNetworkSubnetId to this subnet and outboundVnetRouting.allTraffic to true.')
output integrationSubnetId string = integrationSubnet.id
@description('Static public IPv4 used for internet egress after the app joins the subnet and enables all-traffic routing.')
output outboundPublicIpAddress string = publicIp.properties.ipAddress
