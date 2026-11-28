export function register(on) {
  on("session.start", async ($, e, next) => { const v = $.state.get({ plugin: "s-nested-type", key: "z" }); return next(e) })
}
