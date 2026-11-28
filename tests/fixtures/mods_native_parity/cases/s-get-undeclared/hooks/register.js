export function register(on) {
  on("session.start", async ($, e, next) => { const v = $.state.get({ plugin: "s-get-undeclared", key: "z" }); return next(e) })
}
