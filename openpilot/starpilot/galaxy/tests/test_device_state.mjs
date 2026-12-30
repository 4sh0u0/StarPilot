import assert from 'node:assert/strict'
import { DeviceState, DeviceStateFeed, REMOTE_STATE_SLACK_MS, validDeviceState } from '../web/js/device-state.js'

for (const state of ['parked', 'driving', 'standby', null]) assert.equal(validDeviceState({ state, maxAgeMs: 3000 }), true)
for (const state of ['unknown', 'constructor', '', false]) assert.equal(validDeviceState({ state, maxAgeMs: 3000 }), false)
for (const maxAgeMs of [undefined, 0, -1, 3001, Infinity, '3000']) assert.equal(validDeviceState({ state: 'parked', maxAgeMs }), false)
assert.equal(DeviceState.computed.label.call({ state: null }), 'State unavailable')
assert.equal(DeviceState.computed.label.call({ state: 'standby' }), 'Standby')
assert.equal(DeviceState.computed.shortLabel.call({ state: null }), 'Offline')
assert.equal(DeviceState.computed.shortLabel.call({ state: 'driving' }), 'Driving')
const flush = async () => { for (let n = 0; n < 8; n++) await Promise.resolve() }

function fixture(remote = false) {
  let now = 0, next = 0, revoked = 0
  const timers = new Map(), requests = [], states = []
  const feed = new DeviceStateFeed({ publish: (update) => states.push(update), clock: () => now, remote,
    unauthorized: () => revoked++,
    later: (fn, ms) => { timers.set(++next, { fn, at: now + ms }); return next }, cancelTimer: (id) => timers.delete(id),
    fetcher: (url, options) => new Promise((resolve) => requests.push({ url, options, resolve })) })
  return { feed, timers, requests, states, get revoked() { return revoked },
    async advance(ms) {
      now += ms
      for (const [key, timer] of [...timers]) if (timer.at <= now && timers.delete(key)) timer.fn()
      await flush()
    },
    async reply(index, state, status = 200) {
      requests[index].resolve({ ok: status === 200, status, json: async () => ({ state, maxAgeMs: 3000 }) })
      await flush()
    } }
}

const live = fixture()
live.feed.start()
assert.equal(live.requests[0].url, './api/device/state')
assert.equal(live.requests[0].options.credentials, 'same-origin')
await live.reply(0, 'parked')
assert.deepEqual(live.states.at(-1), { state: 'parked', stale: false })
const initialUpdates = live.states.length
await live.advance(1500)
await live.reply(1, 'parked')
assert.equal(live.states.length, initialUpdates, 'unchanged healthy polls do not republish presentation')
await live.advance(1500)
await live.reply(2, null)
assert.deepEqual(live.states.at(-1), { state: 'parked', stale: false }, 'one missing source does not erase last state')
await live.advance(1500)
assert.deepEqual(live.states.at(-1), { state: 'parked', stale: true }, 'last-known display becomes explicitly stale')
await live.reply(3, 'driving')
assert.deepEqual(live.states.at(-1), { state: 'driving', stale: false }, 'real transition is immediate')
live.feed.stop()
assert.equal(live.timers.size, 0)
assert.deepEqual(live.states.at(-1), { state: null, stale: false })

const expired = fixture()
expired.feed.start()
await expired.reply(0, 'parked')
await expired.advance(1500)
await expired.advance(4000)
assert.equal(expired.requests[1].options.signal.aborted, true)
assert.deepEqual(expired.states.at(-1), { state: 'parked', stale: true }, 'timeout retains only bounded last-known display')
await expired.reply(1, 'driving')
assert.equal(expired.states.at(-1).state, 'parked', 'late response cannot replace current state')
await expired.advance(2500)
assert.equal(expired.states.at(-1).state, null, 'repeated failure cannot indefinitely preserve last-known state')
expired.feed.stop()

// A remote tunnel's round trips are not a lost connection: 1.5 s replies keep the label current there, unlike on Wi-Fi.
assert.equal(REMOTE_STATE_SLACK_MS, 3000)
for (const remote of [false, true]) {
  const link = fixture(remote)
  const issued = new Map()
  link.feed.start()
  for (let elapsed = 0; elapsed < 20000; elapsed += 50) {
    for (const [index] of link.requests.entries()) if (!issued.has(index)) issued.set(index, elapsed)
    for (const [index, at] of issued) {
      if (at !== null && elapsed - at >= 1500) { issued.set(index, null); await link.reply(index, 'parked') }
    }
    await link.advance(50)
  }
  assert.ok(link.requests.length >= 6)
  assert.equal(link.states.some(update => update.stale), !remote, remote ? 'remote round trips never read as reconnecting' : 'Wi-Fi keeps its lease')
  assert.deepEqual(link.states[0], { state: null, stale: false })
  assert.ok(link.states.slice(1).every(update => update.state === 'parked'))
  link.feed.stop()
}

// A remote reply past its 3 s lease but inside the slack still counts; on Wi-Fi it is discarded.
for (const remote of [false, true]) {
  const late = fixture(remote)
  late.feed.start()
  await late.advance(3999)
  await late.reply(0, 'driving')
  assert.equal(late.states.at(-1)?.state ?? null, remote ? 'driving' : null)
  late.feed.stop()
}

// Over a remote link the label turns stale only after the lease plus slack, and empties 10 s after that.
{
  const outage = fixture(true)
  const run = async (ms) => { for (let step = 0; step < ms; step += 100) await outage.advance(Math.min(100, ms - step)) }
  outage.feed.start()
  await outage.advance(1000)
  await outage.reply(0, 'parked')
  assert.deepEqual(outage.states.at(-1), { state: 'parked', stale: false })
  await run(1500)
  assert.equal(outage.requests.length, 2)
  await run(3400)
  await outage.advance(99)
  assert.deepEqual(outage.states.at(-1), { state: 'parked', stale: false }, 'still current at 5.999 s')
  await outage.advance(1)
  assert.deepEqual(outage.states.at(-1), { state: 'parked', stale: true }, 'stale at lease plus slack')
  assert.equal(outage.requests[1].options.signal.aborted, false)
  await run(2500)
  assert.equal(outage.requests[1].options.signal.aborted, true, 'a remote read is abandoned 6 s after it started')
  await run(7400)
  await outage.advance(99)
  assert.deepEqual(outage.states.at(-1), { state: 'parked', stale: true })
  await outage.advance(1)
  assert.deepEqual(outage.states.at(-1), { state: null, stale: false }, 'State unavailable 10 s after it turned stale')
  outage.feed.stop()
}

const auth = fixture()
auth.feed.start()
await auth.reply(0, null, 401)
assert.equal(auth.revoked, 1)
assert.equal(auth.states.at(-1).state, null)
assert.equal(auth.timers.size, 0)

const previousDocument = globalThis.document
const listeners = new Map()
globalThis.document = { hidden: true, addEventListener: (key, fn) => listeners.set(key, fn),
  removeEventListener: (key) => listeners.delete(key) }
const page = { $data: { state: null }, unauthorized() {} }
DeviceState.created.call(page)
let requests = 0
page.feed.fetcher = () => { requests++; return new Promise(() => {}) }
DeviceState.mounted.call(page)
assert.equal(requests, 0)
document.hidden = false
listeners.get('visibilitychange')()
assert.equal(requests, 1)
document.hidden = true
listeners.get('visibilitychange')()
assert.equal(page.$data.state, null)
DeviceState.beforeUnmount.call(page)
assert.equal(listeners.size, 0)
globalThis.document = previousDocument
