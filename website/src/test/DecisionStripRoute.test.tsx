/**
 * The hand-off routing row of the decision strip (`bot.route`), and its reader.
 *
 * Pinned: the reader draws nothing for a record with no pick or turn, never reads
 * a row as a hand-off unless it says `routed: true`, and is dispatched on its own
 * `point`; the line names the picked Bot and, below the thresholds, says the task
 * was not handed on; expanding shows the probability that any listed Bot fits.
 */
import { render, screen, cleanup, fireEvent } from '@testing-library/react'
import { describe, it, expect, afterEach } from 'vitest'

import DecisionStrip from '../pages/chat/DecisionStrip'
import {
  __resetVerdicts,
  isRouteRecord,
  readDecisionRecord,
  readRouteRecord,
} from '../pages/chat/decisionRecord'

/** A `bot.route` outcome row as `decisions/points/bot_route.record_outcome` writes it. */
const ROUTE_WIRE = {
  turn_id: 'tr-1',
  point: 'bot.route',
  session: 'abc123def456',
  choice: 'designer',
  p: 0.82,
  fits: 0.74,
  routed: true,
  latency_ms: 140,
}

afterEach(() => {
  cleanup()
  __resetVerdicts()
})

describe('readRouteRecord', () => {
  it('reads the outcome row field for field', () => {
    expect(readRouteRecord(ROUTE_WIRE)).toEqual({
      turnId: 'tr-1',
      point: 'bot.route',
      pick: 'designer',
      p: 0.82,
      fits: 0.74,
      routed: true,
      latencyMs: 140,
    })
  })

  it('draws nothing without a turn or a pick', () => {
    expect(readRouteRecord({ ...ROUTE_WIRE, turn_id: '' })).toBeNull()
    expect(readRouteRecord({ ...ROUTE_WIRE, choice: '  ' })).toBeNull()
  })

  it('reads a hand-off only from an exact true', () => {
    expect(readRouteRecord({ ...ROUTE_WIRE, routed: 'yes' })?.routed).toBe(false)
    expect(readRouteRecord({ ...ROUTE_WIRE, routed: undefined })?.routed).toBe(false)
  })

  it('drops a probability outside 0..1', () => {
    const record = readRouteRecord({ ...ROUTE_WIRE, p: 1.4, fits: -0.1 })
    expect(record?.p).toBeNull()
    expect(record?.fits).toBeNull()
  })

  it('is what readDecisionRecord answers for its point, and nothing else is', () => {
    const record = readDecisionRecord(ROUTE_WIRE)
    expect(record && isRouteRecord(record)).toBe(true)
    // The same fields under another point are not read as a hand-off.
    expect(readDecisionRecord({ ...ROUTE_WIRE, point: 'tool.risk' })).toBeNull()
  })
})

describe('the hand-off strip', () => {
  it('names the picked Bot, its confidence and the time it took', () => {
    render(<DecisionStrip record={readRouteRecord(ROUTE_WIRE)!} />)
    const strip = screen.getByTestId('decision-strip-route')
    expect(strip).toHaveAttribute('data-routed', 'true')
    expect(screen.getByTestId('decision-strip-route-pick')).toHaveTextContent('designer')
    expect(screen.queryByTestId('decision-strip-route-not-routed')).toBeNull()
    expect(screen.getByTestId('decision-strip-route-confidence')).toHaveTextContent('0.82')
    expect(strip).toHaveTextContent('140 ms')
  })

  it('says the task was not handed on when the pick was below the thresholds', () => {
    render(<DecisionStrip record={readRouteRecord({ ...ROUTE_WIRE, routed: false, p: 0.4 })!} />)
    expect(screen.getByTestId('decision-strip-route')).toHaveAttribute('data-routed', 'false')
    expect(screen.getByTestId('decision-strip-route-not-routed')).toHaveTextContent('not handed on')
  })

  it('shows the fit probability when expanded', () => {
    render(<DecisionStrip record={readRouteRecord(ROUTE_WIRE)!} />)
    fireEvent.click(screen.getByTestId('decision-strip-route-toggle'))
    expect(screen.getByText('Any listed Bot fits')).toBeInTheDocument()
    expect(screen.getByTestId('decision-strip-route')).toHaveTextContent('0.74')
  })
})
