export function register(on) {
  on("session.start", async ($, e, next) => { const n = $.fs.read.name; return next(e) })
}
