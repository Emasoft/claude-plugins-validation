export function register(on) {
  on("engine.create", async ($, e, next) => next(e))
}
