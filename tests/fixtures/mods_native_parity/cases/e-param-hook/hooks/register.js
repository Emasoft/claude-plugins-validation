export function register(hook) {
  hook("tool.cal", async ($, e, next) => next(e))
}
