import { useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { errorMessage } from '../../api/errors.js'
import { queryKeys } from '../../api/queryKeys.js'
import { createConnector, deleteConnector, saveToken } from '../../api/endpoints/connectors.js'
import { Button } from '../../components/ui/Button.jsx'
import { Checkbox } from '../../components/ui/Checkbox.jsx'
import { Dialog } from '../../components/ui/Dialog.jsx'
import { InlineError } from '../../components/ui/InlineError.jsx'
import { Input } from '../../components/ui/Input.jsx'
import { Select } from '../../components/ui/Select.jsx'
import { useTenant } from '../../tenant/useTenant.js'
import { providerInfo } from './providers.js'

/** One form in a dialog. Mount it to open it, so each time starts empty. */
function FormDialog({ title, action, busy, danger, disabled, mutationFn, onClose, onDone, children }) {
  const queryClient = useQueryClient()
  const { tenantId } = useTenant()
  const mutation = useMutation({
    mutationFn,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.connectors(tenantId) })
      onClose()
      onDone?.()
    },
  })
  return (
    <Dialog open onClose={onClose} title={title}>
      <form
        onSubmit={(event) => {
          event.preventDefault()
          mutation.mutate()
        }}
        className="space-y-4"
      >
        {mutation.isError && <InlineError>{errorMessage(mutation.error)}</InlineError>}
        {children}
        <div className="flex justify-end gap-3">
          <Button variant="secondary" onClick={onClose} disabled={mutation.isPending}>
            Cancel
          </Button>
          <Button
            type="submit"
            variant={danger ? 'danger' : 'primary'}
            disabled={disabled}
            isLoading={mutation.isPending}
            loadingText={busy}
          >
            {action}
          </Button>
        </div>
      </form>
    </Dialog>
  )
}

export function AddSourceDialog({ provider, onClose }) {
  const { tenantId } = useTenant()
  const info = providerInfo(provider)
  const [name, setName] = useState('')
  const [target, setTarget] = useState(info.options?.[0] ?? '')
  return (
    <FormDialog
      title={`Read from ${info.label}`}
      action="Start reading"
      busy="Starting…"
      disabled={!name.trim() || !target.trim()}
      mutationFn={() => {
        const cleaned = target.trim()
        return createConnector(tenantId, {
          provider,
          name: name.trim(),
          target: info.parse ? info.parse(cleaned) : cleaned,
        })
      }}
      onClose={onClose}
    >
      {info.options ? (
        <Select
          label={info.targetLabel}
          value={target}
          onChange={(event) => setTarget(event.target.value)}
        >
          {info.options.map((option) => (
            <option key={option}>{option}</option>
          ))}
        </Select>
      ) : (
        <Input
          label={info.targetLabel}
          hint={info.hint}
          value={target}
          onChange={(event) => setTarget(event.target.value)}
          required
        />
      )}
      <Input
        label="Name"
        hint="How your company calls it, for example Support tickets."
        value={name}
        onChange={(event) => setName(event.target.value)}
        required
      />
      <p className="text-[13px] leading-relaxed text-fg-subtle">
        Everyone in your company will be able to find what this connector brings in.
      </p>
    </FormDialog>
  )
}

export function TokenDialog({ provider, replace, onClose, onDone }) {
  const { tenantId } = useTenant()
  const info = providerInfo(provider)
  const [token, setToken] = useState('')
  return (
    <FormDialog
      title={`Connect ${info.label} with a token`}
      action="Save token"
      busy="Saving…"
      disabled={!token.trim()}
      mutationFn={() => saveToken(tenantId, provider, token.trim(), replace)}
      onClose={onClose}
      onDone={onDone}
    >
      <Input
        label="Token"
        type="password"
        autoComplete="off"
        hint={info.tokenHint}
        value={token}
        onChange={(event) => setToken(event.target.value)}
        required
      />
      <p className="text-[13px] leading-relaxed text-fg-muted">
        ARC stores it encrypted and never shows it again.
      </p>
    </FormDialog>
  )
}

export function DeleteDialog({ connector, onClose }) {
  const { tenantId } = useTenant()
  const [withDocuments, setWithDocuments] = useState(true)
  return (
    <FormDialog
      title={`Delete ${connector.name}`}
      action="Delete"
      busy="Deleting…"
      danger
      mutationFn={() => deleteConnector(tenantId, connector.id, !withDocuments)}
      onClose={onClose}
    >
      <p className="text-[14px] leading-relaxed text-fg-subtle">
        ARC stops reading {providerInfo(connector.provider).label} · {connector.target}. Nothing
        changes at the provider.
      </p>
      <Checkbox
        label="Also delete the documents it brought in"
        hint="Skills that quote them will ask for a review. Without this, the documents stay as they are now."
        checked={withDocuments}
        onChange={(event) => setWithDocuments(event.target.checked)}
      />
    </FormDialog>
  )
}
