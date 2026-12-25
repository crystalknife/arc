import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, waitFor, within } from '@testing-library/react'
import { userEvent } from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'

const api = vi.hoisted(() => ({
  listConnectors: vi.fn(),
  listProviders: vi.fn(),
  syncConnector: vi.fn(),
  createConnector: vi.fn(),
  deleteConnector: vi.fn(),
  saveToken: vi.fn(),
  setSchedule: vi.fn(),
  startSignIn: vi.fn(),
}))

vi.mock('../../api/endpoints/connectors.js', () => api)
vi.mock('../../tenant/useTenant.js', () => ({ useTenant: () => ({ tenantId: 't-1' }) }))
vi.mock('../../auth/capabilities.js', () => ({ useCapabilities: () => ({ can: () => true }) }))

import { ConnectorsPage } from './ConnectorsPage.jsx'

const idle = {
  running: false,
  last_success_at: null,
  last_error: null,
  minutes: 60,
  next_at: null,
  stopped: false,
  failed_records: 0,
  removing: false,
}
const page = (sync, ...more) => ({
  items: [
    {
      id: 'c-1',
      name: 'Main repo',
      provider: 'github',
      target: 'acme/web',
      status: 'active',
      sync: { ...idle, ...sync },
    },
    ...more,
  ],
  total: 1,
  page: 1,
  page_size: 20,
})
const provider = (name, more) => ({
  provider: name,
  sign_in: false,
  sign_in_to_act: false,
  paste_token: true,
  read: 'none',
  act: 'none',
  ...more,
})

function open(search = '') {
  render(
    <MemoryRouter initialEntries={[`/${search}`]}>
      <QueryClientProvider client={new QueryClient()}>
        <ConnectorsPage />
      </QueryClientProvider>
    </MemoryRouter>,
  )
  return userEvent.setup()
}

beforeEach(() => {
  Object.values(api).forEach((mock) => mock.mockReset().mockResolvedValue(undefined))
  api.listConnectors.mockResolvedValue(page({}))
  api.listProviders.mockResolvedValue([provider('github')])
})

describe('ConnectorsPage', () => {
  it('shows the last failure, then that a new sync is running', async () => {
    api.listConnectors
      .mockResolvedValueOnce(page({ last_error: 'The provider could not be reached.' }))
      .mockResolvedValue(page({ running: true }))
    const user = open()

    expect(await screen.findByText(/The provider could not be reached/)).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /sync now/i }))

    expect(await screen.findByText('Sync running')).toBeInTheDocument()
    expect(api.syncConnector).toHaveBeenCalledWith('t-1', 'c-1')
  })

  it('offers to connect again when the access ended', async () => {
    api.listConnectors.mockResolvedValue(page({ stopped: true, last_error: 'Connect again.' }))
    api.listProviders.mockResolvedValue([provider('github', { read: 'reconnect' })])
    const user = open()
    await user.click(await screen.findByRole('button', { name: 'Connect again' }))
    await user.type(screen.getByLabelText(/^Token/), ' new-token ')
    await user.click(screen.getByRole('button', { name: 'Save token' }))
    expect(api.saveToken).toHaveBeenCalledWith('t-1', 'github', 'new-token', true)
  })

  it('signs in at the provider when ARC can', async () => {
    api.listProviders.mockResolvedValue([
      provider('salesforce', { sign_in: true, sign_in_to_act: true, paste_token: false }),
    ])
    api.startSignIn.mockRejectedValue(new Error('stop before leaving the page'))
    const user = open()
    await user.click(await screen.findByRole('button', { name: 'Connect Salesforce' }))
    expect(api.startSignIn).toHaveBeenCalledWith('t-1', 'salesforce', 'read')
    await user.click(screen.getByRole('button', { name: 'Allow actions in Salesforce' }))
    expect(api.startSignIn).toHaveBeenLastCalledWith('t-1', 'salesforce', 'act')
    expect(screen.queryByRole('button', { name: /paste/i })).not.toBeInTheDocument()
  })

  it('says who can find the content, and takes the id out of a Drive address', async () => {
    api.listProviders.mockResolvedValue([provider('google_drive', { read: 'connected' })])
    const user = open('?connect=done&provider=google_drive&scope=read')
    expect(await screen.findByRole('status')).toHaveTextContent('Google Drive is connected')
    await user.click(await screen.findByRole('button', { name: /add a source/i }))
    expect(
      screen.getByText(
        'Everyone in your company will be able to find what this connector brings in.',
      ),
    ).toBeInTheDocument()
    await user.type(
      screen.getByLabelText(/^Folder/),
      'https://drive.google.com/drive/folders/1AbC_d-9xyz?usp=sharing',
    )
    await user.type(screen.getByLabelText(/^Name/), 'Contracts')
    await user.click(screen.getByRole('button', { name: 'Start reading' }))
    expect(api.createConnector).toHaveBeenCalledWith('t-1', {
      provider: 'google_drive',
      name: 'Contracts',
      target: '1AbC_d-9xyz',
    })
  })

  it('explains a failed sign-in in its own words', async () => {
    open('?connect=other_session')
    expect(await screen.findByRole('alert')).toHaveTextContent('started in another session')
  })

  it('deletes the documents too unless the box is cleared', async () => {
    const user = open()
    for (const keep of [false, true]) {
      await user.click(await screen.findByRole('button', { name: 'Delete Main repo' }))
      const dialog = within(screen.getByRole('dialog'))
      const box = dialog.getByRole('checkbox')
      expect(box).toBeChecked()
      if (keep) await user.click(box)
      await user.click(dialog.getByRole('button', { name: 'Delete' }))
      expect(api.deleteConnector).toHaveBeenLastCalledWith('t-1', 'c-1', keep)
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    }
  })

  it('changes the schedule', async () => {
    const user = open()
    await user.selectOptions(await screen.findByLabelText('How often Main repo syncs'), '1440')
    expect(api.setSchedule).toHaveBeenCalledWith('t-1', 'c-1', 1440)
  })
})
