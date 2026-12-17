import { remoteConnection, requestJson } from "./startup.js"
import { ref } from "../vendor/vue/vue.esm-browser.js"

const language = ref(undefined)
const setDisplayLanguage = value => { language.value = value }
export const displayLocale = () => ({"zh-CHS":"zh-Hans","zh-CHT":"zh-Hant"}[language.value] || language.value)

// Translate presentation only: Vue's values, requests and technical identifiers stay in English.
// "label" covers <optgroup label>, which browsers render as a visible group heading.
const ATTRIBUTES = ["title", "aria-label", "placeholder", "alt", "label"]
const PROTECTED = "script,style,code,pre,textarea,input,select[hidden],option:not([value]),[contenteditable],[translate=no]"

const compiled = new WeakMap()
const escapeRegex = text => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")
const tokens = text => [...text.matchAll(/\{([^{}]*)\}/g)]
const STOPS = new Set(["to", "of", "in", "on", "at", "by", "for", "or", "and", "a", "the"])
// A number with an optional short unit ("-20", "0.3 mi", "50%"): the leading values of a stop-word-only template.
const NUMERIC = /^[-+−]?(?:\d[\d.,:]*|[.,]\d+)(?:\s?[^\s\d]{1,6})?$/u
const SENTENCE_BREAK = /[.!?…]\s+\S/
const CJK_END = /[　-〿぀-ヿ㐀-鿿＀-￯]$/
const CJK_START = /^[　-〿぀-ヿ㐀-鿿＀-￯]/
// A full-width stop already spaces the next sentence, even when that one stays in English.
const CJK_STOP = /[\u3002\uff01\uff1f\uff1b\uff1a]$/
const MAX_SENTENCES = 16

function templates(messages) {
  if (compiled.has(messages)) return compiled.get(messages)
  const result = [], folded = new Map()
  for (const [source, translated] of Object.entries(messages)) {
    const fields = tokens(source), target = tokens(translated)
    if (!fields.length) {
      // Umbra lower-cases labels and Galaxy composes title-case ones: whole strings also match case-insensitively.
      // A name the catalog keeps as written ("galaxy" -> "galaxy") must not re-case another spelling of it.
      const key = source.toLowerCase()
      if (translated && translated.toLowerCase() !== key && !folded.has(key)) folded.set(key, translated)
      continue
    }
    if (fields.length !== target.length) continue
    let offset = 0, pattern = "^"
    const keys = fields.map((field, index) => field[1].split(/[!:]/, 1)[0] || String(index))
    // A field glued to a word ("day{}") only takes a plural or punctuation suffix.
    const glued = fields.map(field => /[A-Za-z]$/.test(source.slice(0, field.index)))
    // Literal length after each field: locates every value inside the matched text.
    const after = fields.map((field, index) => (fields[index + 1]?.index ?? source.length) - field.index - field[0].length)
    for (const field of fields) {
      pattern += escapeRegex(source.slice(offset, field.index)) + "([^\\n]*?)"
      offset = field.index + field[0].length
    }
    pattern += escapeRegex(source.slice(offset)) + "$"
    const literal = source.replace(/\{[^{}]*\}/g, "").toLowerCase()
    const generic = !(literal.match(/[a-z]+/g) || []).some(word => !STOPS.has(word))
    result.push({ generic, glued, after, specificity: source.length - fields.reduce((sum, field) => sum + field[0].length, 0),
      prefix: source.slice(0, fields[0].index), pattern: new RegExp(pattern), keys, translated })
  }
  result.sort((a, b) => b.specificity - a.specificity || a.keys.length - b.keys.length)
  const entry = { list: result, folded, sentences: new Map() }
  compiled.set(messages, entry)
  return entry
}

