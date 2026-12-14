import assert from 'node:assert/strict'
import { createRenderer, nextTick } from '../web/vendor/vue/vue.esm-browser.js'
import { CloudflareMesh } from '../web/js/cloudflare-mesh.js'

Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { userAgent: 'test' } })
globalThis.window = { confirm: () => true }
globalThis.document = { activeElement: null }
let status = { available: true, enabled: false, installedVersion: null, running: false, connection: null, meshIp: null, job: null }
const posts = []
globalThis.fetch = async (url, options) => {
  if (options?.method === 'POST') {
    const body = JSON.parse(options.body)
    posts.push(body)
    status = { ...status, job: { action: body.action, state: 'running', log: [] } }
  }
  return { ok: true, json: async () => status }
}
const node = (type, text = '') => ({ type, text, props: {}, children: [], parent: null, addEventListener() {}, removeEventListener() {} })
const renderer = createRenderer({
  createElement: type => node(type), createText: text => node('text', text), createComment: text => node('comment', text),
  setText: (item, text) => { item.text = text }, setElementText: (item, text) => { item.text = text; item.children = [] },
  patchProp: (item, key, before, after) => { item.props[key] = after },
  insert: (item, parent, anchor = null) => {
    if (item.parent) item.parent.children.splice(item.parent.children.indexOf(item), 1)
    item.parent = parent
    const index = parent.children.indexOf(anchor)
    parent.children.splice(index < 0 ? parent.children.length : index, 0, item)
  },
  remove: item => { const index = item.parent?.children.indexOf(item); if (index >= 0) item.parent.children.splice(index, 1) },
  parentNode: item => item.parent,
  nextSibling: item => item.parent?.children[item.parent.children.indexOf(item) + 1] ?? null,
})
const text = item => [item.text, ...item.children.map(text)].join(' ')
const flush = async () => { await new Promise(resolve => setImmediate(resolve)); await nextTick() }

const host = node('host')
const app = renderer.createApp(CloudflareMesh, { mode: 'local', unauthorized() {} })
app.config.compilerOptions.decodeEntities = value => value
const vm = app.mount(host)
await flush()
try {
  const all = item => [item, ...item.children.flatMap(all)]
  assert.ok(all(host).some(item => item.type === 'input' && item.props['aria-label'] === 'Mesh node token'))
  assert.match(text(host), /Off/)
  vm.token = '  eyJhIjoiYWJjZGVmZ2hpamtsbW5vcCJ9  '
  await vm.run('register')
  await nextTick()
  assert.deepEqual(posts, [{ action: 'register', token: 'eyJhIjoiYWJjZGVmZ2hpamtsbW5vcCJ9' }])
  assert.equal(vm.token, '', 'The token is cleared once sent')
  assert.ok(vm.working)
  assert.match(text(host), /Connecting/)
  await vm.run('disable')
  assert.equal(posts.length, 1, 'No second task while one runs')

  status = { available: true, enabled: true, installedVersion: '2026.9.3927.0', running: true, connection: 'Connected',
             meshIp: '100.96.0.7', job: { action: 'register', state: 'succeeded', log: ['registered'] } }
  await vm.load()
  await nextTick()
  assert.ok(vm.connected)
  assert.match(text(host), /100\.96\.0\.7/)
  assert.match(text(host), /Connected/)
  await vm.run('disable')
  assert.deepEqual(posts.at(-1), { action: 'disable' })

  status = { ...status, running: true, connection: 'Disconnected', job: { action: 'enable', state: 'failed', log: ['boom'] } }
  await vm.load()
  await nextTick()
  assert.ok(!vm.connected)
  assert.match(text(host), /last Cloudflare Mesh task failed/)
} finally { app.unmount() }
console.log('Cloudflare Mesh card: register, polling state, single task and failure display passed')
