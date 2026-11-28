export function register(hook) {
  hook("tool.call", async ($, e, next) => next(e))
}
