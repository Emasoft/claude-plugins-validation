export function register(on) {
  on("session.start", async ($, e, next) => { const x = $; return next(e) })
}
