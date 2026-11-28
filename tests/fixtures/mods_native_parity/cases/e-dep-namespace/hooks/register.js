export function register(on) {
  on("other.method", async ($, e, next) => next(e))
}
