export function register(on) {
  on("session.start", async ($, e, next) => { const { read } = $.fs; await read("x"); return next(e) })
}
