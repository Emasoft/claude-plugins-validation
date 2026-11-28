export function register(on) {
  on("ui.render", { component: "Bogus" }, async ($, e, next) => next(e))
}
