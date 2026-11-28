export function register(on) {
  on("session.start", async ($, e, next) => { const x = $; await x.fs.read("x"); return next(e) })
}
