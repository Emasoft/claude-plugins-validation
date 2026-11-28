export function register(on) {
  on("session.start", async ($, e, next) => { const t = typeof $.fs; return next(e) })
}
