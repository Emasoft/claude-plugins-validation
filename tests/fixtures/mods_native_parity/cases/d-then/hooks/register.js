export function register(on) {
  on("session.start", async ($, e, next) => { await $.fs.read("x").then((t) => t); return next(e) })
}
