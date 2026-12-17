import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { LocalAuth } from "../web/js/auth-client.js"
import { REMOTE_RETRY_MS, RETRY_READ_MS, loadCatalog, remoteConnection, requestJson, setRemoteConnection } from "../web/js/startup.js"

const flush = async () => { for (let i = 0; i < 20; i++) await Promise.resolve() }
const json = (body, status = 200) => ({ ok: status >= 200 && status < 300, status, headers: new Headers({ "Content-Type": "application/json" }),
  json: async () => body })
const html = status => ({ ok: false, status, headers: new Headers({ "Content-Type": "text/html; charset=utf-8" }),
  json: async () => { throw new SyntaxError("Unexpected token <") } })
const offline = () => { throw new TypeError("Failed to fetch") }

// Link detection: the page's scheme until runtime.json answers, and Bluetooth never counts as remote.
{
  const priorLocation = globalThis.location
  assert.equal(remoteConnection(), false, "no page location: not remote")
  globalThis.location = { protocol: "http:", hostname: "192.168.1.20" }
  assert.equal(remoteConnection(), false, "local Galaxy is plain http on port 8082")
  globalThis.location = { protocol: "https:", hostname: "galaxy.firestar.link" }
  assert.equal(remoteConnection(), true, "both remote entries are https")
  globalThis.StarPilotApp = { bluetooth: () => true }
  assert.equal(remoteConnection(), false, "Bluetooth keeps its own allowances")
  delete globalThis.StarPilotApp
  setRemoteConnection(false)
  assert.equal(remoteConnection(), false, "runtime.json overrides the scheme")
  setRemoteConnection(null)
  assert.equal(remoteConnection(), true)
  globalThis.location = { protocol: "http:" }
  setRemoteConnection(true)
  assert.equal(remoteConnection(), true)
  setRemoteConnection(null)
  globalThis.location = priorLocation
}

// runtime.json names the link once the catalog loads.
{
  const catalog = JSON.parse(readFileSync(new URL("../web/data/catalog.json", import.meta.url), "utf8"))
  const serve = runtime => async path => json(path.includes("catalog") ? catalog : runtime)
  await loadCatalog({ fetcher: serve({ schemaVersion: 1, monitor: "local", remote: true }) })
  assert.equal(remoteConnection(), true)
  const priorLocation = globalThis.location
  globalThis.location = { protocol: "https:" }
  await loadCatalog({ fetcher: serve({ schemaVersion: 1, monitor: "local" }) })
  assert.equal(remoteConnection(), false, "an https reverse proxy on the local listener is not a remote tunnel")
  globalThis.location = priorLocation
  setRemoteConnection(null)

  // Over a remote link startup retries quietly with backoff; locally one failure still reports at once.
  for (const remote of [false, true]) {
    let calls = 0
    const delays = []
    const fetcher = async path => {
      calls++
      if (calls <= 4) return json({ error: "Busy" }, 503)
      return json(path.includes("catalog") ? catalog : { schemaVersion: 1, monitor: "local" })
    }
    const later = (fn, ms) => { if (ms !== 8000) { delays.push(ms); queueMicrotask(fn) } return 0 }
    const loading = loadCatalog({ fetcher, later, cancel: () => {}, remote })
    if (remote) {
      const loaded = await loading
      assert.equal(loaded.mode, "local")
      assert.deepEqual(delays, [...REMOTE_RETRY_MS])
      assert.equal(calls, 6, "two failed attempts, then catalog and runtime")
    } else {
      await assert.rejects(loading, /Busy/)
      assert.deepEqual(delays, [])
      assert.equal(calls, 2)
    }
  }
  let failures = 0
  await assert.rejects(loadCatalog({ remote: true, fetcher: async () => { failures++; return json({ error: "Down" }, 503) },
    later: (fn, ms) => { if (ms !== 8000) queueMicrotask(fn); return 0 }, cancel: () => {} }), /Down/)
  assert.equal(failures, 2 * (REMOTE_RETRY_MS.length + 1), "the remote retries are bounded")
}

