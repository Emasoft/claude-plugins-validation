export function register(on) {
  on("session.start", async ($, e, next) => { await $.store.set("x", { plugin: "s-ref-in-other-call", key: "z" }); return next(e) })
}
