import assert from "node:assert/strict"
import { translateText, localizeDocument, startLocalization, localize, LANGUAGE_RECHECK_MS, LANGUAGE_RETRY_MS,
  REMOTE_LANGUAGE_RETRY_MAX_MS, REMOTE_LANGUAGE_TIMEOUT_MS } from "../web/js/localization.js"

assert.equal(translateText("  Home\n", { Home: "ホーム" }), "  ホーム\n")
assert.equal(translateText("SpeedLimitController", {}), "SpeedLimitController")
assert.equal(translateText("Save", { Save: "$&<text>" }), "$&<text>", "translations remain literal text")

const doc = { documentElement: {} }
class Element {
  constructor(tag, attrs = {}, children = []) {
    this.nodeType = 1; this.tag = tag; this.attrs = { ...attrs }; this.childNodes = children; this.ownerDocument = doc
    for (const child of children) child.parentElement = this
  }
  matches(selector) {
    return selector.split(",").some(value => value === "select[hidden]" ? this.tag === "select" && this.hasAttribute("hidden") : value === "option:not([value])" ? this.tag === "option" && !this.hasAttribute("value") : value.startsWith("[") ?
      value === "[translate=no]" ? this.attrs.translate === "no" : Object.hasOwn(this.attrs, value.slice(1, -1)) : this.tag === value)
  }
  closest(selector) { return this.matches(selector) || this.parentElement?.closest(selector) }
  hasAttribute(key) { return Object.hasOwn(this.attrs, key) }
  getAttribute(key) { return this.attrs[key] }
  setAttribute(key, value) { this.attrs[key] = value }
}
const text = value => ({ nodeType: 3, nodeValue: value })
const label = text("Home"), dynamic = text("Save"), technical = text("Save")
const input = new Element("input", { placeholder: "Search", value: "Home" })
const group = new Element("optgroup", { label: "Home" })
const root = new Element("main", {}, [new Element("button", { title: "Home" }, [label]),
  new Element("span", {}, [dynamic]), new Element("code", {}, [technical]), input,
  new Element("span", { translate: "no" }, [text("Save")]), group])
const records = new WeakMap()
localizeDocument(root, { language: "ja", messages: { Home: "ホーム", Save: "保存", Search: "検索" } }, records)
assert.equal(label.nodeValue, "ホーム")
assert.equal(input.attrs.placeholder, "検索")
assert.equal(input.attrs.value, "Home")
assert.equal(group.attrs.label, "ホーム", "optgroup labels are visible headings")
assert.equal(technical.nodeValue, "Save")
assert.equal(doc.documentElement.lang, "ja")
dynamic.nodeValue = "Home" // Vue changed the source while another language was active.
localizeDocument(root, { language: "fr", messages: { Home: "Accueil", Save: "Enregistrer", Search: "Rechercher" } }, records)
assert.equal(label.nodeValue, "Accueil")
assert.equal(dynamic.nodeValue, "Accueil")
localizeDocument(root, { language: "en", messages: {} }, records)
assert.equal(label.nodeValue, "Home")
assert.equal(dynamic.nodeValue, "Home")
assert.equal(input.attrs.placeholder, "Search")
assert.equal(root.childNodes[0].attrs.title, "Home")

const dynamicMessages = { "{} drives": "{} trayectos", "Saved {count} items for {name}": "Para {name}: {count} elementos guardados",
  "Preparing {} ({}%)": "Preparando {} ({}%)" }
assert.equal(translateText("3 drives", dynamicMessages), "3 trayectos")
assert.equal(translateText("Saved 12 items for Dom", dynamicMessages), "Para Dom: 12 elementos guardados")
assert.equal(translateText("Preparing Alpha (23%)", dynamicMessages), "Preparando Alpha (23%)")
assert.equal(translateText("Some unknown diagnostic", dynamicMessages), "Some unknown diagnostic")

