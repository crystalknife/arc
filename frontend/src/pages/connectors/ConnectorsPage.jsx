import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useSearchParams } from 'react-router-dom'
import { Plus, RefreshCw } from 'lucide-react'
import { errorMessage } from '../../api/errors.js'
import { queryKeys } from '../../api/queryKeys.js'
import {
  listConnectors,
  listProviders,
  setSchedule,
  startSignIn,
  syncConnector,
} from '../../api/endpoints/connectors.js'
import { useCapabilities } from '../../auth/capabilities.js'
import { Badge } from '../../components/ui/Badge.jsx'
import { Button } from '../../components/ui/Button.jsx'
import { Card } from '../../components/ui/Card.jsx'
import { ErrorState } from '../../components/ui/ErrorState.jsx'
import { InlineError } from '../../components/ui/InlineError.jsx'
import { LoadMore } from '../../components/ui/LoadMore.jsx'
import { Select } from '../../components/ui/Select.jsx'
import { Skeleton } from '../../components/ui/Skeleton.jsx'
import { formatDateTime } from '../../lib/format.js'
import { useDocumentTitle } from '../../lib/useDocumentTitle.js'
import { usePagedList } from '../../lib/usePagedList.js'
import { useTenant } from '../../tenant/useTenant.js'
import { AddSourceDialog, DeleteDialog, TokenDialog } from './ConnectorDialogs.jsx'
import { providerInfo, SCHEDULES, SIGN_IN_FAILED } from './providers.js'

const ACCESS = {
  none: { variant: 'neutral', text: 'Not connected' },
  connected: { variant: 'success', text: 'Connected' },
  reconnect: { variant: 'warning', text: 'Connect again' },
}

function ProviderCard({ provider, canConnect, canCreate, onSignIn, onToken, onAdd, isBusy }) {
  const { label } = providerInfo(provider.provider)
  const access = ACCESS[provider.read]
  const connected = provider.read === 'connected'
  // Without a credential store, access can only come from the server's own settings.
  const managed = provider.sign_in || provider.paste_token
  return (
    <Card as="li" className="flex flex-col gap-3 px-4 py-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-[15px] font-medium text-fg">{label}</h3>
        {managed && (
          <Badge variant={access.variant} size="sm" dot>
            {access.text}
          </Badge>
        )}
      </div>
      <div className="flex flex-wrap gap-2">
        {canCreate && (connected || !managed) && (
          <Button size="sm" onClick={onAdd} aria-label={`Add a source from ${label}`}>
            <Plus className="size-3.5" />
            Add a source
          </Button>
        )}
        {canConnect && provider.sign_in && (
          <Button
            size="sm"
            variant={connected ? 'ghost' : 'primary'}
            onClick={() => onSignIn('read')}
            disabled={isBusy}
            aria-label={provider.read === 'none' ? `Connect ${label}` : `Connect ${label} again`}
          >
            {provider.read === 'none' ? 'Connect' : 'Connect again'}
          </Button>
        )}
        {canConnect && provider.paste_token && (
          <Button
            size="sm"
            variant={connected ? 'ghost' : 'secondary'}
            onClick={onToken}
            aria-label={connected ? `Replace the ${label} token` : `Paste a ${label} token`}
          >
            {connected ? 'Replace token' : 'Paste a token'}
          </Button>
        )}
      </div>
      {canConnect && provider.sign_in_to_act && (
        <div className="flex flex-wrap items-center gap-2 border-t border-line pt-3 text-[12.5px] text-fg-muted">
          <span>
            {provider.act === 'connected'
              ? 'Approved actions are allowed.'
              : 'Reading only. Approved actions need their own permission.'}
          </span>
          <Button
            size="sm"
            variant="ghost"
            onClick={() => onSignIn('act')}
            disabled={isBusy}
            aria-label={`Allow actions in ${label}`}
          >
            {provider.act === 'none' ? 'Allow actions' : 'Allow again'}
          </Button>
        </div>
      )}
    </Card>
  )
}

