import { atom, update } from "claude-code"
const c = atom({ plugin: "s3-default-types-miss", key: "z" }, 0)
export function register(on) {
  on("session.start", async ($, e, next) => { await update($, c, (v) => v + 1); return next(e) })
}
