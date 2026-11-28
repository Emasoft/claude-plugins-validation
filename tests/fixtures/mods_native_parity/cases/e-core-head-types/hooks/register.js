export function register(on) {
  on("tool.zap", async ($, e, next) => next(e))
}
