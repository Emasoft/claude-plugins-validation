export function register(on) {
  on("session.start", async ($, e, next) => { await import("./x.js"); return next(e) })
}
