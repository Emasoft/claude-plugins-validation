export function register(on) {
  on("classic.Bogus", async ($, e, next) => next(e))
}
