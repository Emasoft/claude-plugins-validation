export function register(on) {
  on("tool.call.x", async ($, e, next) => next(e))
}
