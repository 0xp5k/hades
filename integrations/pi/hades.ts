/**
 * Hades for Pi and oh-my-pi (OMP).
 *
 * Loaded into a chat session (`pi -e hades.ts`, `omp -e hades.ts`, or a copy in the
 * engine's extensions folder), it gives the assistant in that session the Hades server
 * as tools, so the person can watch and steer a project from a chat window such as
 * Pi Desktop:
 *
 *   hades_status   the plain-text digest of a project (or the list of projects)
 *   hades_get      any other read: /api/research, /api/surface, /api/report, ...
 *   hades_post     any change: queue leads, set a direction, hold the loop, start it
 *   /hades [id]    the same digest, shown to the person without a model turn
 *
 * A line in the status bar says whether a loop is running and how many claims are
 * confirmed. Starting a loop spends model usage, so that one call asks the person first.
 *
 * It holds no state and decides nothing: the record stays in the server, and every
 * result still has to pass the project's checks there. It imports only node built-ins
 * and declares its parameters as plain JSON Schema, so the same file loads under both
 * engines.
 *
 * HADES_URL       the server (default http://127.0.0.1:8765)
 * HADES_PROJECT   the project to assume when a call names none
 */
import type { ExtensionAPI, ExtensionContext } from '@earendil-works/pi-coding-agent'

const BASE = (process.env.HADES_URL || 'http://127.0.0.1:8765').replace(/\/+$/, '')
const DEFAULT_PROJECT = process.env.HADES_PROJECT || ''
const STATUS_KEY = 'hades'
const POLL_MS = 15_000
const TIMEOUT_MS = 20_000
const MAX_TEXT = 60_000
// Calls that start agent rounds. They spend the person's model usage, so they need a yes.
const SPENDS = new Set(['/api/launch'])

type Reply = { ok: boolean; status: number; text: string }
type Result = { content: { type: 'text'; text: string }[]; details: Record<string, unknown>; isError?: boolean }

