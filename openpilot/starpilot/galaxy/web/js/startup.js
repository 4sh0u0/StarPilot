const BOOT_RETRY_KEY = "galaxy-boot-retried"

// Remote links (the Firestar gateway through frp to port 8084, or a Cloudflare tunnel to 8085) add 0.5–1.5 s to each
// request and now and then stall for seconds. runtime.json names the link once it loads. Until then the page's scheme
// decides: Galaxy on the local network is plain http://<comma>:8082 (or galaxy.local), and both remote entries are
// served only over https. Bluetooth keeps its own, wider allowances, so it never counts as remote.
let remoteRuntime = null
export function remoteConnection() {
  if (globalThis.StarPilotApp?.bluetooth?.() === true) return false
  return remoteRuntime ?? globalThis.location?.protocol === "https:"
}
// true or false once runtime.json has answered; null returns to the scheme-based guess.
export function setRemoteConnection(remote) { remoteRuntime = typeof remote === "boolean" ? remote : null }

// Quiet retries before a remote startup read reports a failure.
export const REMOTE_RETRY_MS = Object.freeze([1000, 3000])
export const RETRY_READ_MS = 500

export function claimBootRetry(storage) {
  try {
    storage ??= globalThis.sessionStorage
    if (storage.getItem(BOOT_RETRY_KEY)) return false
    storage.setItem(BOOT_RETRY_KEY, "1")
    return true
  } catch { return false }
}

export function clearBootRetry(storage) {
  try { (storage ?? globalThis.sessionStorage).removeItem(BOOT_RETRY_KEY) } catch {}
}

const canceled = () => Object.assign(new Error("Request canceled"), { name: "AbortError" })

export function pause(ms, { later = (fn, delay) => setTimeout(fn, delay), signal } = {}) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) { reject(canceled()); return }
    const stop = () => reject(canceled())
    signal?.addEventListener("abort", stop, { once: true })
    later(() => { signal?.removeEventListener("abort", stop); resolve() }, ms)
  })
}

// frps answers any back-end hiccup with an HTML 404 page, and Cloudflare sends HTML 502/504 pages; Galaxy's own errors are JSON.
const PROXY_FAILURES = new Set([404, 502, 504])
const proxyFailure = response => PROXY_FAILURES.has(response.status) && !/json/i.test(response.headers?.get?.("content-type") ?? "")

async function requestOnce(url, { fetcher = (...args) => fetch(...args), timeout = 8000,
  later = (fn, ms) => setTimeout(fn, ms), cancel = id => clearTimeout(id), request = {}, withResponse = false } = {}, retryable = false) {
  if (globalThis.StarPilotApp?.bluetooth?.()) timeout = Math.max(timeout, 120000)
  const controller = new AbortController()
  let timer
  let rejectCanceled
  const abort = () => { controller.abort(); rejectCanceled?.(canceled()) }
  request.signal?.addEventListener("abort", abort, { once: true })
  try {
    return await Promise.race([
      new Promise((_, reject) => { rejectCanceled = reject; if (request.signal?.aborted) abort() }),
      (async () => {
        let response
        try {
          response = await fetcher(url, { ...request, cache: "no-store", credentials: "same-origin", signal: controller.signal })
        } catch (error) {
          if (retryable && error instanceof TypeError) error.retryRead = true
          throw error
        }
        if (retryable && !response.ok && proxyFailure(response)) {
          throw Object.assign(new Error("Galaxy could not be reached"), { status: response.status, retryRead: true })
        }
        if (!response.ok && !withResponse) {
          const body = await response.json?.().catch(() => null)
          const error = new Error(typeof body?.error === "string" ? body.error : "Galaxy could not be reached")
          error.status = response.status
          error.code = body?.code
          throw error
        }
        const data = await response.json()
        return withResponse ? { response, data } : data
      })(),
      new Promise((_, reject) => {
        timer = later(() => { controller.abort(); reject(Object.assign(new Error("Galaxy took too long to respond"), { name: "TimeoutError" })) }, timeout)
      }),
    ])
  } finally {
    request.signal?.removeEventListener("abort", abort)
    cancel(timer)
    controller.abort()
  }
}

// A remote read that never reached Galaxy (a dropped connection, or a proxy's HTML error page) is tried once more after
// a short pause. Timeouts are not repeated, and nothing but GET ever is: a write must not run twice.
export async function requestJson(url, options = {}) {
  const { request = {}, later, remote = remoteConnection() } = options
  if (!remote || (request.method ?? "GET").toUpperCase() !== "GET") return requestOnce(url, options)
  try {
    return await requestOnce(url, options, true)
  } catch (error) {
    if (!error?.retryRead || request.signal?.aborted) throw error
  }
  await pause(RETRY_READ_MS, { later, signal: request.signal })
  return requestOnce(url, options)
}

const validTool = (tool, root = false) => typeof tool?.path === "string" && tool.path.startsWith("/") &&
  typeof tool.name === "string" && typeof tool.icon === "string" && typeof tool.description === "string" &&
  (root ? ["always", "partial-preview", "local-only", "unavailable"].includes(tool.availability) :
    tool.availability === undefined || ["always", "partial-preview", "local-only", "unavailable"].includes(tool.availability)) &&
  (tool.visibility === undefined || tool.visibility === "authenticated") &&
  (tool.tab === undefined || typeof tool.tab === "string") &&
  (tool.sampleDescription === undefined || typeof tool.sampleDescription === "string") &&
  (tool.children === undefined || Array.isArray(tool.children) && tool.children.every(child => validTool(child)))

async function readCatalog(options) {
  const [catalog, runtime] = await Promise.all([
    requestJson("./data/catalog.json", options), requestJson("./data/runtime.json", options),
  ])
  if (runtime?.schemaVersion !== 1 || !["sample", "local"].includes(runtime.monitor)) throw new Error("Invalid Galaxy runtime")
  if (catalog?.mode !== "offline-preview" || !Array.isArray(catalog.tools) || !catalog.tools.every(tool => validTool(tool, true))) {
    throw new Error("Invalid Galaxy catalog")
  }
  setRemoteConnection(runtime.remote === true)
  return { tools: catalog.tools.slice().sort((a, b) => a.name.localeCompare(b.name)), mode: runtime.monitor,
    instance: typeof runtime.instance === "string" ? runtime.instance : null }
}

// Over a remote link a lost reply is routine: ask again, with backoff, before startup shows an error. A read that timed
// out has already waited its full allowance on a stuck link, so it is reported at once and the app's reconnect takes over.
export async function loadCatalog(options = {}) {
  const { later, remote = remoteConnection() } = options
  const retries = remote ? REMOTE_RETRY_MS : []
  for (let attempt = 0; ; attempt++) {
    try {
      return await readCatalog(options)
    } catch (error) {
      if (attempt >= retries.length || error?.name === "TimeoutError") throw error
    }
    await pause(retries[attempt], { later })
  }
}
