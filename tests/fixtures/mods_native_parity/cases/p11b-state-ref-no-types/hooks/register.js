import { atom, read, update } from "claude-code"
const count = atom({ plugin: "p11b-state-ref-no-types", key: "count" }, 0)
export function register(on) {
  on("session.start", async ($, e, next) => { await update($, count, (v) => v + 1); return next(e) })
}
