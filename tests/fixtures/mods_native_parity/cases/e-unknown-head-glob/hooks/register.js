export function register(on) {
  on("foo.*", async ($, e, next) => next(e))
}
