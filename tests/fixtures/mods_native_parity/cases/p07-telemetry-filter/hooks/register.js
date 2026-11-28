export function register(on) {
  on("telemetry.log", { to: "collector" }, async ($, e, next) => next(e))
}
