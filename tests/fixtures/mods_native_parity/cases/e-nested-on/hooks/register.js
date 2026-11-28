export function register(on) {
  on("session.start", async ($, e, next) => { on("tool.cal", async ($, e, next) => next(e)); return next(e) })
}
