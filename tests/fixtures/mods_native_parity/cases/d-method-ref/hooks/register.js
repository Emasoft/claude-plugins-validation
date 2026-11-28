export function register(on) {
  on("session.start", async ($, e, next) => { const r = $.fs.read; return next(e) })
}