assert.equal(translateText('Expires in 1 day', {'{} day':'{}일','Expires in {} day{}':'{}일{} 후 만료'}), '1일 후 만료')
assert.equal(translateText('1 minute Left', {'{} minute{} Left':'{}분{} 남음'}), '1분 남음')

const implicitText = text("Save"), explicitText = text("Save")
const selectRoot = new Element("select", {}, [new Element("option", {}, [implicitText]),
  new Element("option", {value:"saved-id"}, [explicitText])])
localizeDocument(selectRoot, {language:"ja",messages:{Save:"保存"}})
assert.equal(implicitText.nodeValue,"Save","implicit option values must remain unchanged")
assert.equal(explicitText.nodeValue,"保存")
assert.equal(selectRoot.childNodes[1].attrs.value,"saved-id")
assert.equal(translateText("Switch to light mode", {"{} to {}":"{}から{}へ"}), "Switch to light mode")

const hiddenText = text("Save")
const hiddenNative = new Element("select", {hidden:""}, [new Element("option", {value:"saved-id"}, [hiddenText])])
localizeDocument(hiddenNative, {language:"ja",messages:{Save:"保存"}})
assert.equal(hiddenText.nodeValue,"Save","GalaxySelect must retain canonical hidden option labels for sync()")
assert.equal(translateText('Reset Language to default', {Language:'Sprache','Reset {label} to default':'{label} zurücksetzen'}),'Sprache zurücksetzen')

{
  // Same rules as display_translation.py: case variants, composed descriptions, and short templates kept off prose.
  const cased = { "Aggressive personality": "Agresivo", galaxy: "galaxy" }
  assert.equal(translateText("Aggressive Personality", cased), "Agresivo")
  assert.equal(translateText("Galaxy", cased), "Galaxy", "a name kept as written is not re-cased")
  const described = { "Pauses steering below this speed.": "Pausa la dirección.", "Zero disables it.": "Cero lo desactiva.",
    "Changes apply on the next drive.": "Se aplica en el próximo trayecto.",
    "Pauses steering below this speed. Zero disables it.": "Pausa la dirección por debajo; cero la desactiva." }
  assert.equal(translateText("Pauses steering below this speed. Zero disables it. Changes apply on the next drive.", described),
    "Pausa la dirección por debajo; cero la desactiva. Se aplica en el próximo trayecto.")
  assert.equal(translateText("Pauses steering below this speed. Unknown sentence.", described), "Pauses steering below this speed. Unknown sentence.")
  const chinese = { "Zero disables it.": "设为零即可关闭。", "Changes apply on the next drive.": "下次行程生效。" }
  assert.equal(translateText("Zero disables it. Changes apply on the next drive.", chinese), "设为零即可关闭。下次行程生效。")
  const short = { "{} to {} {}": "{} 至 {} {}", "{} to {}": "{} 至 {}", "Step: {}": "步长：{}", "{} minute{}": "{} min{}",
    "Requests {} {} this speed {}.": "请求 {}：车速{}此速度且{}。" }
  assert.equal(translateText("-20 to 20 ft", short), "-20 至 20 ft")
  assert.equal(translateText("1 to 10", short), "1 至 10")
  assert.equal(translateText("Step: 0.5", short), "步长：0.5")
  assert.equal(translateText("5 minutes", short), "5 mins")
  for (const prose of ["Turn left to 3rd street", "Speed 0 to 10", "Turns off the screen after this many minutes without a touch.",
    "Requests End. Next {} {} this speed now."]) assert.equal(translateText(prose, short), prose)
}

