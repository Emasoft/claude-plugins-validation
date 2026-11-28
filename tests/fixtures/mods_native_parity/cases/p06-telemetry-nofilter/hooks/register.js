export function register(on) {
  on("telemetry.log", async ($, e, next) => next(e))
}
