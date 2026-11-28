export function register(on) {
  on("!tool.describe", async ($, e, next) => next(e))
  on("!classic.*", async ($, e, next) => next(e))
  on("!ui.*", async ($, e, next) => next(e))
  on("!session.start", async ($, e, next) => next(e))
}
