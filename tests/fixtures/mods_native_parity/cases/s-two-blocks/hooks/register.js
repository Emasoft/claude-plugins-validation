export function register(on) {
  on("session.start", async ($, e, next) => { const v = $.state.get({ plugin: "s-two-blocks", key: "b" }); return next(e) })
}
