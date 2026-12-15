// The map canvases keep touch-action: none for their own drag and pinch at normal size. Once the page
// itself is zoomed in, a map can fill the screen and swallow every pinch, so the page could never be
// zoomed back out. html.gx-page-zoomed hands those gestures back to the browser while zoomed.
export const ZOOMED_CLASS = "gx-page-zoomed"

export function pageZoomed(viewport) {
  return (Number(viewport?.scale) || 1) > 1.01
}

export function installPageZoomState(view = globalThis) {
  const viewport = view.visualViewport, root = view.document?.documentElement
  if (!viewport?.addEventListener || !root) return () => {}
  const sync = () => root.classList.toggle(ZOOMED_CLASS, pageZoomed(viewport))
  // resize covers pinch and focus zoom; scroll and window resize are cheap extra chances to catch up.
  const targets = [[viewport, "resize"], [viewport, "scroll"], [view, "resize"]].filter(([target]) => target?.addEventListener)
  for (const [target, type] of targets) target.addEventListener(type, sync)
  sync()
  return () => {
    for (const [target, type] of targets) target.removeEventListener(type, sync)
    root.classList.remove(ZOOMED_CLASS)
  }
}

// Canvas editors change their draft on pointerdown, before the browser can tell a tap from a pinch.
// Snapshot the draft when the first pointer lands; a second pointer, or a pointercancel because the
// browser took the gesture over, puts the snapshot back, so pinching over an editor never edits it.
export class DraftGesture {
  constructor(read, restore) {
    this.read = read
    this.restore = restore
    this.pointers = new Set()
    this.before = null
    this.voided = false
  }

  // Returns whether this pointer may edit the draft.
  down(event) {
    if (!this.pointers.size) { this.before = this.read(); this.voided = false }
    this.pointers.add(event?.pointerId)
    if (this.pointers.size > 1) this.cancel()
    return !this.voided
  }

  cancel() {
    if (this.before && !this.voided) this.restore(this.before)
    this.voided = true
  }

  up(event) {
    if (event?.type === "pointercancel") this.cancel()
    if (event?.pointerId === undefined) this.pointers.clear()
    else this.pointers.delete(event.pointerId)
    if (!this.pointers.size) { this.before = null; this.voided = false }
  }
}
