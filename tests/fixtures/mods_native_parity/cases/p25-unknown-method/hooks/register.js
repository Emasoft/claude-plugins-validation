export function register(on) {
  on("session.start", async ($, e, next) => { await $.fs.delete("x"); return next(e) })
}
