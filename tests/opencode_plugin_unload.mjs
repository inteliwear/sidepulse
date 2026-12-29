// Regression for a newer OpenCode project unloading while an older one stays
// open. Each import is a separate module instance, as OpenCode loads one copy
// per project. The remaining copy must still report session starts.
import assert from "node:assert/strict"
import { resolve } from "node:path"
import { setImmediate } from "node:timers/promises"
import { pathToFileURL } from "node:url"

const url = pathToFileURL(resolve(process.argv[2])).href

async function load(copy) {
  const { default: plugin } = await import(`${url}?copy=${copy}`)
  let deliver
  const stop = plugin.setup({
    session: { get: async ({ sessionID }) => ({ id: sessionID }) },
    event: {
      async *subscribe({ signal }) {
        while (!signal.aborted) {
          yield await new Promise((resolvePromise) => {
            deliver = resolvePromise
          })
        }
      },
    },
  })
  return {
    stop,
    start: (id) => deliver({
      id,
      type: "session.execution.started",
      data: { sessionID: "ses_test" },
    }),
  }
}

const reports = []
const first = await load("a")
const second = await load("b")
globalThis[Symbol.for("sidepulse.opencode.state")].reporter.push =
  (report) => reports.push(report.request_id)

first.start("before")
second.start("before")
await setImmediate()

second.stop()
first.start("after")
await setImmediate()
first.stop()

assert.deepEqual(reports, ["opencode-before", "opencode-after"])
