import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { MemberRosterRow } from '../../api/client'

vi.mock('../../api/client', () => ({
  api: {
    updateKirocrewAgent: vi.fn().mockResolvedValue({ ok: true }),
    members: vi.fn(),
  },
}))

import { api } from '../../api/client'
import { MEMBERS_ROSTER_QUERY_KEY } from '../../api/membersQuery'
import { ApiError } from '../../api/apiError'
import CrewDelegatesGroup from './CrewDelegatesGroup'

const update = api.updateKirocrewAgent as ReturnType<typeof vi.fn>
const members = api.members as ReturnType<typeof vi.fn>

const row = (name: string, extra: Partial<MemberRosterRow> = {}) =>
  ({ name, slug: name, dashboard_created: true, ...extra }) as unknown as MemberRosterRow

function renderGroup(delegates: string[] | undefined, roster: MemberRosterRow[]) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  // The Bots page has loaded the roster; the group only reads it.
  qc.setQueryData(MEMBERS_ROSTER_QUERY_KEY, roster)
  return render(
    <QueryClientProvider client={qc}>
      <CrewDelegatesGroup member={{ name: 'desk', delegates_to: delegates } as unknown as MemberRosterRow} name="Desk" />
    </QueryClientProvider>,
  )
}

beforeEach(() => {
  vi.clearAllMocks()
  update.mockReset()
  update.mockResolvedValue({ ok: true })
})

describe('the Bot profile Hands tasks to switches', () => {
  it('offers every other listed Bot, not itself or the reserved default member', async () => {
    renderGroup([], [row('desk'), row('spec', { display_name: 'Spec writer' }), row('default'), row('release')])
    await screen.findByTestId('crew-profile-delegate-spec')
    expect(screen.getByTestId('crew-profile-delegate-release')).toBeInTheDocument()
    expect(screen.queryByTestId('crew-profile-delegate-desk')).toBeNull()
    expect(screen.queryByTestId('crew-profile-delegate-default')).toBeNull()
    expect(screen.getByRole('switch', { name: 'Spec writer' })).toHaveAttribute('aria-checked', 'false')
  })

  it('saves the whole list when a switch turns on, and drops the name when it turns off', async () => {
    renderGroup(['release'], [row('desk'), row('spec'), row('release')])
    fireEvent.click(await screen.findByRole('switch', { name: 'spec' }))
    await waitFor(() => expect(update).toHaveBeenCalledWith('desk', { delegates_to: ['release', 'spec'] }))
    update.mockClear()
    fireEvent.click(screen.getByRole('switch', { name: 'release' }))
    await waitFor(() => expect(update).toHaveBeenCalledWith('desk', { delegates_to: [] }))
  })

  it('keeps a saved pick visible even when the roster no longer lists that Bot', async () => {
    const hidden = row('archive', { dashboard_created: false, has_dm_message: false })
    renderGroup(['archive'], [row('desk'), hidden])
    expect(await screen.findByRole('switch', { name: 'archive' })).toHaveAttribute('aria-checked', 'true')
  })

  it('shows nothing when there is no other Bot to hand to, and fetches nothing itself', () => {
    renderGroup([], [row('desk')])
    expect(screen.queryByTestId('crew-profile-delegates')).toBeNull()
    expect(members).not.toHaveBeenCalled()
  })

  it('says the save failed and leaves the switches as saved', async () => {
    update.mockRejectedValue(new Error('boom'))
    renderGroup([], [row('desk'), row('spec')])
    fireEvent.click(await screen.findByRole('switch', { name: 'spec' }))
    expect(await screen.findByTestId('crew-profile-delegates-error')).toBeInTheDocument()
    expect(screen.getByRole('switch', { name: 'spec' })).toHaveAttribute('aria-checked', 'false')
  })

  it('names the harness as the fix when the gateway refuses a list for it', async () => {
    update.mockRejectedValue(new ApiError(409, 'refused', JSON.stringify({ code: 'delegates_harness_unsupported' })))
    renderGroup([], [row('desk'), row('spec')])
    fireEvent.click(await screen.findByRole('switch', { name: 'spec' }))
    expect(await screen.findByTestId('crew-profile-delegates-error')).toHaveTextContent('Set its Agent harness to Kiro Agent or Claude Code')
    expect(screen.getByRole('switch', { name: 'spec' })).toHaveAttribute('aria-checked', 'false')
  })
  it('shows what the gateway left out of a save that still succeeded, until the next flip', async () => {
    const leftOut = 'delegates_to entry 17 is past the limit of 16; it was left out'
    update.mockResolvedValueOnce({ ok: true, warnings: [leftOut] })
    renderGroup([], [row('desk'), row('spec'), row('release')])
    fireEvent.click(await screen.findByRole('switch', { name: 'spec' }))
    expect(await screen.findByTestId('crew-profile-delegates-left-out')).toHaveTextContent(leftOut)
    fireEvent.click(screen.getByRole('switch', { name: 'release' }))
    await waitFor(() => expect(screen.queryByTestId('crew-profile-delegates-left-out')).toBeNull())
  })

  it('marks each switch as the find_ui location for the group', async () => {
    renderGroup([], [row('desk'), row('spec')])
    expect(await screen.findByRole('switch', { name: 'spec' })).toHaveAttribute('data-ui-location', 'members.delegates-switch')
  })
})
