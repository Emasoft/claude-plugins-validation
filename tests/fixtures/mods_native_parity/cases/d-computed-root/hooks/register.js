export function register(on) {
  on("session.start", async ($, e, next) => { await $["fs"].read("x"); return next(e) })
}
