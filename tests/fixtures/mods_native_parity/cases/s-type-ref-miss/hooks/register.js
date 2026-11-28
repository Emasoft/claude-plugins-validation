export function register(on) {
  on("session.start", async ($, e, next) => { const v = $.state.get({ plugin: "s-type-ref-miss", key: "z" }); return next(e) })
}
