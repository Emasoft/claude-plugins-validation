export function register(on) {
  on("session.start", async ($, e, next) => { const v = $.state.get({ plugin: "s-no-declare-module", key: "k" }); return next(e) })
}
