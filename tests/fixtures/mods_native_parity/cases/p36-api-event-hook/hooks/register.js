export function register(on) {
  on("fs.write", async ($, e, next) => next(e))
}
