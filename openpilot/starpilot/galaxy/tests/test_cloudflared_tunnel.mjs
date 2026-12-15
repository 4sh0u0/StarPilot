import assert from 'node:assert/strict'
import { createRenderer, nextTick } from '../web/vendor/vue/vue.esm-browser.js'
import { CloudflaredTunnel } from '../web/js/cloudflared-tunnel.js'

Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { userAgent: 'test' } })
globalThis.window = { confirm: () => true }
globalThis.document = { activeElement: null }
let status = { available: true, configured: false, enabled: false, installedVersion: null, protocol: 'auto', running: false, connections: null, job: null }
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
const all = item => [item, ...item.children.flatMap(all)]
const text = item => [item.text, ...item.children.map(text)].join(' ')
const flush = async () => { await new Promise(resolve => setImmediate(resolve)); await nextTick() }

const host = node('host')
const app = renderer.createApp(CloudflaredTunnel, { mode: 'local', unauthorized() {} })
app.config.compilerOptions.decodeEntities = value => value
const vm = app.mount(host)
await flush()
try {
  assert.ok(all(host).some(item => item.type === 'input' && item.props['aria-label'] === 'Tunnel token'))
  assert.match(text(host), /Not set up/)
  vm.token = '  sudo cloudflared service install eyJhIjoiYWJjZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXoifQ  '
  vm.protocol = 'http2'
  await vm.run('setup')
  await nextTick()
  assert.deepEqual(posts, [{ action: 'setup', token: 'sudo cloudflared service install eyJhIjoiYWJjZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXoifQ', protocol: 'http2' }])
  assert.equal(vm.token, '', 'The token is cleared once sent')
  assert.ok(vm.working)
  assert.match(text(host), /Connecting/)
  await vm.run('disable')
  assert.equal(posts.length, 1, 'No second task while one runs')

  status = { available: true, configured: true, enabled: true, installedVersion: '2026.12.0', protocol: 'http2', running: true, connections: 4,
             job: { action: 'setup', state: 'succeeded', log: ['connected'] } }
  await vm.load()
  await nextTick()
  assert.ok(vm.connected)
  assert.match(text(host), /4 connections to Cloudflare/)
  assert.match(text(host), /cloudflared 2026\.12\.0/)
  const select = all(host).find(item => item.type === 'select' && item.props['aria-label'] === 'Tunnel protocol')
  assert.equal(select.props.value, 'http2')
  vm.changeProtocol({ target: { value: 'http2' } })
  assert.equal(posts.length, 1, 'Choosing the current protocol does nothing')
  vm.changeProtocol({ target: { value: 'quic' } })
  await flush()
  assert.deepEqual(posts.at(-1), { action: 'protocol', protocol: 'quic' })
  assert.match(text(host), /Switching protocol/)

  status = { ...status, job: { action: 'protocol', state: 'succeeded', log: [] } }
  await vm.load()
  await vm.run('disable')
  assert.deepEqual(posts.at(-1), { action: 'disable' })

  // Turning off keeps the token: no token form, a Turn on button instead.
  status = { ...status, enabled: false, running: false, connections: null, job: { action: 'disable', state: 'succeeded', log: [] } }
  await vm.load()
  await nextTick()
  const nodes = all(host)
  assert.ok(!nodes.some(item => item.type === 'input' && item.props['aria-label'] === 'Tunnel token'))
  assert.match(text(host), /Paused/)
  assert.ok(nodes.some(item => item.type === 'button' && item.text === 'Turn on'))
  await vm.run('enable')
  assert.deepEqual(posts.at(-1), { action: 'enable' })

  status = { ...status, enabled: true, running: true, connections: 0, job: { action: 'enable', state: 'failed', log: ['boom'] } }
  await vm.load()
  await nextTick()
  assert.ok(!vm.connected)
  assert.match(text(host), /Waiting for Cloudflare/)
  assert.match(text(host), /last Cloudflare Tunnel task failed/)
} finally { app.unmount() }
console.log('Cloudflare Tunnel card: setup, protocol switch, single task and failure display passed')
