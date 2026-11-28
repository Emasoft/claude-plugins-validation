import { x } from "../../outside.js"
export function register(on) {
  on("tool.call", async ($, e, next) => next(e))
}
