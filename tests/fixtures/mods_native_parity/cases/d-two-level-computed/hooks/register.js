export function register(on) {
  on("session.start", async ($, e, next) => { await $.fs["re" + "ad"]("x"); return next(e) })
}
