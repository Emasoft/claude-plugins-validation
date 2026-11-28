export function register(on) {
  on("session.start", async ($, e, next) => { const f = $.fs; await f.read("x"); return next(e) })
}
