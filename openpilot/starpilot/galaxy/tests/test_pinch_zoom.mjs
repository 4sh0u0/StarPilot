// iPhone zooms the page in when a field under 16px takes focus and never zooms back out on its own,
// so Galaxy must (1) keep every text field at 16px or more and (2) never take pinch-zoom away
// from the page, or a zoomed page cannot be zoomed back out.
import assert from "node:assert/strict"
import { readFileSync, readdirSync } from "node:fs"
import { DraftGesture, installPageZoomState, pageZoomed, ZOOMED_CLASS } from "../web/js/page-zoom.js"
import { OnroadLayoutPage } from "../web/js/onroad-layout.js"

const web = new URL("../web/", import.meta.url)
const read = (path) => readFileSync(new URL(path, web), "utf8")
const css = Object.fromEntries(readdirSync(new URL("css/", web)).filter(name => name.endsWith(".css"))
  .map(name => [name, read(`css/${name}`).replace(/\/\*[\s\S]*?\*\//g, "")]))
const rules = Object.entries(css).flatMap(([file, text]) =>
  [...text.matchAll(/([^{}]+)\{([^{}]*)\}/g)].map(([, selector, body]) => ({ file, selector: selector.trim(), body })))

// The viewport never caps user zoom.
const viewport = read("index.html").match(/<meta name="viewport" content="([^"]+)"/)[1]
assert.doesNotMatch(viewport, /maximum-scale|minimum-scale|user-scalable/, "viewport meta must leave pinch-zoom to the user")

// html/body must keep both page scrolling and pinch-zoom: pan-x pan-y there blocked pinch-zoom everywhere.
const rootRules = rules.filter(rule => rule.selector.split(",").some(part => /^(html|body|:root)\b/.test(part.trim())))
assert.ok(rootRules.length, "html/body base rule exists")
for (const rule of rootRules) {
  const value = rule.body.match(/touch-action\s*:\s*([^;]+)/)?.[1].trim()
  assert.ok(!value || ["auto", "manipulation"].includes(value) || /pan-x/.test(value) && /pan-y/.test(value) && /pinch-zoom/.test(value),
    `${rule.file} ${rule.selector} must not take pinch-zoom or scrolling away from the page (touch-action: ${value})`)
}

// Scrolling areas keep pinch-zoom; only small handles and gesture canvases may use none.
for (const rule of rules) {
  for (const [, value] of rule.body.matchAll(/touch-action\s*:\s*([^;]+)/g)) {
    if (/\bpan-[xy]\b/.test(value)) assert.match(value, /pinch-zoom/, `${rule.file} ${rule.selector}: pan-only touch-action blocks pinch-zoom`)
  }
}

// Gesture canvases that can fill the screen hand pinch back to the browser once the page is zoomed.
const zoomed = rules.find(rule => rule.selector.startsWith(`html.${ZOOMED_CLASS}`))
assert.ok(zoomed, "zoomed-page fallback rule exists")
for (const canvas of [".gx-navigation-map canvas", ".gx-offline-roads__map canvas"]) assert.ok(zoomed.selector.includes(canvas), canvas)
assert.match(zoomed.body, /touch-action\s*:\s*manipulation/)
// The camera region and crop canvases only handle one finger, so they leave pinch to the page at any zoom.
assert.match(rules.find(rule => rule.selector === ".gx-vasm__canvas").body, /touch-action:\s*pinch-zoom/)
assert.match(read("js/app.js"), /installPageZoomState\(\)/)

// Every focusable text field carries a class with a 16px floor.
const floors = { "gx-field": "galaxy.css", "gx-search": "galaxy.css", "gx-model-search": "galaxy.css" }
for (const [name, file] of Object.entries(floors)) {
  const rule = rules.find(rule => rule.file === file && rule.selector === `.${name}`)
  assert.match(rule?.body || "", /font-size\s*:\s*max\(16px/, `.${name} keeps a 16px floor`)
}
const nonText = /type="(checkbox|radio|range|color|file|hidden|button|submit|reset|image)"/
let fields = 0
for (const name of readdirSync(new URL("js/", web)).filter(name => name.endsWith(".js"))) {
  for (const [tag] of read(`js/${name}`).matchAll(/<(input|select|textarea)\b(?:[^>"']|"[^"]*"|'[^']*')*>/g)) {
    if (nonText.test(tag) || /\bhidden\b/.test(tag) && /tabindex="-1"/.test(tag)) continue
    if (tag.includes('id="navigation-search"')) continue // inside .gx-navigation__field, floored in galaxy.css
    if (name === "zerog.js" && /v-model="(search|filter|sourceFilter)"/.test(tag)) continue // inside .zg-search, floored in galaxy.css
    fields++
    const classes = tag.match(/(?<![:\w-])class="([^"]*)"/)?.[1].split(/\s+/) || []
    assert.ok(classes.some(name => name in floors), `${name}: ${tag.slice(0, 120)} needs a 16px field class`)
  }
}
assert.ok(fields > 40, `scanned ${fields} text fields`)
assert.match(css["galaxy.css"], /\.gx-navigation__field input\s*\{[^}]*font-size:\s*max\(16px/)
assert.match(css["galaxy.css"], /\.zg-search input,\.zg-search select\s*\{[^}]*font-size:\s*max\(16px/)

// html.gx-page-zoomed follows the visual viewport scale.
const listeners = new Map(), classes = new Set()
const target = (name) => ({
  addEventListener: (type, fn) => listeners.set(`${name}:${type}`, fn),
  removeEventListener: (type, fn) => listeners.get(`${name}:${type}`) === fn && listeners.delete(`${name}:${type}`),
})
const visual = { scale: 1, ...target("visualViewport") }
const root = { classList: { toggle: (name, on) => on ? classes.add(name) : classes.delete(name), remove: name => classes.delete(name) } }
const uninstall = installPageZoomState({ visualViewport: visual, document: { documentElement: root }, ...target("window") })
assert.deepEqual([...listeners.keys()].sort(), ["visualViewport:resize", "visualViewport:scroll", "window:resize"])
assert.equal(classes.has(ZOOMED_CLASS), false)
visual.scale = 2.4; listeners.get("visualViewport:resize")()
assert.equal(classes.has(ZOOMED_CLASS), true)
visual.scale = 1.004; listeners.get("visualViewport:scroll")()
assert.equal(classes.has(ZOOMED_CLASS), false, "rounding noise at 1x is not zoomed")
visual.scale = 3; listeners.get("window:resize")()
assert.equal(classes.has(ZOOMED_CLASS), true, "a missed visual viewport resize is caught by the next window resize")
uninstall()
assert.equal(listeners.size, 0)
assert.equal(classes.has(ZOOMED_CLASS), false)
assert.equal(pageZoomed(undefined), false)
assert.doesNotThrow(() => installPageZoomState({})())

// A second finger on the layout preview never starts its own hold or drag, and drops a pending hold or
// a touch drag that has not moved yet, so the touchmove guard lets the page pinch.
assert.match(read("js/onroad-layout-template.js"), /<svg ref="preview"[^>]*@pointerdown\.capture="previewSecondTouch"/)
const secondTouch = OnroadLayoutPage.methods.previewSecondTouch
const editor = (drag, pending = null) => ({
  state: { drag }, _pendingTouch: pending, cleared: 0, cancelled: 0,
  clearPendingTouch() { this.cleared++; this._pendingTouch = null },
  cancelDrag() { this.cancelled++; this.state.drag = null },
})
const touch = (isPrimary, pointerType = "touch") => ({ isPrimary, pointerType, stopped: false, stopPropagation() { this.stopped = true } })
let vm = editor({ touch: true, moved: false, pointerId: 1 }), event = touch(false)
secondTouch.call(vm, event)
assert.deepEqual([vm.cancelled, vm.state.drag, event.stopped], [1, null, true], "unmoved touch drag is dropped")
vm = editor(null, { pointerId: 5 }); event = touch(false)
secondTouch.call(vm, event)
assert.deepEqual([vm.cleared, vm._pendingTouch, vm.cancelled, event.stopped], [1, null, 0, true], "pending hold is dropped")
for (const drag of [{ touch: true, moved: true }, { touch: true, moved: false, fromTray: true }, { touch: false, moved: false }, null]) {
  vm = editor(drag); event = touch(false)
  secondTouch.call(vm, event)
  assert.deepEqual([vm.cancelled, event.stopped], [0, true], "moving, tray and mouse drags keep going; the extra finger still starts nothing")
}
for (const next of [touch(true), touch(undefined), touch(false, "mouse"), touch(false, "pen")]) {
  vm = editor({ touch: true, moved: false })
  secondTouch.call(vm, next)
  assert.deepEqual([vm.cancelled, vm.cleared, next.stopped], [0, 0, false], "first finger, mouse and pen are untouched")
}

// Canvas editors put the draft back when a second finger lands or the browser takes the gesture.
for (const name of ["vasm", "pip"]) {
  const source = read(`js/${name}.js`)
  assert.match(source, /pointerDown\(event\) \{\n\s+if \([^\n]*!touchDraft\(this\)\.down\(event\)\) return/, `${name} registers pointers before editing`)
  assert.match(source, /pointerUp\(event\) \{\s*touchDraft\(this\)\.up\(event\)/, `${name} releases pointers`)
  assert.match(source, /@pointercancel="pointerUp"/, `${name} routes pointercancel through pointerUp`)
}
const draft = { points: ["a"] }, restored = []
const gesture = new DraftGesture(() => ({ ...draft }), before => { Object.assign(draft, before); restored.push(before) })
const pointer = (pointerId, type = "pointerdown") => ({ pointerId, type })
assert.equal(gesture.down(pointer(1)), true)
draft.points = ["a", "tap"]
gesture.up(pointer(1, "pointerup"))
assert.deepEqual([draft.points, restored.length], [["a", "tap"], 0], "a plain tap edits")
assert.equal(gesture.down(pointer(2)), true)
draft.points = ["a", "tap", "pinch-1"]
assert.equal(gesture.down(pointer(3)), false, "second finger may not edit")
assert.deepEqual(draft.points, ["a", "tap"], "second finger undoes the first finger's edit")
gesture.up(pointer(2, "pointercancel")); gesture.up(pointer(3, "pointercancel"))
assert.deepEqual([draft.points, restored.length], [["a", "tap"], 1], "the browser's pinch restores once")
assert.equal(gesture.down(pointer(4)), true)
draft.points = ["a", "tap", "pan"]
gesture.up(pointer(4, "pointercancel"))
assert.deepEqual(draft.points, ["a", "tap"], "a page pan that cancels the pointer leaves no stray edit")
gesture.up(pointer(4, "lostpointercapture")); gesture.up()
assert.equal(gesture.down(pointer(5)), true, "state resets after every pointer is gone")

console.log(`Pinch-zoom: viewport, touch-action, zoomed-page fallback, ${fields} text fields at 16px, second-finger and canvas draft rollback passed`)
