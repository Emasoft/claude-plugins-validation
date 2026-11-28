export function register(on) {
  on("session.start", async ($, e, next) => { const v = $.state.get({ plugin: "d-state-get", key: "k" }); return next(e) })
}
