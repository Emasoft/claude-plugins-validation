export function register(on) {
  on("session.start", async ($, e, next) => { await $.command.register({ name: "bad name!", description: "x" }); return next(e) })
}