// Keep a template from swallowing prose: values are short dynamic parts, never further sentences.
function fits(template, values, text) {
  if (template.generic && (!values.some(value => /\d/.test(value)) || !values.slice(0, -1).every(value => NUMERIC.test(value.trim())))) return false
  let start = template.prefix.length
  return values.every((value, index) => {
    if (template.glued[index] && !/^\S{0,3}$/.test(value)) return false
    // No sentence may end inside a value, even where the template's own text starts the next one.
    const found = SENTENCE_BREAK.exec(text.slice(start))
    if (found && found.index < value.length) return false
    start += value.length + template.after[index]
    return true
  })
}

function translateWhole(text, messages) {
  if (Object.hasOwn(messages, text)) return messages[text]
  const { list, folded } = templates(messages)
  if (folded.has(text.toLowerCase())) return folded.get(text.toLowerCase())
  if (text.length > 1024) return text
  for (const template of list) {
    if (!text.startsWith(template.prefix)) continue
    const matched = template.pattern.exec(text)
    if (!matched || !fits(template, matched.slice(1), text)) continue
    const values = Object.fromEntries(template.keys.map((key, index) => [key, matched[index + 1]]))
    if (Object.hasOwn(values, "label")) {
      if (Object.hasOwn(messages, values.label)) values.label = messages[values.label]
      else if (folded.has(values.label.toLowerCase())) values.label = folded.get(values.label.toLowerCase())
    }
    let auto = 0
    return template.translated.replace(/\{([^{}]*)\}/g, (token, field) => {
      const key = field.split(/[!:]/, 1)[0] || String(auto++)
      return Object.hasOwn(values, key) ? values[key] : token
    })
  }
  return text
}

// Composed descriptions join catalog sentences: translate the fewest whole runs that cover every sentence.
function translateSentences(text, messages) {
  const cache = templates(messages).sentences
  if (cache.has(text)) return cache.get(text)
  const spans = []
  let start = 0
  for (const match of text.matchAll(/[.!?](\s+)(?=\S)/g)) {
    spans.push([start, match.index + 1])
    start = match.index + match[0].length
  }
  spans.push([start, text.length])
  let result = text
  if (spans.length > 1 && spans.length <= MAX_SENTENCES) {
    const memo = new Map()
    const solve = first => {
      if (first === spans.length) return []
      if (memo.has(first)) return memo.get(first)
      memo.set(first, null)
      for (let last = spans.length; last > first; last--) {
        if (first === 0 && last === spans.length) continue
        const chunk = text.slice(spans[first][0], spans[last - 1][1])
        const translated = translateWhole(chunk, messages)
        const rest = translated !== chunk ? solve(last) : null
        if (rest) {
          memo.set(first, [[translated, last], ...rest])
          break
        }
      }
      return memo.get(first)
    }
    const pieces = solve(0)
    if (pieces) {
      result = ""
      pieces.forEach(([translated], index) => {
        if (index) {
          const boundary = pieces[index - 1][1]
          const separator = text.slice(spans[boundary - 1][1], spans[boundary][0])
          result += CJK_STOP.test(result) || (CJK_END.test(result) && CJK_START.test(translated)) ? "" : separator
        }
        result += translated
      })
    }
  }
  if (cache.size >= 2048) cache.clear()
  cache.set(text, result)
  return result
}

// Native dialogs (window.confirm) never reach the DOM pass; translate their text with the last confirmed catalog.
let activeMessages = {}
export const localize = text => typeof text === "string" ? translateText(text, activeMessages) : text

export function translateText(source, messages) {
  const text = source.trim()
  let translated = translateWhole(text, messages)
  if (translated === text && /\n|\s+·\s+/.test(text)) {
    translated = text.split(/(\n|\s+·\s+)/).map((part, index) => index % 2 === 0 ? translateText(part, messages) : part).join("")
  }
  if (translated === text) translated = translateSentences(text, messages)
  return translated !== text ? source.replace(text, () => translated) : source
}

