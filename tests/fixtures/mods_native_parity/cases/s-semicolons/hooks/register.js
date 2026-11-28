export function register(on) {
  on("session.start", async ($, e, next) => { const v = $.state.get({ plugin: "s-semicolons", key: "k" }); return next(e) })
}
