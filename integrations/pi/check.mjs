// Runs the extension's tools against a live Hades server with a stand-in for the engine.
//   node integrations/pi/check.mjs <project>      (Node 22.18 or later; HADES_URL names the server)
// It queues one lead on that project, so point it at a scratch project.
import assert from 'node:assert/strict'
import hades, { statusLine } from './hades.ts'

const project = process.argv[2]
assert.ok(project, 'usage: node check.mjs <project>')

const tools = {}, commands = {}, handlers = {}, sent = [], statuses = []
let answer = false
const asked = []
const ctx = {
  hasUI: true,
  ui: {
    setStatus: (key, text) => statuses.push([key, text]),
    notify: (text, level) => sent.push({ notify: text, level }),
    confirm: async (title, text) => { asked.push(text); return answer },
  },
}
hades({
  on: (event, handler) => { handlers[event] = handler },
  registerTool: (tool) => { tools[tool.name] = tool },
  registerCommand: (name, options) => { commands[name] = options },
  sendMessage: (message) => sent.push(message),
})
const run = async (name, params) => { const r = await tools[name].execute('id', params, undefined, undefined, ctx); return { text: r.content[0].text, error: !!r.isError } }

assert.deepEqual(Object.keys(tools).sort(), ['hades_get', 'hades_post', 'hades_status'])

let r = await run('hades_status', { project })
assert.ok(!r.error && r.text.includes(`Hades project "${project}"`), r.text)

r = await run('hades_post', { path: '/api/leads', body: { project, leads: ['check.mjs: a lead queued through the extension'] } })
assert.ok(!r.error && JSON.parse(r.text).added.length === 1, r.text)

r = await run('hades_get', { path: `/api/research?project=${project}&q=check.mjs` })
assert.ok(!r.error && r.text.includes('a lead queued through the extension'), r.text)

// Only the Hades API is reachable through the tools.
for (const path of ['http://example.com/api/x', '/etc/passwd', '/api/../x', '//example.com/api/x']) {
  r = await run('hades_get', { path })
  assert.ok(r.error && r.text.startsWith('path must look like'), `${path}: ${r.text}`)
}

// Starting a loop is not sent unless the person says yes.
r = await run('hades_post', { path: '/api/launch', body: { project } })
assert.ok(r.error && r.text.startsWith('Not started') && asked.length === 1, r.text)
const noUI = await tools.hades_post.execute('id', { path: '/api/launch', body: { project } }, undefined, undefined, { hasUI: false, ui: ctx.ui })
assert.ok(noUI.isError && asked.length === 1, 'with no UI it must not ask and must not start')
answer = true
r = await run('hades_post', { path: '/api/launch', body: { project } })
assert.equal(asked.length, 2)  // asked, then sent: the server answers (here it refuses, with no launchers.json, or starts)
console.log('after a yes the server said:', r.text.slice(0, 120))

await commands.hades.handler(project, ctx)
assert.ok(sent.some((m) => m.customType === 'hades-status' && m.content.includes(`Hades project "${project}"`)))

await handlers.session_start({}, ctx)
await new Promise((done) => setTimeout(done, 500))
await handlers.session_shutdown({}, ctx)
assert.ok(statuses.some(([key, text]) => key === 'hades' && /^Hades: (idle|running on )/.test(text)), JSON.stringify(statuses))

assert.equal(statusLine([]), 'Hades: no projects')
assert.equal(statusLine([{ id: 'a', launched: [{ alive: true }], spent: { confirmed: 2 } }, { id: 'b', launched: [], spent: { confirmed: 1 } }]), 'Hades: running on a · 3 confirmed')
console.log('ok')
