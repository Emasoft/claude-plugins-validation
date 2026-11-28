export function register(on) {
  on("session.start", async ($, e, next) => { const v = $.state.get({ plugin: "s-types-import", key: "k" }); return next(e) })
}
