import assert from "node:assert/strict"
import { test } from "node:test"
import { beginSave, finishSave, reportSave, saveFeedback, showDraftChange } from "../web/js/save-feedback.js"
import { setRemoteConnection } from "../web/js/startup.js"

test("save feedback only reports confirmed writes and ignores stale completions", async () => {
  await reportSave(async () => false)
  assert.equal(saveFeedback.message, "Could not save")
  assert.equal(saveFeedback.tone, "error")
  await reportSave(async () => true)
  assert.equal(saveFeedback.message, "Saved")
  assert.equal(saveFeedback.tone, "saved")
  const stale = beginSave()
  const current = beginSave()
  finishSave(stale, true)
  assert.equal(saveFeedback.message, "Saving preferences…")
  finishSave(current, false)
  assert.equal(saveFeedback.message, "Could not save")
  showDraftChange()
  assert.equal(saveFeedback.message, "Unsaved changes")
})

test("a remote save gets 30 s before the fallback reports failure; Wi-Fi keeps 12 s", () => {
  const realSetTimeout = globalThis.setTimeout
  const delays = []
  globalThis.setTimeout = (fn, ms) => { delays.push(ms); return 0 }
  try {
    beginSave()
    setRemoteConnection(true)
    beginSave()
  } finally {
    setRemoteConnection(null)
    globalThis.setTimeout = realSetTimeout
  }
  assert.deepEqual(delays, [12000, 30000])
})