function SyncState({ connector }) {
  const { sync } = connector
  if (sync.removing) return <p>Being removed</p>
  if (connector.status !== 'active') {
    return <p className="text-fg">Removing it did not finish. Delete it again.</p>
  }
  return (
    <>
      <p>
        {sync.running
          ? 'Sync running'
          : sync.last_success_at
            ? `Last synced ${formatDateTime(sync.last_success_at)}`
            : 'Never synced'}
        {!sync.running && sync.next_at && ` · Next sync ${formatDateTime(sync.next_at)}`}
      </p>
      {!sync.running && sync.last_error && (
        <p className="text-fg">Last sync failed: {sync.last_error}</p>
      )}
      {sync.stopped && !sync.running && (
        <p className="text-fg">It does not sync by itself until the provider is connected again.</p>
      )}
      {sync.failed_records > 0 && (
        <p>
          {sync.failed_records === 1
            ? '1 item could not be stored. ARC tries it again by itself.'
            : `${sync.failed_records} items could not be stored. ARC tries them again by itself.`}
        </p>
      )}
    </>
  )
}

/** What happened at the provider, from the address it sent the browser back to. */
function SignInResult({ params }) {
  const result = params.get('connect')
  if (!result) return null
  if (result !== 'done') {
    return (
      <InlineError className="mt-6">{SIGN_IN_FAILED[result] ?? SIGN_IN_FAILED.failed}</InlineError>
    )
  }
  const { label } = providerInfo(params.get('provider'))
  return (
    <p role="status" className="mt-6 text-[14px] text-success">
      {params.get('scope') === 'act'
        ? `ARC may now act in ${label}, after an approval.`
        : `${label} is connected. Now choose what ARC should read.`}
    </p>
  )
}

