const el = (C) => C({ module: "./missing.js" })
export function register(on) {
  on("tool.call", async ($, e, next) => next(e))
}
