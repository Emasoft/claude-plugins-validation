export function register(on) {
  on("session.start", async ($, e, next) => { $.state.set("count", 1); return next(e) })
}
