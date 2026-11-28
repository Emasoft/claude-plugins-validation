export function register(on) {
  on("session.start", async ($, e, next) => { const v = $.state.get({ plugin: "s-id", key: "k", id: e.id }); return next(e) })
}