// A remote GET that never reached Galaxy is repeated once; a write, a timeout or Galaxy's own JSON error never is.
{
  const run = async (responses, { method, remote = true } = {}) => {
    const calls = [], pauses = []
    const fetcher = async (url, options) => {
      calls.push(options.method ?? "GET")
      const next = responses.shift()
      return typeof next === "function" ? next() : next
    }
    const later = (fn, ms) => { if (ms === RETRY_READ_MS) { pauses.push(ms); queueMicrotask(fn) } return 0 }
    const request = method ? { method, body: "{}" } : {}
    try {
      return { value: await requestJson("/api/example", { fetcher, later, cancel: () => {}, request, remote }), calls, pauses }
    } catch (error) {
      return { error, calls, pauses }
    }
  }
  for (const failure of [offline, html(404), html(502), html(504)]) {
    const result = await run([failure, json({ ok: 1 })])
    assert.deepEqual(result.value, { ok: 1 })
    assert.equal(result.calls.length, 2)
    assert.deepEqual(result.pauses, [RETRY_READ_MS])
  }
  const twice = await run([html(404), html(404)])
  assert.equal(twice.calls.length, 2, "only one repeat")
  assert.equal(twice.error.status, 404)
  const lost = await run([offline, offline])
  assert.ok(lost.error instanceof TypeError)
  assert.equal(lost.calls.length, 2)
  for (const failure of [json({ error: "Page unavailable" }, 404), html(500), html(403), json({ error: "Busy" }, 503)]) {
    const result = await run([failure, json({ ok: 1 })])
    assert.equal(result.calls.length, 1, `status ${failure.status} reached Galaxy or is not a proxy failure`)
    assert.ok(result.error)
  }
  assert.equal((await run([json({ error: "Page unavailable" }, 404)])).error.message, "Page unavailable")
  for (const method of ["POST", "post", "DELETE"]) {
    for (const failure of [offline, html(404)]) {
      const result = await run([failure, json({ ok: 1 })], { method })
      assert.equal(result.calls.length, 1, `${method} must never be sent twice`)
      assert.ok(result.error)
    }
  }
  const explicitGet = await run([html(404), json({ ok: 1 })], { method: "GET" })
  assert.equal(explicitGet.calls.length, 2)
  for (const failure of [offline, html(404)]) {
    const local = await run([failure, json({ ok: 1 })], { remote: false })
    assert.equal(local.calls.length, 1, "the local link keeps a single attempt")
  }

  // A request that timed out is not repeated.
  let expire, attempts = 0
  const slow = requestJson("/api/slow", { remote: true, timeout: 8000, later: (fn, ms) => { if (ms === 8000) expire = fn; return 0 }, cancel: () => {},
    fetcher: () => { attempts++; return new Promise(() => {}) } })
  expire()
  await assert.rejects(slow, /too long/)
  assert.equal(attempts, 1)

  // Canceling during the pause ends the request without a second attempt.
  const controller = new AbortController()
  let resume, sent = 0
  const canceled = requestJson("/api/example", { remote: true, request: { signal: controller.signal }, cancel: () => {},
    later: (fn, ms) => { if (ms === RETRY_READ_MS) resume = fn; return 0 }, fetcher: async () => { sent++; return html(404) } })
  await flush()
  assert.equal(typeof resume, "function")
  controller.abort()
  await assert.rejects(canceled, error => error.name === "AbortError")
  resume()
  await flush()
  assert.equal(sent, 1)

  // An abort that races the first failure is not retried either.
  const raced = new AbortController()
  let racedCalls = 0
  await assert.rejects(requestJson("/api/example", { remote: true, request: { signal: raced.signal }, later: () => 0, cancel: () => {},
    fetcher: async () => { racedCalls++; raced.abort(); throw new TypeError("Failed to fetch") } }), error => error.name === "AbortError")
  assert.equal(racedCalls, 1)
}

// The session check retries quietly over a remote link before reporting access as unavailable.
{
  const session = { state: "configured", authenticated: true, gatewayAccess: true }
  for (const remote of [false, true]) {
    setRemoteConnection(remote)
    const states = [], delays = []
    let calls = 0
    const auth = new LocalAuth({ publish: state => states.push(state),
      later: (fn, ms) => { delays.push(ms); queueMicrotask(fn) },
      fetcher: async () => ++calls <= 2 ? html(404) : json(session) })
    await auth.check()
    if (remote) {
      assert.equal(states.at(-1).status, "authenticated")
      assert.ok(!states.some(state => state.status === "unavailable"), "a retried failure is never shown")
      // The first check already repeats its GET after the proxy 404, so one quiet retry is enough here.
      assert.equal(calls, 3)
      assert.deepEqual(delays, [REMOTE_RETRY_MS[0]])
    } else {
      assert.equal(states.at(-1).status, "unavailable")
      assert.equal(states.at(-1).error, "Galaxy access could not be checked.")
      assert.equal(calls, 1)
      assert.deepEqual(delays, [])
    }
  }
  setRemoteConnection(true)
  const states = [], delays = []
  let calls = 0
  const down = new LocalAuth({ publish: state => states.push(state),
    later: (fn, ms) => { delays.push(ms); queueMicrotask(fn) }, fetcher: async () => { calls++; return json({}, 503) } })
  await down.check()
  assert.equal(calls, REMOTE_RETRY_MS.length + 1)
  assert.deepEqual(delays, [...REMOTE_RETRY_MS])
  assert.deepEqual(states, [{ status: "unavailable", error: "Galaxy access could not be checked.", localAccess: false }])

  // A sign-in or expiry during the pause ends the stale check.
  let resume
  const pausedStates = []
  const paused = new LocalAuth({ publish: state => pausedStates.push(state), later: fn => { resume = fn },
    fetcher: async () => json({}, 503) })
  const checking = paused.check()
  await flush()
  paused.expired()
  resume()
  await checking
  assert.ok(!pausedStates.some(state => state.status === "unavailable"))
  setRemoteConnection(null)
}

