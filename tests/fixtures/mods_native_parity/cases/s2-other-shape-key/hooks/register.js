import { atom, update } from "claude-code"
const stamps = atom({ plugin: "s2-other-shape-key", key: "stamps" }, {}, { persist: true })
export function register(on) {
  on("session.start", async ($, e, next) => { await update($, stamps, (v) => v); return next(e) })
}
