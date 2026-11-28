export function register(on) {
  on("session.start", async ($, e, next) => { const v = $.state.get({ plugin: "s-get-ok", key: "k" }); return next(e) })
}
