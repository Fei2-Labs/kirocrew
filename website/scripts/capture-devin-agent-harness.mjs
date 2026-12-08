/**
 * Capture Settings → Agent Harness with the Devin CLI harness offered and checked.
 *
 * Usage: node scripts/capture-devin-agent-harness.mjs [base-url] [out-dir] [chromium-path] [config.json]
 * Needs a Vite dev server serving website/ (e.g. `npx vite --host 127.0.0.1 --port 5199`).
 * The settings page reads the whole config, so pass a default one as JSON (the gateway's
 * own defaults, e.g. the dataclass dump of ``KiroCrewConfig()``).
 * Every /api/ call is answered from the fixtures below; no gateway is involved. The
 * Devin row's card is the one the gateway projects for it: Crew's tools, effort and
 * the model switch available, tool approval through a session config option.
 */
import { chromium } from 'playwright'
import { mkdirSync, readFileSync } from 'node:fs'

const base = process.argv[2] || 'http://127.0.0.1:5199'
const out = process.argv[3] || '../temp-screenshots/devin-agent-harness'
const executablePath = process.argv[4] || undefined
const config = process.argv[5] ? JSON.parse(readFileSync(process.argv[5], 'utf8')) : {}
mkdirSync(out, { recursive: true })

const card = (lines, extra = {}) => ({
  capabilities: [
    'crew_tools', 'member_thread_tools', 'side_chat_tools', 'mid_turn_steer',
    'manual_compact', 'reasoning_effort', 'model_switch',
  ].map(id => ({ id, available: lines.includes(id) })),
  security_notes: [],
  operator_notes: [],
  tool_approval: 'session_config',
  offered_by_build: true,
  mcp: { per_tool_deny: 'whole-server', costs_whole_server: true, ineffective: [] },
  ...extra,
})

const probe = (id, extra) => ({
  id, policy_id: id, selectable: true, independent_setup: id !== 'kiro' && id !== 'kas',
  installed: 'installed', missing_components: [], install_command: '',
  restart_required: false, ...card(['crew_tools', 'model_switch']), ...extra,
})

const backends = [
  probe('kiro'),
  probe('kas', { ...card(['crew_tools', 'member_thread_tools', 'model_switch'], { tool_approval: 'seeded_settings' }) }),
  probe('claude'),
  probe('copilot'),
  probe('devin', {
    ...card(['crew_tools', 'reasoning_effort', 'model_switch'], {
      operator_notes: ['own_credential_store'],
    }),
  }),
]

const json = (route, body, code = 200) => route.fulfill({
  status: code, contentType: 'application/json', body: JSON.stringify(body),
})

const shots = [
  { name: 'settings-agent-harness-devin', theme: 'light', current: 'claude', pick: 'Devin CLI' },
  { name: 'settings-agent-harness-devin-dark', theme: 'dark', current: 'devin' },
]

const browser = await chromium.launch({ executablePath })
try {
  for (const s of shots) {
    const page = await browser.newPage({ viewport: { width: 1360, height: 900 }, deviceScaleFactor: 1.4 })
    const errors = []
    page.on('pageerror', error => errors.push(String(error)))
    await page.route(url => new URL(url).pathname.startsWith('/api/'), route => {
      const p = new URL(route.request().url()).pathname
      if (p === '/api/config/kirocrew') {
        return json(route, { ...config, agent: { ...(config.agent || {}), acp_backend: s.current } })
      }
      if (p === '/api/config/schema') return json(route, { entries: [{ path: 'agent.acp_backend', type: 'enum', enumValues: ['kiro', 'kas', 'claude', 'copilot', 'devin'] }] })
      if (p === '/api/acp-backends') return json(route, { backends })
      return json(route, {})
    })
    await page.goto(`${base}/capture/settings-agent-harness.html?theme=${s.theme}&path=${encodeURIComponent('/settings/agent')}`)
    await page.getByRole('radio', { name: 'Devin CLI' }).waitFor({ timeout: 30000 })
    if (s.pick) {
      await page.getByRole('radio', { name: s.pick }).check()
      await page.getByTestId('agent-harness-detail').waitFor()
    }
    await page.waitForTimeout(800)
    await page.screenshot({ path: `${out}/${s.name}.png`, animations: 'disabled' })
    console.log(`${s.name}: captured${errors.length ? ` (page errors: ${errors.join(' | ')})` : ''}`)
    await page.close()
  }
} finally {
  await browser.close()
}
