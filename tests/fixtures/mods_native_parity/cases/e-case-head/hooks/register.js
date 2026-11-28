export function register(on) {
  on("Tool.call", async ($, e, next) => next(e))
}
