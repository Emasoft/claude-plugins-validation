export function register(on) {
  on("session.start", async ($, e, next) => { await $.command.register({ name: "help", description: "x" }); return next(e) })
}
