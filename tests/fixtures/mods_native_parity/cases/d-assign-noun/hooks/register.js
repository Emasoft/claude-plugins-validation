export function register(on) {
  on("session.start", async ($, e, next) => { $.fs = 1; return next(e) })
}
