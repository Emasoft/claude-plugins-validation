import { memberOf, read } from "claude-code"
const fam = memberOf({ plugin: "s-memberOf", key: "z" })
export function register(on) {
  on("session.start", async ($, e, next) => next(e))
}
