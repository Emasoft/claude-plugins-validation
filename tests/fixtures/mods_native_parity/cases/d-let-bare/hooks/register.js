export function register(on) {
  on("session.start", async ($, e, next) => { let x; x = $; return next(e) })
}
