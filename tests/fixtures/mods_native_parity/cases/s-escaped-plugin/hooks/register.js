export function register(on) {
  on("session.start", async ($, e, next) => { const v = $.state.get({ plugin: "s-escaped\u002dplugin", key: "k" }); return next(e) })
}
