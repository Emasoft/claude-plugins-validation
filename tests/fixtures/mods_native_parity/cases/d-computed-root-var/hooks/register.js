export function register(on) {
  on("session.start", async ($, e, next) => { const k = "fs"; await $[k].read("x"); return next(e) })
}
