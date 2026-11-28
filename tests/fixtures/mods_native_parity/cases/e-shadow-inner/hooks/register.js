export function register(on) {
  on("session.start", async ($, e, next) => { const on = (k) => k; on("tool.cal"); return next(e) })
}
