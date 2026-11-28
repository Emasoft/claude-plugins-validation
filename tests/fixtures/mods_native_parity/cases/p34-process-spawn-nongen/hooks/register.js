export function register(on) {
  on("process.spawn", async ($, e, next) => next(e))
}
