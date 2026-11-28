export function register(on) {
  on("session.start", async ($, e, next) => { const v = $.state.get({ plugin: "s-quoted-key", key: "k" }); return next(e) })
}