{
  // Poll the language once a minute after a confirmed load; retry quickly only while it cannot be read.
  const delays = [], pending = [], listeners = {}
  const realSetTimeout = globalThis.setTimeout, realClearTimeout = globalThis.clearTimeout
  globalThis.MutationObserver = class { observe() {} disconnect() {} }
  globalThis.setTimeout = (fn, ms) => { if (ms === LANGUAGE_RETRY_MS || ms === LANGUAGE_RECHECK_MS) { delays.push(ms); pending.push(fn); return pending.length } return realSetTimeout(fn, ms) }
  globalThis.clearTimeout = id => { if (typeof id !== "number" || id > 1000) realClearTimeout(id) }
  const visibility = { visibilityState: "visible", addEventListener: (name, fn) => { listeners[name] = fn }, removeEventListener: name => { delete listeners[name] } }
  globalThis.document = visibility
  const responses = [true, true, false]
  let calls = 0
  const fetcher = async () => {
    calls++
    if (!responses.shift()) throw new Error("offline")
    return new Response(JSON.stringify({ language: "en", messages: {} }), { status: 200, headers: { "Content-Type": "application/json" } })
  }
  const root = new Element("main", {}, [text("Home")])
  const settle = () => new Promise(resolve => realSetTimeout(resolve, 20))
  const stop = startLocalization(root, fetcher)
  await settle()
  assert.deepEqual(delays, [LANGUAGE_RECHECK_MS], "a confirmed language is rechecked once a minute, not every 2 s")
  listeners.visibilitychange()
  await settle()
  assert.equal(calls, 2, "showing the tab again rechecks at once")
  assert.equal(delays.at(-1), LANGUAGE_RECHECK_MS)
  pending.at(-1)()
  await settle()
  assert.equal(calls, 3)
  assert.equal(delays.at(-1), LANGUAGE_RETRY_MS, "an unreadable language retries quickly")
  stop()
  assert.equal(listeners.visibilitychange, undefined)
  globalThis.setTimeout = realSetTimeout; globalThis.clearTimeout = realClearTimeout
  delete globalThis.document; delete globalThis.MutationObserver
}

{
  // A remote tunnel allows the catalog 20 s and backs off 2 s → 30 s while it cannot be read; Wi-Fi keeps 4 s and 2 s.
  assert.equal(REMOTE_LANGUAGE_TIMEOUT_MS, 20000)
  assert.equal(REMOTE_LANGUAGE_RETRY_MAX_MS, 30000)
  const realSetTimeout = globalThis.setTimeout, realClearTimeout = globalThis.clearTimeout
  globalThis.MutationObserver = class { observe() {} disconnect() {} }
  const settle = () => new Promise(resolve => realSetTimeout(resolve, 20))
  for (const remote of [false, true]) {
    const delays = [], deadlines = [], pending = []
    globalThis.setTimeout = (fn, ms) => {
      if (fn.name !== "refresh") { deadlines.push(ms); return 5000 + deadlines.length }
      delays.push(ms); pending.push(fn); return pending.length
    }
    globalThis.clearTimeout = () => {}
    const outcomes = [false, false, false, false, false, false, true, false]
    let calls = 0
    const fetcher = async () => {
      calls++
      if (!outcomes.shift()) throw new TypeError("Failed to fetch")
      return new Response(JSON.stringify({ language: "en", messages: {} }), { status: 200, headers: { "Content-Type": "application/json" } })
    }
    const stop = startLocalization(new Element("main", {}, [text("Home")]), fetcher, { remote: () => remote })
    await settle()
    for (let retry = 0; retry < 7; retry++) { pending.at(-1)(); await settle() }
    stop()
    globalThis.setTimeout = realSetTimeout; globalThis.clearTimeout = realClearTimeout
    assert.equal(calls, 8)
    assert.deepEqual(deadlines, Array(8).fill(remote ? REMOTE_LANGUAGE_TIMEOUT_MS : 4000))
    assert.deepEqual(delays, remote ? [2000, 4000, 8000, 16000, 30000, 30000, LANGUAGE_RECHECK_MS, 2000] :
      [2000, 2000, 2000, 2000, 2000, 2000, LANGUAGE_RECHECK_MS, 2000], "a confirmed language resets the backoff")
  }
  delete globalThis.MutationObserver
}

