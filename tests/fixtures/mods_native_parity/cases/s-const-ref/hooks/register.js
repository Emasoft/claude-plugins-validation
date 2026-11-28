const REF = { plugin: "s-const-ref", key: "z" }
export function register(on) {
  on("session.start", async ($, e, next) => { const v = $.state.get(REF); return next(e) })
}
