export function register(on) {
  on("session.start", async ($, e, next) => { const v = $.state.get({ plugin: "someone-else", key: "k" }); return next(e) })
}
