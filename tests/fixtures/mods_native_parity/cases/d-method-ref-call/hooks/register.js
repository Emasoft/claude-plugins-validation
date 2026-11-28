export function register(on) {
  on("session.start", async ($, e, next) => { const r = $.fs.read; await r("x"); return next(e) })
}
