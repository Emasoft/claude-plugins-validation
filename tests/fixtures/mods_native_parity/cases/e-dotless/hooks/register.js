export function register(on) {
  on("bogus", async ($, e, next) => next(e))
}
