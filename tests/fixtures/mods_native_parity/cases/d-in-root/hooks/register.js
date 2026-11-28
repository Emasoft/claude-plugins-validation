export function register(on) {
  on("session.start", async ($, e, next) => { const b = "fs" in $; return next(e) })
}
