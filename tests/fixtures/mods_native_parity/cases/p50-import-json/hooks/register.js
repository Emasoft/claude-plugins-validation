import data from "./data.json"
export function register(on) {
  on("tool.call", async ($, e, next) => next(e))
}
