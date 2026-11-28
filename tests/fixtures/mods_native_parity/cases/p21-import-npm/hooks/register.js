import lodash from "lodash"
export function register(on) {
  on("tool.call", async ($, e, next) => next(e))
}
