import client from '../client.js'
import { getPage } from '../pages.js'

export function listConnectors(tenantId, page) {
  return getPage(`/tenants/${tenantId}/connectors`, page)
}

export async function createConnector(tenantId, { provider, name, target }) {
  const response = await client.post(`/tenants/${tenantId}/connectors`, {
    provider,
    name,
    target,
  })
  return response.data
}

export async function syncConnector(tenantId, connectorId) {
  const response = await client.post(`/tenants/${tenantId}/connectors/${connectorId}/sync`)
  return response.data
}

export async function listProviders(tenantId) {
  const response = await client.get(`/tenants/${tenantId}/connectors/providers`)
  return response.data.items
}

/** Returns the address at the provider where the person allows ARC in. */
export async function startSignIn(tenantId, provider, scope = 'read') {
  const response = await client.post(
    `/tenants/${tenantId}/connectors/oauth/${provider}/start`,
    null,
    { params: { scope } },
  )
  return response.data.authorize_url
}

/** `replace` when a token or a sign-in is stored for this provider already. */
export async function saveToken(tenantId, provider, credential, replace) {
  await client.request({
    method: replace ? 'put' : 'post',
    url: `/tenants/${tenantId}/connectors/credentials/${provider}`,
    data: { credential },
  })
}

export async function setSchedule(tenantId, connectorId, minutes) {
  await client.patch(`/tenants/${tenantId}/connectors/${connectorId}`, { sync_minutes: minutes })
}

export async function deleteConnector(tenantId, connectorId, keepDocuments) {
  await client.delete(`/tenants/${tenantId}/connectors/${connectorId}`, {
    params: { keep_documents: keepDocuments },
  })
}
