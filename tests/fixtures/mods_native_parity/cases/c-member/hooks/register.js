export function register(on) {
  on("ui.render", { component: "Pane" }, async ($, e, next) => {
    const ui = $.ui.resolve(e)
    return ui.Client({ module: "./missing.js", key: "c" })
  })
}