export function ConnectorsPage() {
  useDocumentTitle('Sources')
  const { tenantId } = useTenant()
  const queryClient = useQueryClient()
  const { can } = useCapabilities()
  const canCreate = can('connector:create')
  const canSync = can('connector:sync')
  const canConnect = can('connector:manage_credentials')
  const [params] = useSearchParams()
  // { type: 'add' | 'token' | 'delete', provider?, connector? }
  const [dialog, setDialog] = useState(null)
  const close = () => setDialog(null)

  const providers = useQuery({
    queryKey: queryKeys.connectorProviders(tenantId),
    queryFn: () => listProviders(tenantId),
    enabled: Boolean(tenantId),
  })
  const connectorList = usePagedList({
    queryKey: queryKeys.connectors(tenantId),
    queryFn: (page) => listConnectors(tenantId, page),
    enabled: Boolean(tenantId),
    // Syncs run in the background and by themselves, so keep looking.
    refetchInterval: (query) =>
      query.state.data?.pages.some((p) =>
        p.items.some((c) => c.sync.running || c.sync.removing),
      )
        ? 2000
        : 30_000,
  })
  const { data: connectors, total, isLoading, isError, error } = connectorList

  const refresh = () =>
    queryClient.invalidateQueries({ queryKey: queryKeys.connectors(tenantId) })
  const syncMutation = useMutation({
    mutationFn: (connectorId) => syncConnector(tenantId, connectorId),
    onSuccess: refresh,
  })
  const scheduleMutation = useMutation({
    mutationFn: ({ id, minutes }) => setSchedule(tenantId, id, minutes),
    onSuccess: refresh,
  })
  const signIn = useMutation({
    mutationFn: ({ provider, scope }) => startSignIn(tenantId, provider, scope),
    onSuccess: (address) => window.location.assign(address),
  })

  const connectAgain = (name) => {
    const provider = providers.data?.find((p) => p.provider === name)
    if (provider?.sign_in) signIn.mutate({ provider: name, scope: 'read' })
    else setDialog({ type: 'token', provider: name })
  }
  const canReconnect = (name) => {
    const provider = providers.data?.find((p) => p.provider === name)
    return canConnect && Boolean(provider?.sign_in || provider?.paste_token)
  }
  const actionError = syncMutation.error ?? scheduleMutation.error ?? signIn.error

  return (
    <div className="flex flex-col">
      <header>
        <h1 className="type-display-lg text-fg">Sources</h1>
        <p className="mt-2 text-[14px] text-fg-muted">
          {connectors?.length > 0
            ? `${total} ${total === 1 ? 'source' : 'sources'} ARC reads company knowledge from`
            : 'Connect a provider, name what to read, and ARC keeps it current.'}
        </p>
      </header>

      <SignInResult params={params} />
      {actionError && <InlineError className="mt-6">{errorMessage(actionError)}</InlineError>}

      {dialog?.type === 'add' && <AddSourceDialog provider={dialog.provider} onClose={close} />}
      {dialog?.type === 'token' && (
        <TokenDialog
          provider={dialog.provider}
          replace={providers.data?.find((p) => p.provider === dialog.provider)?.read !== 'none'}
          onClose={close}
        />
      )}
      {dialog?.type === 'delete' && <DeleteDialog connector={dialog.connector} onClose={close} />}

      {isLoading && (
        <div className="mt-8 flex flex-col gap-4 border-t border-line pt-6">
          <Skeleton className="h-6 w-56" />
          <Skeleton className="h-6 w-64" />
        </div>
      )}
      {isError && (
        <div className="mt-8">
          <ErrorState error={error} />
        </div>
      )}

      {!isLoading && !isError && connectors?.length === 0 && (
        <p className="type-prose mt-8 border-t border-line pt-6 text-fg-subtle">
          ARC does not read anything yet.
        </p>
      )}

      {!isLoading && !isError && connectors?.length > 0 && (
        <>
          <ul className="mt-8 border-t border-line">
            {connectors.map((connector) => (
              <li
                key={connector.id}
                className="flex flex-wrap items-center gap-x-8 gap-y-3 border-b border-line py-5"
              >
                <div className="min-w-0 flex-1 basis-72">
                  <h2 className="type-display text-[1.25rem] leading-snug break-words text-fg">
                    {connector.name}
                  </h2>
                  <p className="type-data mt-1 break-words text-fg-muted">
                    {providerInfo(connector.provider).label}
                    {connector.target && ` · ${connector.target}`}
                  </p>
                  <div className="mt-1 space-y-1 text-[12.5px] text-fg-muted">
                    <SyncState connector={connector} />
                  </div>
                </div>

                <div className="flex flex-wrap items-center gap-2">
                  {connector.status === 'active' && (
                    <>
                      {connector.sync.stopped && canReconnect(connector.provider) && (
                        <Button
                          size="sm"
                          onClick={() => connectAgain(connector.provider)}
                          disabled={signIn.isPending}
                        >
                          Connect again
                        </Button>
                      )}
                      {canCreate && (
                        <Select
                          aria-label={`How often ${connector.name} syncs`}
                          value={connector.sync.minutes}
                          onChange={(event) =>
                            scheduleMutation.mutate({
                              id: connector.id,
                              minutes: Number(event.target.value),
                            })
                          }
                          disabled={scheduleMutation.isPending}
                        >
                          {SCHEDULES.map(({ value, label }) => (
                            <option key={value} value={value}>
                              {label}
                            </option>
                          ))}
                        </Select>
                      )}
                      {canSync && (
                        <Button
                          variant="secondary"
                          size="sm"
                          onClick={() => syncMutation.mutate(connector.id)}
                          disabled={syncMutation.isPending || connector.sync.running}
                          isLoading={
                            connector.sync.running ||
                            (syncMutation.isPending && syncMutation.variables === connector.id)
                          }
                          loadingText="Syncing…"
                        >
                          <RefreshCw className="size-3.5" />
                          Sync now
                        </Button>
                      )}
                    </>
                  )}
                  {canCreate && !connector.sync.removing && (
                    <Button
                      variant="danger"
                      size="sm"
                      onClick={() => setDialog({ type: 'delete', connector })}
                      aria-label={`Delete ${connector.name}`}
                    >
                      Delete
                    </Button>
                  )}
                </div>
              </li>
            ))}
          </ul>
          <LoadMore list={connectorList} />
        </>
      )}

      <section className="mt-10" aria-labelledby="providers-title">
        <h2 id="providers-title" className="type-label text-fg-muted">
          Providers
        </h2>
        {providers.isPending && <Skeleton className="mt-4 h-24 w-full" />}
        {providers.isError && (
          <InlineError className="mt-4">{errorMessage(providers.error)}</InlineError>
        )}
        {providers.data && (
          <ul className="mt-4 grid gap-4 sm:grid-cols-2 xl:grid-cols-3">
            {providers.data.map((provider) => (
              <ProviderCard
                key={provider.provider}
                provider={provider}
                canConnect={canConnect}
                canCreate={canCreate}
                isBusy={signIn.isPending}
                onSignIn={(scope) => signIn.mutate({ provider: provider.provider, scope })}
                onToken={() => setDialog({ type: 'token', provider: provider.provider })}
                onAdd={() => setDialog({ type: 'add', provider: provider.provider })}
              />
            ))}
          </ul>
        )}
      </section>
    </div>
  )
}
