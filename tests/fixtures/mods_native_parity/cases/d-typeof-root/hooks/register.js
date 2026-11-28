export function register(on) {
  on("session.start", async ($, e, next) => { const t = typeof $; return next(e) })
}
