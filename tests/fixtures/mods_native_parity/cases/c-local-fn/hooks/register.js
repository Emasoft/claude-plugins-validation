function Client(o) { return o }
const x = Client({ module: "./missing.js" })
export function register(on) {
  on("tool.call", async ($, e, next) => next(e))
}
