export function register(on) {
  on("plugin.name", async ($, e, next) => next(e))
}
