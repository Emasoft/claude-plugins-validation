import { atom, update } from "claude-code"
const c = atom({ plugin: "s3-explicit-overrides-default", key: "k" }, 0)
export function register(on) {
  on("session.start", async ($, e, next) => { await update($, c, (v) => v + 1); return next(e) })
}
