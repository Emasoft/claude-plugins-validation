export function register(on) {
  on("ui.render", { component: "Pane" }, async ($, e, next) => next(e))
}
