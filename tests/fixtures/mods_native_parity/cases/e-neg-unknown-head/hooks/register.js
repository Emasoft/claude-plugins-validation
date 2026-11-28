export function register(on) {
  on("!foo.bar", async ($, e, next) => next(e))
}
