export function register(on) {
  on("tool.Call", async ($, e, next) => next(e))
}
