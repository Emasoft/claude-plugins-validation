export function register(on) {
  on("session.start", async ($, e, next) => { const v = $.state.get({ plugin: "s-index-sig", key: "anything" }); return next(e) })
}
