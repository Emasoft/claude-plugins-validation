export function register(on) {
  on("ui.render", { component: "Pane" }, async ($, e, next) => { const { Box } = $.ui.resolve(e); return Box({}) })
}
