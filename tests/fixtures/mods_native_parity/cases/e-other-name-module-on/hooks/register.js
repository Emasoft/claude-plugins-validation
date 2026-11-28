function on(k) { return k }
export function register(hook) {
  on("tool.cal")
  hook("tool.call", async ($, e, next) => next(e))
}
