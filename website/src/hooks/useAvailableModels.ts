import { useEffect } from 'react'
import { useQuery } from '@tanstack/react-query'

import { api } from '../api/client'
import { useProvider } from '../providers'
import { lastKnownBackend, servesAutoModel } from '../providers/adapters/acp'
import { modelHealthKey, modelListRefetchInterval, useModelsDegraded } from '../providers/modelListHealth'
import { withAutoFirst } from '../providers/modelList'
import type { ModelInfo } from '../providers/types'

/** Auto-only list used before the first fetch resolves when no saved list is usable.
 *
 *  `description: ''` for the same reason as `withAutoFirst`: Auto's short label
 *  is a catalog key resolved where it renders, not an English literal living in
 *  a data module. */
const PLACEHOLDER: ModelInfo[] = [{ name: 'auto', description: '' }]

/** The placeholder on a backend that does not serve `auto`. A module constant so
 *  every render returns the same identity: a fresh `[]` per call would loop any
 *  effect or memo keyed on the list. */
const EMPTY: ModelInfo[] = []

/**
 * The list a picker paints before the first fetch resolves.
 *
 * `auto` is a kiro-namespace sentinel, so this first paint offers it only where
 * the backend serves it. Left unconditional it undoes everything the fetcher does
 * to avoid fabricating `auto`: the operator sees one row, picks the only thing on
 * offer, and the turn fails at the wire with -32603. Another backend's list
 * (`backend` in the config spelling, `kiro` for kiro) offers it only when that
 * backend is the one the gateway last reported for the configured list.
 */
function placeholderFor(backend: string | undefined): ModelInfo[] {
  if (backend !== undefined) {
    const named = backend === 'kiro' ? '' : backend
    if (named !== (lastKnownBackend() ?? '')) return EMPTY
  }
  return servesAutoModel() ? PLACEHOLDER : EMPTY
}

/**
 * THE model list. Every picker reads it through here.
 *
 * ## Why a hook and not six `useQuery` calls
 *
 * Six surfaces render a model picker (ChatPage, ChatPane, chat-sidebar/bulkModelSwitch.tsx's bulk
 * switcher, AgentsPage, Settings ▸ Chat, KiroCrewAgentsPage) and all six used
 * the SAME query key — deliberately, so kiro-cli's `--list-models` is spawned
 * once — while each declared its own `queryFn`. React Query stores one cache
 * entry per key and the fetching observer's options win, so with divergent
 * fetchers the array every picker reads is decided by *which surface fetched
 * last*.
 *
 * That was not theoretical. Three shapes were live at once: four surfaces
 * returned `withAutoFirst(models)`, Settings ▸ Chat returned a hand-built
 * `[{name:'auto',description:'Default'}, ...rest]` that discarded everything
 * the live Auto row carried, and KiroCrewAgentsPage returned the raw list with
 * no Auto-first ordering at all. Opening Settings ▸ Chat replaced the shared
 * cache with the stripped shape, so Auto's credit-multiplier badge vanished
 * from every other picker until one of them refetched — a flicker whose cause
 * is three files away from the symptom.
 *
 * One key with one fetcher makes that class of bug unrepresentable: a caller
 * cannot supply a shape, only read one.
 *
 * `enabled` is the one option callers still control, because it is per-observer
 * and cannot corrupt the cached value: chat-sidebar/bulkModelSwitch.tsx's bulk switcher passes
 * `false` until its panel opens so merely rendering the sidebar does not spawn
 * kiro-cli. Other mounted observers still fetch normally — `enabled` gates who
 * *triggers* a fetch, not what lands in the cache.
 *
 * `backend` is the `models_backend` the server names for a session or crew on
 * another harness than the configured one: that harness's list gets its own key,
 * so it never replaces the configured list the other pickers read.
 */
type AvailableModelsOptions = { enabled?: boolean; backend?: string }

/** The cache key of the configured list, or of `backend`'s own list. */
export function modelsQueryKey(providerId: string, backend?: string): readonly unknown[] {
  return backend === undefined ? ['available-models', providerId] : ['available-models', providerId, backend]
}

export function useAvailableModelsQuery({ enabled, backend }: AvailableModelsOptions = {}) {
  const provider = useProvider()
  const isDegraded = useModelsDegraded(modelHealthKey(provider.id, backend))
  // The harness and engine the configured list answers for; the saved list is
  // keyed by them. The entry every settings surface reads, so no extra request.
  const config = useQuery({
    queryKey: ['kirocrewConfig'],
    queryFn: () => api.kirocrewConfig(),
    enabled: backend === undefined,
  }).data
  useEffect(() => {
    if (backend === undefined && config !== undefined) provider.noteModelsConfig?.(config)
  }, [provider, backend, config])
  const query = useQuery({
    queryKey: modelsQueryKey(provider.id, backend),
    queryFn: async () => withAutoFirst(await provider.fetchAvailableModels(backend)),
    // Until the first answer, the configured list this browser saved last time
    // under the same harness and engine, so a slow /api/models does not leave
    // the picker on `auto` alone. The live fetch still runs and replaces it; a
    // placeholder is never cached.
    placeholderData: () => {
      // Before the config answers, the route this browser's config last named.
      const saved = backend === undefined ? provider.savedAvailableModels?.(config) : null
      return saved ? withAutoFirst(saved) : undefined
    },
    refetchInterval: modelListRefetchInterval,
    ...(enabled === undefined ? {} : { enabled }),
  })
  return {
    // Getters, not a `...query` spread. React Query re-renders an observer
    // only for the result fields it read, and a spread reads every field, so
    // each fetch's `isFetching`/`fetchStatus`/`dataUpdatedAt` flips re-rendered
    // ChatPage and every split pane even when the model list was unchanged.
    // A getter reads its field only when the caller does.
    get data() { return query.data ?? placeholderFor(backend) },
    get error() { return query.error },
    get isError() { return query.isError },
    get isFetching() { return query.isFetching },
    // The saved list shown before the first answer is not an answer: a caller
    // that writes from the list waits for the live one, as it did before.
    get isSuccess() { return query.isSuccess && !query.isPlaceholderData },
    refetch: query.refetch,
    isDegraded,
  }
}

export function useAvailableModels(options: AvailableModelsOptions = {}): ModelInfo[] {
  return useAvailableModelsQuery(options).data
}