export function localizeDocument(root, { language, messages }, records = new WeakMap()) {
  function translate(node, key, source, write) {
    const saved = records.get(node) || {}
    const prior = saved[key]
    const original = prior && prior.output === source ? prior.source : source
    const output = translateText(original, messages)
    saved[key] = { source: original, output }
    records.set(node, saved)
    if (output !== source) write(output)
  }
  function visit(node) {
    if (node.nodeType === 3) {
      if (!node.parentElement?.closest(PROTECTED)) translate(node, "text", node.nodeValue, value => { node.nodeValue = value })
      return
    }
    if (node.nodeType !== 1 || node.matches("script,style,code,pre,[translate=no],[contenteditable]")) return
    for (const key of ATTRIBUTES) {
      if (node.hasAttribute(key)) translate(node, key, node.getAttribute(key), value => node.setAttribute(key, value))
    }
    if (!node.matches(PROTECTED)) for (const child of node.childNodes) visit(child)
  }
  visit(root)
  root.ownerDocument.documentElement.lang = language
  setDisplayLanguage(language)
  return records
}

// Recheck the language each minute and when shown; retry quickly only while it cannot be read.
export const LANGUAGE_RECHECK_MS = 60000
export const LANGUAGE_RETRY_MS = 2000
// A full catalog can take many seconds through a remote tunnel: allow it that, and back off instead of fetching it every 2 s.
export const REMOTE_LANGUAGE_TIMEOUT_MS = 20000
export const REMOTE_LANGUAGE_RETRY_MAX_MS = 30000

export function startLocalization(root = document.body, fetcher = fetch, { remote = remoteConnection } = {}) {
  let state = { language: "en", messages: {} }, stopped = false, timer, scheduled = false, generation = 0, request, failures = 0
  const records = new WeakMap()
  const dirty = new Set()
  const observer = new MutationObserver(mutations => {
    for (const mutation of mutations) dirty.add(mutation.target)
    if (scheduled) return
    scheduled = true
    queueMicrotask(() => {
      scheduled = false
      const changed = [...dirty].filter(node => node.isConnected)
      dirty.clear()
      if (!stopped) apply(changed)
    })
  })
  function apply(nodes = [root]) {
    // disconnect() drops queued records: keep their targets, or text Vue inserted meanwhile stays untranslated.
    const pending = (observer.takeRecords?.() || []).map(record => record.target).filter(node => node.isConnected)
    observer.disconnect()
    for (const node of new Set([...nodes, ...pending])) localizeDocument(node, state, records)
    observer.observe(root, { subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ATTRIBUTES })
  }
  async function refresh() {
    clearTimeout(timer)
    request?.abort()
    const current = ++generation
    request = new AbortController()
    const far = remote()
    let delay = far ? Math.min(REMOTE_LANGUAGE_RETRY_MAX_MS, LANGUAGE_RETRY_MS * 2 ** failures) : LANGUAGE_RETRY_MS
    try {
      const next = await requestJson(`./api/localization?language=${encodeURIComponent(state.language)}`,
        { fetcher, timeout: far ? REMOTE_LANGUAGE_TIMEOUT_MS : 4000, request: { signal: request.signal } })
      if (!stopped && current === generation && typeof next.language === "string") {
        if (next.messages && typeof next.messages === "object") {
          state = next
          activeMessages = next.messages
          apply()
          delay = LANGUAGE_RECHECK_MS
        } else if (next.language === state.language) delay = LANGUAGE_RECHECK_MS // Galaxy sends no catalog for an unchanged language.
      }
    } catch { /* Keep the last confirmed language during connection loss. */ }
    if (!stopped && current === generation) {
      failures = delay === LANGUAGE_RECHECK_MS ? 0 : failures + 1
      timer = setTimeout(refresh, delay)
    }
  }
  function shown() {
    if (globalThis.document?.visibilityState === "visible") refresh()
  }
  apply()
  globalThis.addEventListener?.("galaxy-language-changed", refresh)
  globalThis.document?.addEventListener?.("visibilitychange", shown)
  refresh()
  return () => {
    stopped = true; generation++; request?.abort(); clearTimeout(timer); observer.disconnect()
    globalThis.removeEventListener?.("galaxy-language-changed", refresh)
    globalThis.document?.removeEventListener?.("visibilitychange", shown)
  }
}