{
  // Native confirm() text follows the last confirmed catalog, including its templates.
  const realSetTimeout = globalThis.setTimeout
  globalThis.MutationObserver = class { observe() {} disconnect() {} }
  assert.equal(localize("Unpair from Galaxy?"), "Unpair from Galaxy?", "English until a catalog loads")
  const fetcher = async () => new Response(JSON.stringify({ language: "zh-CHS", messages: {
    "Unpair from Galaxy?": "要取消与 Galaxy 的配对吗？", "Delete all {} and their saved artifacts?": "要删除全部 {} 及其保存的文件吗？" } }),
    { status: 200, headers: { "Content-Type": "application/json" } })
  const stop = startLocalization(new Element("main", {}, [text("Home")]), fetcher)
  await new Promise(resolve => realSetTimeout(resolve, 20))
  stop()
  assert.equal(localize("Unpair from Galaxy?"), "要取消与 Galaxy 的配对吗？")
  assert.equal(localize("Delete all 3 drives and their saved artifacts?"), "要删除全部 3 drives 及其保存的文件吗？")
  assert.equal(localize(undefined), undefined)
  delete globalThis.MutationObserver
}

{
  // Text Vue inserts while a pass is pending must not be lost when apply() disconnects the observer.
  const realSetTimeout = globalThis.setTimeout
  const late = text("Save"), host = new Element("section", {}, [late])
  host.isConnected = true
  let queued = []
  globalThis.MutationObserver = class { observe() {} disconnect() { queued = [] } takeRecords() { const records = queued; queued = []; return records } }
  const fetcher = async () => {
    queued = [{ target: host }]
    return new Response(JSON.stringify({ language: "ja", messages: { Save: "保存" } }), { status: 200, headers: { "Content-Type": "application/json" } })
  }
  const stop = startLocalization(new Element("main", {}, [text("Home")]), fetcher)
  await new Promise(resolve => realSetTimeout(resolve, 20))
  stop()
  assert.equal(late.nodeValue, "保存")
  delete globalThis.MutationObserver
}

{
  // Galaxy answers a recheck of an unchanged language without its catalog: that confirms the language, it is not a failure.
  const delays = [], pending = []
  const realSetTimeout = globalThis.setTimeout, realClearTimeout = globalThis.clearTimeout
  globalThis.MutationObserver = class { observe() {} disconnect() {} }
  globalThis.setTimeout = (fn, ms) => { if (fn.name === "refresh") { delays.push(ms); pending.push(fn); return pending.length } return 5000 }
  globalThis.clearTimeout = () => {}
  const replies = [{ language: "en" }, { language: "zh-CHS", messages: { Home: "首页" } }, { language: "zh-CHS" }, { language: "ja" }]
  const asked = []
  const fetcher = async url => {
    asked.push(new URL(url, "http://comma.local").searchParams.get("language"))
    return new Response(JSON.stringify(replies.shift()), { status: 200, headers: { "Content-Type": "application/json" } })
  }
  const home = text("Home")
  const stop = startLocalization(new Element("main", {}, [home]), fetcher)
  const settle = () => new Promise(resolve => realSetTimeout(resolve, 20))
  await settle()
  for (let recheck = 0; recheck < 3; recheck++) { pending.at(-1)(); await settle() }
  stop()
  globalThis.setTimeout = realSetTimeout; globalThis.clearTimeout = realClearTimeout
  delete globalThis.MutationObserver
  assert.deepEqual(asked, ["en", "en", "zh-CHS", "zh-CHS"])
  assert.equal(home.nodeValue, "首页")
  assert.deepEqual(delays, [LANGUAGE_RECHECK_MS, LANGUAGE_RECHECK_MS, LANGUAGE_RECHECK_MS, LANGUAGE_RETRY_MS],
    "an unchanged language waits a minute; a new language without its catalog is retried")
}
