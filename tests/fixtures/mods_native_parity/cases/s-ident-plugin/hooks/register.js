export function register(on) {
  on("session.start", async ($, e, next) => { const v = $.state.get({ plugin: "s_ident_plugin", key: "k" }); return next(e) })
}