/** `/api/...` only: the tools reach the Hades server and nothing else. */
function apiPath(path: unknown): string {
  const p = String(path ?? '').trim()
  if (!/^\/api\/[A-Za-z0-9/_-]*(\?[^\s#]*)?$/.test(p)) throw new Error(`path must look like /api/research?project=ID, got: ${p}`)
  return p
}

async function call(path: string, body?: unknown, signal?: AbortSignal): Promise<Reply> {
  const timeout = AbortSignal.timeout(TIMEOUT_MS)
  try {
    const res = await fetch(BASE + path, {
      method: body === undefined ? 'GET' : 'POST',
      headers: body === undefined ? undefined : { 'content-type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    })
    return { ok: res.ok, status: res.status, text: await res.text() }
  } catch (e) {
    const why = e instanceof Error ? e.message : String(e)
    return { ok: false, status: 0, text: `The Hades server at ${BASE} did not answer (${why}). Start it with: python3 scripts/hades.py` }
  }
}

function result(reply: Reply, details: Record<string, unknown> = {}): Result {
  const text = reply.text.length > MAX_TEXT ? reply.text.slice(0, MAX_TEXT) + `\n[cut at ${MAX_TEXT} characters; ask for less, for example with q= on /api/research]` : reply.text
  return { content: [{ type: 'text', text: text || `(empty, HTTP ${reply.status})` }], details: { status: reply.status, ...details }, ...(reply.ok ? {} : { isError: true }) }
}

function statusPath(project: unknown): string {
  const id = String(project ?? '').trim() || DEFAULT_PROJECT
  return id ? `/api/status?project=${encodeURIComponent(id)}` : '/api/status'
}

/** One line for the status bar, from /api/projects. Plain text: a GUI shows it as it is. */
export function statusLine(projects: unknown): string {
  if (!Array.isArray(projects) || projects.length === 0) return 'Hades: no projects'
  const rows = projects.filter((p) => p && typeof p === 'object') as Record<string, any>[]
  const running = rows.filter((p) => Array.isArray(p.launched) && p.launched.some((l: any) => l && l.alive))
  const confirmed = rows.reduce((n, p) => n + (Number(p.spent?.confirmed) || 0), 0)
  const shown = running.length ? running : rows.filter((p) => !DEFAULT_PROJECT || p.id === DEFAULT_PROJECT)
  const names = shown.slice(0, 2).map((p) => String(p.id)).join(', ') + (shown.length > 2 ? ` +${shown.length - 2}` : '')
  return `Hades: ${running.length ? 'running on ' + names : 'idle'} · ${confirmed} confirmed`
}

export default function hades(pi: ExtensionAPI): void {
  let timer: ReturnType<typeof setInterval> | undefined

  async function refresh(ctx: ExtensionContext): Promise<void> {
    const reply = await call('/api/projects')
    let line = 'Hades: server not running'
    if (reply.ok) {
      try { line = statusLine(JSON.parse(reply.text)) } catch { line = 'Hades: unreadable reply' }
    }
    try { ctx.ui.setStatus(STATUS_KEY, line) } catch { /* no UI in print mode */ }
  }

  pi.on('session_start', async (_event, ctx) => {
    if (timer) clearInterval(timer)
    void refresh(ctx)
    timer = setInterval(() => void refresh(ctx), POLL_MS)
    timer.unref?.()
  })

  pi.on('session_shutdown', async () => {
    if (timer) clearInterval(timer)
    timer = undefined
  })

  pi.registerTool({
    name: 'hades_status',
    label: 'Hades status',
    description:
      'Read where a Hades project stands, as plain text: whether the loop is running, what it spent, how far each claim got through the checks, ' +
      'what is queued, the latest handoff, and the calls that steer it. Read this first. With no project it lists the projects. ' +
      'A claim is confirmed only when the record says so; never call a result true because a round said it.',
    promptSnippet: 'hades_status: read where a Hades vulnerability-research project stands',
    parameters: {
      type: 'object',
      properties: { project: { type: 'string', description: 'The project id. Leave out to list the projects.' } },
    },
    async execute(_id: string, params: any, signal?: AbortSignal) {
      return result(await call(statusPath(params?.project), undefined, signal))
    },
  })

  pi.registerTool({
    name: 'hades_get',
    label: 'Hades read',
    description:
      'Read from the Hades server when hades_status is not enough. path is an /api/ path with its query, for example ' +
      '/api/research?project=ID (every lead and claim with each check\'s verdict), /api/surface?project=ID (entries and reproduced fault paths), ' +
      '/api/report?project=ID&id=K (a confirmed claim written up from the record), /api/events?project=ID&after=N, /api/messages?project=ID.',
    promptSnippet: 'hades_get: read the Hades record (research, surface, report, events)',
    parameters: {
      type: 'object',
      properties: { path: { type: 'string', description: 'An /api/ path with its query string.' } },
      required: ['path'],
    },
    async execute(_id: string, params: any, signal?: AbortSignal) {
      let path: string
      try { path = apiPath(params?.path) } catch (e) { return result({ ok: false, status: 0, text: (e as Error).message }) }
      return result(await call(path, undefined, signal), { path })
    },
  })

  pi.registerTool({
    name: 'hades_post',
    label: 'Hades steer',
    description:
      'Change a Hades project: POST a JSON body to an /api/ path. hades_status lists the calls with their bodies (queue leads at /api/leads, ' +
      'a direction or a hold at /api/project, put a lead first or drop it at /api/events, set a target at /api/target). ' +
      'Use the person\'s own words for a direction or an answer, and tell them what is now set. /api/launch starts agent rounds and spends ' +
      'the person\'s model usage: they are asked before it is sent.',
    promptSnippet: 'hades_post: steer a Hades project (queue leads, set a direction, hold, start or stop the loop)',
    parameters: {
      type: 'object',
      properties: {
        path: { type: 'string', description: 'An /api/ path, for example /api/leads.' },
        body: { type: 'object', description: 'The JSON body, including "project".', additionalProperties: true },
      },
      required: ['path', 'body'],
    },
    async execute(_id: string, params: any, signal: AbortSignal | undefined, _onUpdate: unknown, ctx: ExtensionContext) {
      let path: string
      try { path = apiPath(params?.path) } catch (e) { return result({ ok: false, status: 0, text: (e as Error).message }) }
      const body = params?.body && typeof params.body === 'object' ? params.body : {}
      if (SPENDS.has(path.split('?')[0])) {
        const what = `Start a Hades loop on "${String(body.project ?? '')}"${body.add ? ' beside those running' : ''}? It spends model usage until it stops.`
        const yes = ctx?.hasUI ? await ctx.ui.confirm('Hades', what) : false
        if (!yes) return result({ ok: false, status: 0, text: 'Not started: the person did not say yes. Ask them in the chat, and send it again when they agree.' }, { path })
      }
      return result(await call(path, body, signal), { path })
    },
  })

  pi.registerCommand('hades', {
    description: 'Show where a Hades project stands (/hades <project>), or list the projects',
    handler: async (args: string, ctx: ExtensionContext) => {
      const reply = await call(statusPath(args))
      void refresh(ctx)
      if (!reply.ok) {
        ctx.ui.notify(reply.text, 'error')
        return
      }
      // Shown in the chat and kept in the session, so the next model turn has read it too.
      pi.sendMessage({ customType: 'hades-status', content: reply.text, display: true })
    },
  })
}
