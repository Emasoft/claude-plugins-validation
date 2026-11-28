import { atom, read, update } from "claude-code"
let count = atom({ plugin: "p12c-state-let", key: "count" }, 0)
export function register(on) {
  on("session.start", async ($, e, next) => { await update($, count, (v) => v + 1); return next(e) })
}
