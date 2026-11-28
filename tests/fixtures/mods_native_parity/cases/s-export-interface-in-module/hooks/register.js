export function register(on) {
  on("session.start", async ($, e, next) => { const v = $.state.get({ plugin: "s-export-interface-in-module", key: "k" }); return next(e) })
}
