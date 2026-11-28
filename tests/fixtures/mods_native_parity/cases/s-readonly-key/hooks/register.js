export function register(on) {
  on("session.start", async ($, e, next) => { const v = $.state.get({ plugin: "s-readonly-key", key: "k" }); return next(e) })
}
