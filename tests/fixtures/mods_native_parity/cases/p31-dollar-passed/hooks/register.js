async function h($) { return $.fs.read("x") }
export function register(on) {
  on("session.start", async ($, e, next) => { await h($); return next(e) })
}
