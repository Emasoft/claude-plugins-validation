export function register(on) {
  on("!tool.cal", async ($, e, next) => next(e))
}
