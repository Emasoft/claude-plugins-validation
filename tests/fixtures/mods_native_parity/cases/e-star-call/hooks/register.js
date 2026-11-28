export function register(on) {
  on("*.call", async ($, e, next) => next(e))
}
