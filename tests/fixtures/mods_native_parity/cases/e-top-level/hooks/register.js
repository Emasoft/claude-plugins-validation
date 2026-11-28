const on = (k) => k
on("tool.cal")
export function register(on) {
  on("tool.call", async ($, e, next) => next(e))
}