// A stuck link is reported after one read timeout, as on the local link, instead of waiting out every quiet retry.
{
  const catalog = JSON.parse(readFileSync(new URL("../web/data/catalog.json", import.meta.url), "utf8"))
  const clock = () => {
    let now = 0, nextId = 0
    const timers = new Map()
    const later = (fn, ms) => { timers.set(++nextId, { fn, at: now + ms }); return nextId }
    const cancel = id => { timers.delete(id) }
    // Runs timers in due order until the promise settles; returns the outcome and the virtual time it took.
    const settle = async promise => {
      let done = false, outcome
      promise.then(value => { done = true; outcome = { value } }, error => { done = true; outcome = { error } })
      for (;;) {
        await new Promise(resolve => setImmediate(resolve))
        if (done) return { ...outcome, elapsed: now }
        const [id, timer] = [...timers].sort((a, b) => a[1].at - b[1].at)[0] ?? []
        assert.ok(timer, "nothing left to wait for")
        timers.delete(id)
        now = timer.at
        timer.fn()
      }
    }
    return { later, cancel, settle }
  }
  const hang = () => new Promise(() => {})

  for (const remote of [false, true]) {
    const { later, cancel, settle } = clock()
    let reads = 0
    const result = await settle(loadCatalog({ remote, later, cancel, fetcher: () => { reads++; return hang() } }))
    assert.match(result.error?.message ?? "", /too long/)
    assert.equal(result.elapsed, 8000, `remote=${remote}: the catalog read times out once`)
    assert.equal(reads, 2, "catalog and runtime, each asked once")
  }

  // Proxy failures before the stall are still retried; the timeout then ends the retries.
  {
    const { later, cancel, settle } = clock()
    let reads = 0
    const result = await settle(loadCatalog({ remote: true, later, cancel,
      fetcher: async () => ++reads <= 4 ? html(404) : hang() }))
    assert.match(result.error?.message ?? "", /too long/)
    assert.equal(result.elapsed, RETRY_READ_MS + REMOTE_RETRY_MS[0] + 8000)
    assert.equal(reads, 6, "the second attempt's reads time out and no third attempt starts")
  }
  {
    const { later, cancel, settle } = clock()
    let reads = 0
    const result = await settle(loadCatalog({ remote: true, later, cancel,
      fetcher: async path => ++reads <= 2 ? hang() : json(path.includes("catalog") ? catalog : { schemaVersion: 1, monitor: "local" }) }))
    assert.ok(result.error, "the stalled first attempt is reported, not hidden behind a retry")
    assert.equal(reads, 2)
  }

  // The session check: the read's own timer runs on setTimeout, so the clock stands in for it here.
  const { setTimeout: priorSetTimeout, clearTimeout: priorClearTimeout } = globalThis
  try {
    for (const remote of [false, true]) {
      const { later, cancel, settle } = clock()
      globalThis.setTimeout = later
      globalThis.clearTimeout = cancel
      const states = []
      let calls = 0
      const auth = new LocalAuth({ publish: state => states.push(state), remote: () => remote, fetcher: () => { calls++; return hang() } })
      const result = await settle(auth.check())
      assert.equal(result.elapsed, 8000, `remote=${remote}: a stalled session check reports after one timeout`)
      assert.equal(calls, 1)
      assert.deepEqual(states, [{ status: "unavailable", error: "Galaxy access could not be checked.", localAccess: false }])
    }
  } finally {
    globalThis.setTimeout = priorSetTimeout
    globalThis.clearTimeout = priorClearTimeout
  }
}

// Lazy pages get longer to load their modules over a remote link.
assert.match(readFileSync(new URL("../web/js/app.js", import.meta.url), "utf8"), /timeout: remoteConnection\(\) \? 30000 : 10000,/)
console.log("Remote link detection, read retries and quiet startup retries passed")
