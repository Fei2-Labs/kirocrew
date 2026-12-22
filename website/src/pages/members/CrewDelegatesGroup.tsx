import { useMemo, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { Bot } from 'lucide-react'
import { api, type MemberRosterRow } from '../../api/client'
import { ApiError } from '../../api/apiError'
import { MEMBERS_ROSTER_QUERY_KEY, membersRosterQuery } from '../../api/membersQuery'
import { Toggle } from '../../components/ui'
import ErrorNotice from '../../components/ErrorNotice'
import { crewDisplayName } from '../../components/AgentSelector'
import { compareText } from '../../i18n/format'
import { RowGroup, RowStatic } from './profileRow'
import { listedByDefault } from './rosterFilter'
import { uiLocation } from '../../uiLocations/uiLocation'

/** The reserved member every gateway has; the gateway refuses it as a delegate. */
const RESERVED_DEFAULT_MEMBER = 'default'

/** Whether *e* is the gateway refusing a list because this Bot's harness keeps its
 *  shell and file writers (`bot_desk_tools`), so the fix is the harness, not a retry. */
function harnessRefused(e: unknown): boolean {
  if (!(e instanceof ApiError) || e.status !== 409) return false
  try {
    return JSON.parse(e.body || '{}')?.code === 'delegates_harness_unsupported'
  } catch { return false }
}

/**
 * The Bots this Bot may hand a task to (`delegates_to`), one switch each. A Bot
 * switched on here gets the task as its own worker, on the model and harness the
 * person set for it, and the report comes back to this Bot. Each flip saves the
 * whole list; the gateway keeps only names that are Bots and the roster refetch
 * shows what it kept.
 */
export default function CrewDelegatesGroup({ member, name }: { member: MemberRosterRow; name: string }) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  // The roster the Bots page already holds: read from the cache, never fetched here,
  // so this group adds no request and no refetch of its own.
  const { data: roster } = useQuery({ ...membersRosterQuery, enabled: false })
  const saved = useMemo(() => member.delegates_to ?? [], [member.delegates_to])

  // Every other Bot the roster lists, plus any already on the list, so a saved
  // pick stays visible to switch off even after its row stopped being listed.
  const candidates = useMemo(() => {
    const rows = (roster ?? []).filter((row) =>
      row.name !== member.name
      && row.name !== RESERVED_DEFAULT_MEMBER
      && (listedByDefault(row) || saved.includes(row.name)))
    return rows
      .map((row) => ({ name: row.name, label: crewDisplayName(row) }))
      .sort((a, b) => compareText(a.label, b.label))
  }, [roster, member.name, saved])

  // What the last save left out, as the gateway worded it (`warnings`): a save that
  // drops an entry still succeeds, so without this the switch just turns back off.
  const [leftOut, setLeftOut] = useState<string[]>([])
  const save = useMutation({
    mutationFn: (delegates_to: string[]): Promise<{ warnings?: string[] }> =>
      api.updateKirocrewAgent(member.name, { delegates_to }),
    onMutate: () => setLeftOut([]),
    onSuccess: (r) => setLeftOut(r?.warnings ?? []),
    onSettled: () => queryClient.invalidateQueries({ queryKey: MEMBERS_ROSTER_QUERY_KEY }),
  })

  if (candidates.length === 0) return null

  const shown = save.isPending && save.variables ? save.variables : saved
  const flip = (bot: string, on: boolean) => {
    const next = on ? [...shown.filter((n) => n !== bot), bot] : shown.filter((n) => n !== bot)
    save.mutate(next)
  }

  return (
    <>
      <RowGroup caption={t('pages.membersPage.profile_delegates_hint', { name })} testId="crew-profile-delegates">
        <div className="px-3.5 pt-3 pb-1 text-[13px] font-semibold text-text" id="crew-profile-delegates-title">
          {t('pages.membersPage.profile_delegates_title')}
        </div>
        <div role="group" aria-labelledby="crew-profile-delegates-title">
          {candidates.map((bot) => (
            <RowStatic key={bot.name} icon={<Bot size={16} />} label={bot.label} testId={`crew-profile-delegate-${bot.name}`}>
              <Toggle
                checked={shown.includes(bot.name)}
                onChange={(on) => flip(bot.name, on)}
                disabled={save.isPending}
                label={bot.label}
                {...uiLocation('members.delegates-switch')}
              />
            </RowStatic>
          ))}
        </div>
      </RowGroup>
      {/* Not an ErrorNotice: the save succeeded, so it wears the warn status, the
          way the crew form shows the same field (crewFields). */}
      {leftOut.length > 0 && (
        <div className="px-3.5 pt-1.5 text-[12px] leading-snug text-warn-text" role="status" data-testid="crew-profile-delegates-left-out">
          {leftOut.map((w) => <p key={w}>{w}</p>)}
        </div>
      )}
      {/* No hand-off: the switch write failed and the saved list is unchanged;
          nothing on this page is lost by staying. A refusal for the harness names
          the setting to change instead. */}
      <ErrorNotice
        message={save.isError
          ? t(harnessRefused(save.error)
            ? 'pages.membersPage.profile_delegates_harness_refused'
            : 'pages.membersPage.profile_delegates_failed', { name })
          : null}
        testId="crew-profile-delegates-error"
      />
    </>
  )
}
