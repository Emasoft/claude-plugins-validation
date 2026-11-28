export function register(on) {
  on("session.start", async ($, e, next) => { const { fs } = $; await fs.read("x"); return next(e) })
}
