export function register(on) {
  on("session.start", async ($, e, next) => { const t = (await $.fs.read("x"))?.trim(); return next(e) })
}
